#include "controller.h"
#include "stm32f1xx_hal.h"
#include <stdio.h>
#include <string.h>

enum { SAMPLE_MS = 250, HYSTERESIS_QUARTERS = 8, LCD_COLUMNS = 16 };
enum { MENU_BEEP_MS = 35, START_BEEP_MS = 120, STOP_BEEP_MS = 650 };
typedef enum { HOME, CHANNEL, OPTION, EDIT, SOUND_EDIT } Screen;
typedef enum { NO_CLICK, SHORT_CLICK, LONG_CLICK } Click;
typedef enum { NO_FAULT, SENSOR_FAULT, OVERHEAT, FLASH_FAULT } Fault;

static HeaterSettings settings[HEATER_COUNT];
static int temperature[HEATER_COUNT] = { -1, -1 };
static bool energized[HEATER_COUNT];
static bool expired[HEATER_COUNT];
static bool running;
static bool completed;
static bool lcd_ok;
static bool sound;
static uint64_t elapsed_ms;
static Fault fault;
static unsigned fault_channel;
static Screen screen;
static unsigned selection;
static unsigned channel;
static unsigned option;
static int draft;
static char desired[2][LCD_COLUMNS + 1];
static char displayed[2][LCD_COLUMNS];

static int encoder_step(uint32_t pins)
{
    static const int8_t transitions[16] = {
        0, 1, -1, 0, -1, 0, 0, 1, 1, 0, 0, -1, 0, -1, 1, 0
    };
    static unsigned previous = 3;
    static int movement;
    unsigned phase = pins & 3U;
    if ((previous ^ phase) == 3) {
        movement = 0;
    }
    movement += transitions[(previous << 2) | phase];
    previous = phase;
    if (phase != 3) {
        return 0;
    }

    int step = (movement == 4) - (movement == -4);
    movement = 0;
    return step;
}

static Click button_click(uint32_t pins, uint32_t now)
{
    static bool raw, pressed, held;
    static uint32_t changed, started;
    bool down = (pins & GPIO_PIN_2) == 0;
    if (down != raw) {
        raw = down;
        changed = now;
    }
    if (down != pressed && now - changed >= 25) {
        pressed = down;
        if (pressed) {
            started = now;
            held = false;
        } else {
            return held ? NO_CLICK : SHORT_CLICK;
        }
    }
    if (pressed && down && !held && now - started >= 800) {
        held = true;
        return LONG_CLICK;
    }
    return NO_CLICK;
}

static uint32_t beep_started;
static uint32_t beep_duration;

static void beep(uint32_t duration)
{
    /* Menu feedback must not truncate a start or stop signal. */
    if (!sound || duration <= beep_duration) return;
    beep_started = HAL_GetTick();
    beep_duration = duration;
    buzzer_write(true);
}

static void update_buzzer(uint32_t now)
{
    if (beep_duration && now - beep_started >= beep_duration) {
        buzzer_write(false);
        beep_duration = 0;
    }
}

static void set_output(unsigned i, bool on)
{
    heater_write(i, on);
    energized[i] = on;
}

static void stop(void)
{
    running = false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        set_output(i, false);
    }
}

static Fault temperature_fault(unsigned i)
{
    if (temperature[i] < 0) {
        return SENSOR_FAULT;
    }
    return temperature[i] >= TRIP_C * 4 ? OVERHEAT : NO_FAULT;
}

static void trip(Fault reason, unsigned i)
{
    stop();
    fault = reason;
    fault_channel = i;
}

static void start(void)
{
    bool enabled = false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        if (!settings[i].enabled) continue;
        enabled = true;
        Fault reason = temperature_fault(i);
        if (reason != NO_FAULT) {
            trip(reason, i);
            return;
        }
    }
    if (enabled) {
        elapsed_ms = 0;
        memset(expired, 0, sizeof expired);
        completed = false;
        running = true;
        beep(START_BEEP_MS);
    }
}

