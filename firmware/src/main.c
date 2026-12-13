#include "controller.h"
#include "stm32f1xx_hal.h"
#include <stdio.h>
#include <string.h>
#include <limits.h>

enum { SAMPLE_MS = POWER_PACKET_MS, HYSTERESIS_QUARTERS = 8, LCD_COLUMNS = 16 };
enum { MENU_BEEP_MS = 35, START_BEEP_MS = 120, STOP_BEEP_MS = 650 };
typedef enum { HOME, CHANNEL, OPTION, EDIT, SOUND_EDIT, DATA_EDIT } Screen;
typedef enum { NO_CLICK, SHORT_CLICK, LONG_CLICK } Click;
typedef enum { NO_FAULT, SENSOR_FAULT, OVERHEAT, FLASH_FAULT, MODEL_FAULT } Fault;

static HeaterSettings settings[HEATER_COUNT];
static ThermalModel models[HEATER_COUNT];
static ModelState model_states[HEATER_COUNT];
static int temperature[HEATER_COUNT] = { -1, -1 };
static int32_t filtered_temperature[HEATER_COUNT];
static int32_t temperature_rate[HEATER_COUNT]; /* Quarter-degrees/second, scaled by 1000. */
static uint32_t trend_sample_ms[HEATER_COUNT];
static bool trend_ready[HEATER_COUNT];
static bool energized[HEATER_COUNT];
static bool expired[HEATER_COUNT];
static bool running;
static bool completed;
static bool lcd_ok;
static bool sound;
static bool data_output;
static bool telemetry_header = true;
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
static char command_reply[160];
static unsigned reply_length;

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
        model_control_reset(&model_states[i]);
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
        if (!model_valid(&models[i]) || !model_target_valid(&models[i], settings[i].degrees)) {
            trip(MODEL_FAULT, i);
            return;
        }
    }
    if (enabled) {
        elapsed_ms = 0;
        memset(expired, 0, sizeof expired);
        for (unsigned i = 0; i < HEATER_COUNT; ++i) model_control_reset(&model_states[i]);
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
            model_control_reset(&model_states[i]);
            continue;
        }
        active = true;
        int target = settings[i].degrees * 4;
        int threshold = energized[i] ? target : target - HYSTERESIS_QUARTERS + 1;
        int predicted = temperature[i];
        if (models[i].enabled) {
            if (!model_target_valid(&models[i], settings[i].degrees)) {
                trip(MODEL_FAULT, i);
                return;
            }
            set_output(i, model_power_output(&model_states[i], &models[i], settings[i].degrees, settings[i].pwm_period_s));
            continue;
        } else if (temperature_rate[i] > 0) {
            predicted += (int32_t)((int64_t)temperature_rate[i] * settings[i].lead_seconds / 1000);
        }
        set_output(i, predicted < threshold);
    }
    if (just_expired) beep(STOP_BEEP_MS);
    if (!active) {
        completed = true;
        stop();
    }
}

static void update_trend(unsigned i, uint32_t now)
{
    uint32_t delta = now - trend_sample_ms[i];
    trend_sample_ms[i] = now;
    if (temperature[i] < 0) {
        trend_ready[i] = false;
        temperature_rate[i] = 0;
        return;
    }
    int32_t value = temperature[i] * 1000;
    if (!trend_ready[i] || delta > 1000) {
        filtered_temperature[i] = value;
        temperature_rate[i] = 0;
        trend_ready[i] = true;
        return;
    }
    /* A ten-second low-pass suppresses the MAX6675's 0.25 C quantisation noise. */
    filtered_temperature[i] += (int32_t)(
        (int64_t)(value - filtered_temperature[i]) * delta / (10000 + delta));
    temperature_rate[i] = (value - filtered_temperature[i]) / 10;
}

static uint16_t command_crc(const char *text)
{
    uint16_t crc = 0xFFFF;
    while (*text) {
        crc ^= (uint8_t)*text++;
        for (unsigned bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ ((crc & 1) ? 0xA001 : 0);
        }
    }
    return crc;
}

static bool command_number(const char **cursor, unsigned limit, unsigned *value)
{
    const char *p = *cursor;
    if (*p == ' ') ++p;
    if (*p < '0' || *p > '9') return false;
    unsigned result = 0;
    do {
        unsigned digit = (unsigned)(*p++ - '0');
        if (digit > limit || result > (limit - digit) / 10) return false;
        result = result * 10 + digit;
    } while (*p >= '0' && *p <= '9');
    if (*p != '\0' && *p != ' ') return false;
    *cursor = p;
    *value = result;
    return true;
}

static void command_error(unsigned id, const char *reason)
{
    reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
                                     "HT1 ERR %u %s\r\n", id, reason);
}

static bool command_settings(const char **cursor, HeaterSettings *candidate,
                             bool *candidate_sound, bool *candidate_data, bool extended)
{
    static const unsigned limits[] = { 1, MAX_MINUTES, MAX_TARGET, MAX_LEAD_SECONDS, MAX_PWM_PERIOD_S };
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        unsigned values[5];
        for (unsigned j = 0; j < (extended ? 5U : 4U); ++j) {
            if (!command_number(cursor, limits[j], &values[j])) return false;
        }
        unsigned period = extended ? values[4] : settings[i].pwm_period_s;
        if (values[2] < MIN_TARGET || period < 1) return false;
        candidate[i] = (HeaterSettings){ values[0], values[1], values[2], values[3], period };
    }
    unsigned sound_value, data_value;
    if (!command_number(cursor, 1, &sound_value) || !command_number(cursor, 1, &data_value)
            || **cursor) return false;
    *candidate_sound = sound_value;
    *candidate_data = data_value;
    return true;
}

static void handle_command(char *line)
{
    bool get2 = strncmp(line, "HT1 GET2 ", 9) == 0;
    bool set2 = strncmp(line, "HT1 SET2 ", 9) == 0;
    bool mset2 = strncmp(line, "HT1 MSET2 ", 10) == 0;
    bool get = get2 || strncmp(line, "HT1 GET ", 8) == 0;
    bool mget = strncmp(line, "HT1 MGET ", 9) == 0;
    bool mset = mset2 || strncmp(line, "HT1 MSET ", 9) == 0;
    if (!get && !set2 && !mget && !mset && strncmp(line, "HT1 SET ", 8) != 0) return;
    const char *cursor = line + (mset2 ? 10 : mget || mset || get2 || set2 ? 9 : 8);
    unsigned id = 0, crc;
    if (!command_number(&cursor, 65535, &id)) {
        command_error(0, "FORMAT");
        return;
    }
    char *separator = strrchr(line, ' ');
    if (separator == NULL || separator < cursor) {
        command_error(id, "FORMAT");
        return;
    }
    const char *crc_text = separator + 1;
    if (!command_number(&crc_text, 65535, &crc) || *crc_text != '\0') {
        command_error(id, "FORMAT");
        return;
    }
    *separator = '\0';
    if (command_crc(line) != crc) {
        command_error(id, "CRC");
        return;
    }
    if (mget || mset) {
        unsigned number;
        if (!command_number(&cursor, HEATER_COUNT, &number) || !number) {
            command_error(id, "RANGE");
            return;
        }
        unsigned i = number - 1;
        if (mget) {
            if (*cursor) { command_error(id, "FORMAT"); return; }
            const ThermalModel *m = &models[i];
            reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
                "HT1 MODEL %u %u %u %lu", id, number, m->enabled, (unsigned long)m->tag);
            for (unsigned j = 0; j < MODEL_PARAMETERS; ++j) {
                reply_length += (unsigned)snprintf(command_reply + reply_length,
                    sizeof command_reply - reply_length, " %lu", (unsigned long)m->value[j]);
            }
            reply_length += (unsigned)snprintf(command_reply + reply_length,
                                               sizeof command_reply - reply_length, "\r\n");
            return;
        }
        ThermalModel candidate_models[HEATER_COUNT];
        memcpy(candidate_models, models, sizeof candidate_models);
        ThermalModel *m = &candidate_models[i];
        unsigned value;
        if (!command_number(&cursor, 1, &value)) { command_error(id, "RANGE"); return; }
        m->enabled = (uint16_t)value;
        if (!command_number(&cursor, UINT_MAX, &value)) { command_error(id, "RANGE"); return; }
        m->tag = value;
        for (unsigned j = 0; j < MODEL_PARAMETERS; ++j) {
            if (!command_number(&cursor, UINT_MAX, &value)) { command_error(id, "RANGE"); return; }
            m->value[j] = value;
        }
        HeaterSettings candidate[HEATER_COUNT];
        bool candidate_sound, candidate_data;
        if (!command_settings(&cursor, candidate, &candidate_sound, &candidate_data, mset2)) {
            command_error(id, "RANGE"); return;
        }
        for (unsigned j = 0; j < HEATER_COUNT; ++j) {
            if (!model_target_valid(&candidate_models[j], candidate[j].degrees)) {
                command_error(id, "RANGE"); return;
            }
        }
        if (*cursor || !model_valid(m)) {
            command_error(id, "RANGE"); return;
        }
        if (running) { command_error(id, "BUSY"); return; }
        if (!lcd_ok || fault != NO_FAULT) { command_error(id, "STATE"); return; }
        bool changed = memcmp(candidate_models, models, sizeof models)
            || memcmp(candidate, settings, sizeof settings)
            || sound != candidate_sound || data_output != candidate_data;
        if (changed && !settings_save(candidate, candidate_sound, candidate_data, candidate_models)) {
            trip(FLASH_FAULT, i);
            command_error(id, "FLASH"); return;
        }
        memcpy(settings, candidate, sizeof settings);
        memcpy(models, candidate_models, sizeof models);
        sound = candidate_sound;
        data_output = candidate_data;
        if (!sound) { buzzer_write(false); beep_duration = 0; }
        telemetry_header = true;
        screen = HOME;
        selection = 0;
        memset(&model_states[i], 0, sizeof model_states[i]);
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply, "HT1 OK %u\r\n", id);
        return;
    }
    if (get) {
        if (*cursor != '\0') {
            command_error(id, "FORMAT");
            return;
        }
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 %s %u", get2 ? "CONFIG2" : "CONFIG", id);
        for (unsigned i = 0; i < HEATER_COUNT; ++i) {
            reply_length += (unsigned)snprintf(command_reply + reply_length, sizeof command_reply - reply_length,
                " %u %u %u %u", settings[i].enabled, settings[i].minutes,
                settings[i].degrees, settings[i].lead_seconds);
            if (get2) reply_length += (unsigned)snprintf(command_reply + reply_length,
                sizeof command_reply - reply_length, " %u", settings[i].pwm_period_s);
        }
        reply_length += (unsigned)snprintf(command_reply + reply_length,
            sizeof command_reply - reply_length, " %u %u\r\n", (unsigned)sound, (unsigned)data_output);
        return;
    }
    HeaterSettings candidate[HEATER_COUNT];
    bool candidate_sound, candidate_data;
    if (!command_settings(&cursor, candidate, &candidate_sound, &candidate_data, set2)) {
        command_error(id, "RANGE");
        return;
    }
    if (running) {
        command_error(id, "BUSY");
        return;
    }
    if (!lcd_ok || fault != NO_FAULT) {
        command_error(id, "STATE");
        return;
    }
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        if (!model_target_valid(&models[i], candidate[i].degrees)) {
            command_error(id, "RANGE"); return;
        }
    }
    bool changed = memcmp(candidate, settings, sizeof candidate) != 0
        || candidate_sound != sound || candidate_data != data_output;
    if (changed && !settings_save(candidate, candidate_sound, candidate_data, models)) {
        trip(FLASH_FAULT, HEATER_COUNT);
        command_error(id, "FLASH");
        return;
    }
    memcpy(settings, candidate, sizeof settings);
    sound = candidate_sound;
    data_output = candidate_data;
    telemetry_header = true;
    if (!sound) {
        buzzer_write(false);
        beep_duration = 0;
    }
    screen = HOME;
    selection = 0;
    reply_length = (unsigned)snprintf(command_reply, sizeof command_reply, "HT1 OK %u\r\n", id);
}