static void regulate(void)
{
    bool active = false;
    bool just_expired = false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        if (!settings[i].enabled) continue;
        Fault reason = temperature_fault(i);
        if (reason != NO_FAULT) {
            trip(reason, i);
            return;
        }
        if (!expired[i] && settings[i].minutes
            && elapsed_ms >= settings[i].minutes * 60000UL) {
            just_expired = true;
            expired[i] = true;
        }
        if (expired[i]) {
            set_output(i, false);
            continue;
        }
        active = true;
        int target = settings[i].degrees * 4;
        int threshold = energized[i] ? target : target - HYSTERESIS_QUARTERS + 1;
        set_output(i, temperature[i] < threshold);
    }
    if (just_expired) beep(STOP_BEEP_MS);
    if (!active) {
        completed = true;
        stop();
    }
}

static unsigned wrap(unsigned value, int step, unsigned count)
{
    return (value + count + (unsigned)step) % count;
}

static int setting_value(void)
{
    const HeaterSettings *config = &settings[channel];
    switch (option) {
    case 0: return config->enabled;
    case 1: return config->minutes;
    default: return config->degrees;
    }
}

static void save_edit(void)
{
    if (draft == setting_value()) return;
    HeaterSettings candidate[HEATER_COUNT];
    memcpy(candidate, settings, sizeof candidate);
    switch (option) {
    case 0: candidate[channel].enabled = draft; break;
    case 1: candidate[channel].minutes = draft; break;
    default: candidate[channel].degrees = draft; break;
    }
    if (settings_save(candidate, sound)) {
        memcpy(settings, candidate, sizeof candidate);
    } else {
        trip(FLASH_FAULT, channel);
        screen = HOME;
        selection = 0;
    }
}

static void handle_input(int step, Click click)
{
    if (fault != NO_FAULT) {
        if (click != NO_CLICK) fault = NO_FAULT;
        return;
    }
    if (running) {
        if (click != NO_CLICK) {
            stop();
            beep(STOP_BEEP_MS);
        }
        return;
    }

    if (step || click != NO_CLICK) beep(MENU_BEEP_MS);

    switch (screen) {
    case HOME:
        selection = wrap(selection, step, 2);
        if (click == SHORT_CLICK) {
            if (selection == 0) {
                start();
            } else {
                channel = 0;
                screen = CHANNEL;
            }
        }
        break;
    case CHANNEL:
        channel = wrap(channel, step, HEATER_COUNT + 1);
        if (click == SHORT_CLICK) {
            if (channel == HEATER_COUNT) {
                draft = sound;
                screen = SOUND_EDIT;
            } else {
                option = 0;
                screen = OPTION;
            }
        }
        if (click == LONG_CLICK) screen = HOME;
        break;
    case OPTION:
        option = wrap(option, step, 3);
        if (click == SHORT_CLICK) {
            draft = setting_value();
            screen = EDIT;
        }
        if (click == LONG_CLICK) screen = CHANNEL;
        break;
    case EDIT:
        if (option == 0 && step) {
            draft = !draft;
        } else if (option == 1 && draft + step >= 0 && draft + step <= MAX_MINUTES) {
            draft += step;
        } else if (option == 2 && draft + step >= MIN_TARGET && draft + step <= MAX_TARGET) {
            draft += step;
        }
        if (click == LONG_CLICK) {
            screen = OPTION;
            save_edit();
        }
        break;
    case SOUND_EDIT:
        if (step) draft = !draft;
        if (click == LONG_CLICK) {
            screen = CHANNEL;
            if (draft == sound) break;
            if (settings_save(settings, draft)) {
                sound = draft;
                if (!sound) {
                    buzzer_write(false);
                    beep_duration = 0;
                }
            } else {
                trip(FLASH_FAULT, HEATER_COUNT);
            }
        }
        break;
    }
}

static void show_options(void)
{
    static const char *const label[] = { "Enable", "Time", "Temp" };
    int value = screen == EDIT ? draft : setting_value();
    snprintf(desired[0], sizeof desired[0], "Heater %02u", channel + 1);
    char marker = screen == EDIT ? '*' : '>';
    if (option == 0) {
        snprintf(desired[1], sizeof desired[1], "%c%s %s", marker, label[option],
                 value ? "On" : "Off");
    } else if (option == 1 && value == 0) {
        snprintf(desired[1], sizeof desired[1], "%cTime Inf", marker);
    } else {
        snprintf(desired[1], sizeof desired[1], "%c%s %d%s", marker, label[option],
                 value, option == 1 ? " min" : " C");
    }
}