static void process_serial(void)
{
    static char line[192];
    static unsigned used;
    static bool discard;
    if (reply_length) {
        if (serial_write(command_reply, reply_length)) reply_length = 0;
        return;
    }
    /* Bound processing time even if the sender continuously floods RX. */
    for (unsigned budget = 0; budget < 32; ++budget) {
        int byte = serial_read();
        if (byte < 0) break;
        if (byte == '\n') {
            if (!discard) {
                line[used] = '\0';
                handle_command(line);
                if (reply_length >= 2) {
                    reply_length -= 2; /* Replace CRLF with CRC and CRLF. */
                    command_reply[reply_length] = '\0';
                    unsigned crc = command_crc(command_reply);
                    reply_length += (unsigned)snprintf(command_reply + reply_length,
                        sizeof command_reply - reply_length, " %u\r\n", crc);
                }
            }
            used = 0;
            discard = false;
            if (reply_length) break;
        } else if (byte != '\r' && !discard) {
            if (byte < 32 || byte > 126 || used + 1 >= sizeof line) {
                discard = true;
            } else {
                line[used++] = (char)byte;
            }
        }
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
    case 2: return config->degrees;
    case 3: return config->lead_seconds;
    case 4: return models[channel].enabled;
    default: return config->pwm_period_s;
    }
}

static void save_edit(void)
{
    if (draft == setting_value()) return;
    if (option == 4) {
        ThermalModel candidate_models[HEATER_COUNT];
        memcpy(candidate_models, models, sizeof candidate_models);
        candidate_models[channel].enabled = draft;
        if (!model_valid(&candidate_models[channel])
                || !model_target_valid(&candidate_models[channel], settings[channel].degrees)) return;
        if (settings_save(settings, sound, data_output, candidate_models)) {
            memcpy(models, candidate_models, sizeof models);
            memset(&model_states[channel], 0, sizeof model_states[channel]);
        } else {
            trip(FLASH_FAULT, channel);
        }
        return;
    }
    HeaterSettings candidate[HEATER_COUNT];
    memcpy(candidate, settings, sizeof candidate);
    switch (option) {
    case 0: candidate[channel].enabled = draft; break;
    case 1: candidate[channel].minutes = draft; break;
    case 2: candidate[channel].degrees = draft; break;
    case 3: candidate[channel].lead_seconds = draft; break;
    default: candidate[channel].pwm_period_s = draft; break;
    }
    if (settings_save(candidate, sound, data_output, models)) {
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
        channel = wrap(channel, step, HEATER_COUNT + 2);
        if (click == SHORT_CLICK) {
            if (channel >= HEATER_COUNT) {
                draft = channel == HEATER_COUNT ? sound : data_output;
                screen = channel == HEATER_COUNT ? SOUND_EDIT : DATA_EDIT;
            } else {
                option = 0;
                screen = OPTION;
            }
        }
        if (click == LONG_CLICK) screen = HOME;
        break;
    case OPTION:
        option = wrap(option, step, 6);
        if (click == SHORT_CLICK) {
            draft = setting_value();
            screen = EDIT;
        }
        if (click == LONG_CLICK) screen = CHANNEL;
        break;
    case EDIT:
        if ((option == 0 || (option == 4 && models[channel].value[M_DISK_CAPACITY])) && step) {
            draft = !draft;
        } else if (option == 1 && draft + step >= 0 && draft + step <= MAX_MINUTES) {
            draft += step;
        } else if (option == 2 && draft + step >= MIN_TARGET && draft + step <= MAX_TARGET) {
            if (model_target_valid(&models[channel], (unsigned)(draft + step))) draft += step;
        } else if (option == 3 && draft + step >= 0 && draft + step <= MAX_LEAD_SECONDS) {
            draft += step;
        } else if (option == 5 && draft + step >= 1 && draft + step <= MAX_PWM_PERIOD_S) {
            draft += step;
        }
        if (click == LONG_CLICK) {
            screen = OPTION;
            save_edit();
        }
        break;
    case SOUND_EDIT:
    case DATA_EDIT: {
        bool editing_data = screen == DATA_EDIT;
        bool *value = editing_data ? &data_output : &sound;
        if (step) draft = !draft;
        if (click == LONG_CLICK) {
            screen = CHANNEL;
            if (draft == *value) break;
            if (settings_save(settings, editing_data ? sound : draft,
                              editing_data ? draft : data_output, models)) {
                *value = draft;
                if (editing_data) telemetry_header = true;
                if (!editing_data && !sound) {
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
}

static void show_options(void)
{
    static const char *const label[] = { "Enable", "Time", "Temp", "Lead", "Profile", "PWM period" };
    int value = screen == EDIT ? draft : setting_value();
    snprintf(desired[0], sizeof desired[0], "Heater %02u", channel + 1);
    char marker = screen == EDIT ? '*' : '>';
    if (option == 4 && !models[channel].value[M_DISK_CAPACITY]) {
        snprintf(desired[1], sizeof desired[1], "%cProfile None", marker);
    } else if (option == 0 || option == 4) {
        snprintf(desired[1], sizeof desired[1], "%c%s %s", marker, label[option],
                 value ? "On" : "Off");
    } else if (option == 1 && value == 0) {
        snprintf(desired[1], sizeof desired[1], "%cTime Inf", marker);
    } else {
        snprintf(desired[1], sizeof desired[1], "%c%s %d%s", marker, label[option],
                 value, option == 1 ? " min" : option == 2 ? " C" : " s");
    }
}

static void draw(uint32_t display_ms)
{
    if (fault != NO_FAULT) {
        const char *message = fault == SENSOR_FAULT ? "Sensor error" :
                              fault == OVERHEAT ? "Overtemperature" :
                              fault == MODEL_FAULT ? "Profile error" : "Save failed";
        snprintf(desired[0], sizeof desired[0], "%s", message);
        if (fault_channel < HEATER_COUNT) {
            snprintf(desired[1], sizeof desired[1], "H%u Click to ack", fault_channel + 1);
        } else {
            snprintf(desired[1], sizeof desired[1], "Click to ack");
        }
    } else if (screen == CHANNEL || screen == SOUND_EDIT || screen == DATA_EDIT) {
        snprintf(desired[0], sizeof desired[0], "Options");
        if (channel >= HEATER_COUNT) {
            bool editing = screen == SOUND_EDIT || screen == DATA_EDIT;
            bool value = channel == HEATER_COUNT ? sound : data_output;
            snprintf(desired[1], sizeof desired[1], "%c%s %s",
                     editing ? '*' : '>', channel == HEATER_COUNT ? "Sound" : "Data output",
                     (editing ? draft : value) ? "On" : "Off");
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
        char power_label[5];
        unsigned percent = model_states[i].power_permille / 10;
        snprintf(power_label, sizeof power_label, "P%u", percent > 100 ? 100 : percent);
        const char *state = !settings[i].enabled ? "Off" :
                            expired[i] ? "Done" : models[i].enabled ?
                            power_label : energized[i] ? "Heat" : "Idle";
        if (temperature[i] < 0) {
            snprintf(desired[1], sizeof desired[1], "H%u Sensor error", i + 1);
        } else {
            unsigned temp = (unsigned)temperature[i];
            snprintf(desired[1], sizeof desired[1], "H%c %u.%02uC %.4s", (char)('1' + i),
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

static char *format_u64(uint64_t value, char buffer[21])
{
    /* Avoid long-long printf formats, which newlib-nano does not support. */
    char *digit = buffer + 20;
    *digit = '\0';
    do {
        *--digit = '0' + value % 10;
        value /= 10;
    } while (value);
    return digit;
}

static void output_telemetry(uint64_t uptime_ms)
{
    if (!data_output) return;
    static const char header[] =
        "uptime_ms,run_ms,running,lcd_ok,fault,fault_channel,"
        "h1_enabled,h1_target_c,h1_temp_c,h1_output,h1_done,"
        "h2_enabled,h2_target_c,h2_temp_c,h2_output,h2_done\r\n";
    char temperatures[HEATER_COUNT][16];
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        temperatures[i][0] = '\0';
        if (temperature[i] >= 0) {
            unsigned quarters = (unsigned)temperature[i];
            snprintf(temperatures[i], sizeof temperatures[i], "%u.%02u",
                     quarters / 4, quarters % 4 * 25);
        }
    }

    char uptime[21], elapsed[21];
    char message[384];
    int length = snprintf(message, sizeof message,
        "%s%s,%s,%d,%d,%u,%u,%u,%u,%s,%d,%d,%u,%u,%s,%d,%d\r\n",
        telemetry_header ? header : "", format_u64(uptime_ms, uptime),
        format_u64(elapsed_ms, elapsed), running, lcd_ok, (unsigned)fault,
        fault != NO_FAULT && fault_channel < HEATER_COUNT ? fault_channel + 1 : 0,
        (unsigned)settings[0].enabled, (unsigned)settings[0].degrees,
        temperatures[0], energized[0], expired[0],
        (unsigned)settings[1].enabled, (unsigned)settings[1].degrees,
        temperatures[1], energized[1], expired[1]);
    /* Drop a sample if TX is busy; control and sensor polling never wait for USART. */
    if (length > 0 && (unsigned)length < sizeof message
        && serial_write(message, (unsigned)length)) {
        telemetry_header = false;
    }
}

int main(void)
{
    board_init();
    watchdog_start();
    settings_load(settings, &sound, &data_output, models);
    lcd_ok = lcd_init();

    uint32_t previous = HAL_GetTick();
    uint64_t uptime_ms = previous;
    uint32_t last_sample = previous;
    uint32_t last_draw = previous - 100;
    uint32_t display_ms = 0;
    for (;;) {
        uint32_t now = HAL_GetTick();
        update_buzzer(now);
        uint32_t delta = now - previous;
        previous = now;
        uptime_ms += delta;
        display_ms = (display_ms + delta) % 20000;
        if (running) elapsed_ms += delta;
        bool sampled = now - last_sample >= SAMPLE_MS;
        if (sampled) {
            last_sample = now;
            for (unsigned i = 0; i < HEATER_COUNT; ++i) {
                temperature[i] = temperature_read(i);
                update_trend(i, now);
                model_update(&model_states[i], &models[i], temperature[i], temperature_rate[i], now, energized[i]);
            }
        }

        process_serial();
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
        if (sampled) output_telemetry(uptime_ms);
        watchdog_feed();
    }
}