static void draw(uint32_t display_ms)
{
    if (fault != NO_FAULT) {
        const char *message = fault == SENSOR_FAULT ? "Sensor error" :
                              fault == OVERHEAT ? "Overtemperature" : "Save failed";
        snprintf(desired[0], sizeof desired[0], "%s", message);
        if (fault_channel < HEATER_COUNT) {
            snprintf(desired[1], sizeof desired[1], "H%u Click to ack", fault_channel + 1);
        } else {
            snprintf(desired[1], sizeof desired[1], "Click to ack");
        }
    } else if (screen == CHANNEL || screen == SOUND_EDIT) {
        snprintf(desired[0], sizeof desired[0], "Options");
        if (channel == HEATER_COUNT) {
            bool editing = screen == SOUND_EDIT;
            snprintf(desired[1], sizeof desired[1], "%cSound %s",
                     editing ? '*' : '>', (editing ? draft : sound) ? "On" : "Off");
        } else {
            snprintf(desired[1], sizeof desired[1], ">Heater %02u", channel + 1);
        }
    } else if (screen == OPTION || screen == EDIT) {
        show_options();
    } else if (selection == 1) {
        snprintf(desired[0], sizeof desired[0], ">Options");
        snprintf(desired[1], sizeof desired[1], " Click to open");
    } else {
        uint64_t seconds = elapsed_ms / 1000;
        const char *status = running ? "On" : completed ? "Done" : "Start";
        if (seconds < 360000) {
            unsigned time = (unsigned)seconds;
            snprintf(desired[0], sizeof desired[0], "%s %02u:%02u:%02u",
                     status, time / 3600, time / 60 % 60, time % 60);
        } else {
            uint64_t days = seconds / 86400;
            snprintf(desired[0], sizeof desired[0], "%s %ud %02uh",
                     status, (unsigned)(days > 9999 ? 9999 : days),
                     (unsigned)(seconds / 3600 % 24));
        }
        unsigned i = ((running ? elapsed_ms : display_ms) / 10000) % HEATER_COUNT;
        if (settings[0].enabled != settings[1].enabled) {
            i = settings[0].enabled ? 0 : 1;
        }
        const char *state = !settings[i].enabled ? "Off" :
                            expired[i] ? "Done" : energized[i] ? "Heat" : "Idle";
        if (temperature[i] < 0) {
            snprintf(desired[1], sizeof desired[1], "H%u Sensor error", i + 1);
        } else {
            unsigned temp = (unsigned)temperature[i];
            snprintf(desired[1], sizeof desired[1], "H%u %u.%02uC %s", i + 1,
                     (temp / 4) % 1024, temp % 4 * 25, state);
        }
    }
    for (unsigned row = 0; row < 2; ++row) {
        size_t length = strlen(desired[row]);
        memset(desired[row] + length, ' ', LCD_COLUMNS - length);
    }
}

static bool refresh_lcd(void)
{
    for (unsigned row = 0; row < 2; ++row) {
        for (unsigned col = 0; col < LCD_COLUMNS; ++col) {
            char value = desired[row][col];
            if (value == displayed[row][col]) continue;
            if (!lcd_write(row, col, value)) return false;
            displayed[row][col] = value;
            return true;
        }
    }
    return true;
}

int main(void)
{
    board_init();
    watchdog_start();
    settings_load(settings, &sound);
    lcd_ok = lcd_init();

    uint32_t previous = HAL_GetTick();
    uint32_t last_sample = previous;
    uint32_t last_draw = previous - 100;
    uint32_t display_ms = 0;
    for (;;) {
        uint32_t now = HAL_GetTick();
        update_buzzer(now);
        uint32_t delta = now - previous;
        previous = now;
        display_ms = (display_ms + delta) % 20000;
        if (running) elapsed_ms += delta;
        if (now - last_sample >= SAMPLE_MS) {
            last_sample = now;
            for (unsigned i = 0; i < HEATER_COUNT; ++i) {
                temperature[i] = temperature_read(i);
            }
        }

        if (lcd_ok) {
            uint32_t pins = GPIOA->IDR;
            int step = encoder_step(pins);
            Click click = button_click(pins, now);
            handle_input(step, click);
            if (running) regulate();

            if (step || click != NO_CLICK || now - last_draw >= 100) {
                last_draw = now;
                draw(display_ms);
            }
            lcd_ok = refresh_lcd();
            if (!lcd_ok) stop();
        }
        watchdog_feed();
    }
}
