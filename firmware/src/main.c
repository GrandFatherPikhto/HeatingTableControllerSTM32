#include "controller.h"
#include "encoder.h"
#include "stm32f1xx_hal.h"
#include <stdio.h>
#include <string.h>
#include <limits.h>

enum { SAMPLE_MS = POWER_PACKET_MS, LCD_RETRY_MS = 500, HYSTERESIS_QUARTERS = 8, LCD_COLUMNS = 16 };
enum { MENU_BEEP_MS = 35, START_BEEP_MS = 120, START_BEEP_GAP_MS = 80, STOP_BEEP_MS = 650 };
typedef enum { HOME, CHANNEL, OPTION, EDIT, SOUND_EDIT, DATA_EDIT, PROGRAM_SELECT } Screen;
typedef enum { NO_CLICK, SHORT_CLICK, LONG_CLICK } Click;
typedef enum { NO_FAULT, SENSOR_FAULT, OVERHEAT, FLASH_FAULT, MODEL_FAULT, LCD_FAULT, WATCHDOG_FAULT } Fault;

static HeaterSettings settings[HEATER_COUNT];
static ThermalModel models[HEATER_COUNT];
static ModelState model_states[HEATER_COUNT];
static int temperature[HEATER_COUNT] = { TEMP_NOT_SAMPLED, TEMP_NOT_SAMPLED };
static uint16_t raw_frame[HEATER_COUNT];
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
static int fault_temperature;
static uint16_t fault_frame;
static Screen screen;
static unsigned selection;
static unsigned channel;
static unsigned option;
static int draft;
static unsigned program_cursor, program_stage;
static uint32_t program_hold_ms, program_sample_ms;
static bool program_previous_band;
static struct {
    uint32_t window_started, integral_sample_ms;
    unsigned base_power_pct;
    float integral_pp;
    bool initialized, approaching, at_target, integral_seen;
} program_pwm;

enum { STOP_NONE, STOP_LOCAL, STOP_REMOTE, STOP_DONE, STOP_FAULT, STOP_LINK };
typedef struct {
    ControllerConfiguration saved, draft;
    uint32_t revision, hash, saved_hash;
    unsigned observed_selection;
    bool initialized, ram, draft_open;
    uint32_t draft_token, draft_revision, draft_mask, draft_ms;
    uint32_t draft_steps[(PROGRAM_STEPS + 31) / 32];
    uint32_t arm_counter, armed_token, armed_revision, armed_hash;
    unsigned arm_request;
    uint32_t last_start_token, last_session, last_mode, last_lease;
    uint32_t run_sequence, run_session, mode, lease_ms, renewed_ms;
    unsigned stop_reason;
} ControlInterface;
static ControlInterface control;
static void control_reset(void);
static void control_refresh(void);
static void control_tick(uint32_t now);
static bool persist_configuration(const HeaterSettings *heaters, bool new_sound, bool new_data,
                                  const ThermalModel *new_models, const ProgramBank *bank);

static char desired[2][LCD_COLUMNS + 1];
static char displayed[2][LCD_COLUMNS];
static char command_reply[160];
static unsigned reply_length;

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
static unsigned start_beeps_left;
static bool beep_gap;

static void cancel_beep(void)
{
    buzzer_write(false);
    beep_duration = 0;
    start_beeps_left = 0;
    beep_gap = false;
}

static void beep(uint32_t duration)
{
    /* Menu and stage feedback must not interrupt start/stop signals. */
    if (!sound || duration <= beep_duration
        || (start_beeps_left && duration < STOP_BEEP_MS)) return;
    start_beeps_left = 0;
    beep_gap = false;
    beep_started = HAL_GetTick();
    beep_duration = duration;
    buzzer_write(true);
}

static void beep_start(void)
{
    if (!sound) return;

    /* Give a new session a distinct first pulse after an ongoing stop tone. */
    beep_gap = beep_duration == STOP_BEEP_MS;
    start_beeps_left = 3;
    beep_started = HAL_GetTick();
    beep_duration = beep_gap ? START_BEEP_GAP_MS : START_BEEP_MS;
    buzzer_write(!beep_gap);
}

static void update_buzzer(uint32_t now)
{
    if (!beep_duration || now - beep_started < beep_duration) return;

    if (beep_gap) {
        beep_gap = false;
        beep_duration = START_BEEP_MS;
        buzzer_write(true);
    } else if (start_beeps_left && --start_beeps_left) {
        beep_gap = true;
        beep_duration = START_BEEP_GAP_MS;
        buzzer_write(false);
    } else {
        cancel_beep();
        return;
    }
    beep_started = now;
}

static void set_output(unsigned i, bool on)
{
    heater_write(i, on);
    energized[i] = on;
}

static const HeatingProgram *selected_program(void)
{
    return program_bank.selected && program_bank.selected <= program_bank.count
        ? &program_bank.items[program_bank.selected - 1] : NULL;
}

static HeaterSettings active_config(unsigned i)
{
    HeaterSettings config = settings[i];
    const HeatingProgram *p = selected_program();
    if (p) {
        config.enabled = p->channel == i + 1;
        config.minutes = 0; /* Program timing starts at temperature, separately. */
        if (config.enabled) {
            config.degrees = program_step(&program_bank, p, program_stage < p->step_count ? program_stage : 0)->degrees;
            config.pwm_period_s = p->pwm_period_s;
        }
    }
    return config;
}

static bool program_model_valid(const HeatingProgram *p)
{
    const ThermalModel *m = &models[p->channel - 1];
    if (!model_valid(m)) return false;
    for (unsigned i = 0; i < p->step_count; ++i)
        if (!model_target_valid(m, program_step(&program_bank, p, i)->degrees)) return false;
    return true;
}

static void stop(void)
{
    running = false;
    memset(&program_pwm, 0, sizeof program_pwm);
    if (start_beeps_left) cancel_beep();
    control.mode = control.lease_ms = control.armed_token = 0;
    control.stop_reason = completed ? STOP_DONE : STOP_LOCAL;
    program_previous_band = false;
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
    const HeatingProgram *p = selected_program();
    unsigned limit = TRIP_C;
    if (p && p->channel == i + 1)
        limit = program_step(&program_bank, p, program_stage < p->step_count ? program_stage : 0)->trip_c;
    return temperature[i] >= (int)(limit * 4) ? OVERHEAT : NO_FAULT;
}

static void trip(Fault reason, unsigned i)
{
    stop();
    fault = reason;
    fault_channel = i;
    if (reason == SENSOR_FAULT) {
        fault_temperature = temperature[i];
        fault_frame = raw_frame[i];
    }
    control.stop_reason = STOP_FAULT;
}

static void start(void)
{
    const HeatingProgram *p = selected_program();
    if (p && !program_model_valid(p)) { trip(MODEL_FAULT, p->channel - 1); return; }
    program_stage = 0;
    program_hold_ms = 0;
    program_sample_ms = HAL_GetTick();
    program_previous_band = false;
    bool enabled = false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        HeaterSettings config = active_config(i);
        if (!config.enabled) continue;
        enabled = true;
        Fault reason = temperature_fault(i);
        if (reason != NO_FAULT) {
            trip(reason, i);
            return;
        }
        if (!model_valid(&models[i]) || !model_target_valid(&models[i], config.degrees)) {
            trip(MODEL_FAULT, i);
            return;
        }
    }
    if (enabled) {
        elapsed_ms = 0;
        memset(&program_pwm, 0, sizeof program_pwm);
        memset(expired, 0, sizeof expired);
        for (unsigned i = 0; i < HEATER_COUNT; ++i) model_control_reset(&model_states[i]);
        completed = false;
        running = true;
        control.armed_token = control.mode = control.lease_ms = control.run_session = 0;
        control.stop_reason = STOP_NONE;
        ++control.run_sequence;
        beep_start();
    }
}

/* Explicit program stages use the measured temperature and a wall-clock PWM
 * window. Observer resets and missed sensor samples cannot restart the window. */
static bool program_power_output(unsigned i, const ProgramStep *step, unsigned period_s,
                                 const ControlTuning *tuning)
{
    int target = step->degrees * 4;
    int cutoff = target - step->ramp_cutoff_delta_c * 4;
    if (temperature[i] >= cutoff) program_pwm.approaching = true;
    else if (temperature[i] < cutoff - HYSTERESIS_QUARTERS) program_pwm.approaching = false;

    if (temperature[i] >= target) program_pwm.at_target = true;
    else if (temperature[i] <= target - HYSTERESIS_QUARTERS) program_pwm.at_target = false;

    unsigned integral_time = tuning_values(tuning)[T_INTEGRAL_TIME];
    if (!integral_time || !step->approach_power_pct) program_pwm.integral_pp = 0;
    /* Use sensor timestamps, independent of observer resets and foreground speed.
     * One degree of error for integral_time seconds changes power by one point.
     * Clamping the stored correction prevents windup and allows prompt unwinding. */
    uint32_t sample_ms = trend_sample_ms[i];
    uint32_t dt = sample_ms - program_pwm.integral_sample_ms;
    if (!program_pwm.integral_seen || dt) {
        bool fresh = program_pwm.integral_seen && dt <= 1000;
        program_pwm.integral_sample_ms = sample_ms;
        program_pwm.integral_seen = true;
        int error = target - temperature[i];
        if (fresh && integral_time && step->approach_power_pct && program_pwm.approaching
                && error >= -20 && error <= 20) {
            float correction = program_pwm.integral_pp + (float)error * dt / (4000.0f * integral_time);
            float lower = step->approach_power_pct < 10 ? -(float)step->approach_power_pct : -10;
            unsigned room = step->max_power_pct - step->approach_power_pct;
            float upper = room < 10 ? (float)room : 10;
            program_pwm.integral_pp = correction < lower ? lower : correction > upper ? upper : correction;
        }
    }

    unsigned base_power = program_pwm.at_target ? 0 :
        program_pwm.approaching ? step->approach_power_pct : step->max_power_pct;
    unsigned power = base_power * 10;
    if (program_pwm.approaching && !program_pwm.at_target && step->approach_power_pct)
        power = (unsigned)((step->approach_power_pct + program_pwm.integral_pp) * 10 + .5f);
    uint32_t now = HAL_GetTick();
    uint32_t period = period_s * 1000U;
    /* Only a ramp/approach/target transition restarts the off-first window.
     * Integral duty adjustments keep its phase, even if they occur every sample. */
    if (!program_pwm.initialized || base_power != program_pwm.base_power_pct) {
        program_pwm.window_started = now;
        program_pwm.base_power_pct = base_power;
        program_pwm.initialized = true;
    }
    uint32_t position = (now - program_pwm.window_started) % period;
    program_pwm.window_started = now - position;
    model_states[i].power_permille = power;
    model_states[i].approaching = program_pwm.approaching;
    /* Start the reduced-power window with its off interval at the cutoff. */
    return position >= period * (1000 - power) / 1000;
}

static void regulate(void)
{
    bool active = false;
    bool just_expired = false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        HeaterSettings config = active_config(i);
        if (!config.enabled) { set_output(i, false); continue; }
        Fault reason = temperature_fault(i);
        if (reason != NO_FAULT) {
            trip(reason, i);
            return;
        }
        if (!expired[i] && config.minutes
            && elapsed_ms >= config.minutes * 60000UL) {
            just_expired = true;
            expired[i] = true;
        }
        if (expired[i]) {
            set_output(i, false);
            model_control_reset(&model_states[i]);
            continue;
        }
        active = true;
        const HeatingProgram *p = selected_program();
        const ProgramStep *step = p ? program_step(&program_bank, p, program_stage) : NULL;
        if (step && step->ramp_cutoff_delta_c) {
            set_output(i, program_power_output(i, step, config.pwm_period_s, &p->tuning));
            continue;
        }
        int target = config.degrees * 4;
        int threshold = energized[i] ? target : target - HYSTERESIS_QUARTERS + 1;
        int predicted = temperature[i];
        if (models[i].enabled) {
            if (!model_target_valid(&models[i], config.degrees)) {
                trip(MODEL_FAULT, i);
                return;
            }
            ControlTuning tuning = {0};
            if (p) {
                tuning = p->tuning;
                tuning.value[T_MAX_POWER] = step->max_power_pct;
                tuning.value[T_RAMP_DELTA] = step->ramp_cutoff_delta_c;
                tuning.value[T_APPROACH_POWER] = step->approach_power_pct;
            }
            set_output(i, model_power_output_tuned(&model_states[i], &models[i], temperature[i],
                                                   config.degrees, config.pwm_period_s, &tuning));
            continue;
        } else if (temperature_rate[i] > 0) {
            predicted += (int32_t)((int64_t)temperature_rate[i] * config.lead_seconds / 1000);
        }
        set_output(i, predicted < threshold);
    }
    if (just_expired) beep(STOP_BEEP_MS);
    if (!active) {
        completed = true;
        stop();
    }
}

/* Called once per fresh sensor sample. Time outside the band never counts. */
static void program_tick(uint32_t now)
{
    const HeatingProgram *p = selected_program();
    if (!running || !p) return;
    unsigned channel_index = p->channel - 1;
    uint32_t dt = now - program_sample_ms;
    program_sample_ms = now;
    const ProgramStep *step = program_step(&program_bank, p, program_stage);
    int error = temperature[channel_index] - step->degrees * 4;
    bool band = temperature[channel_index] >= 0 && error >= -PROGRAM_BAND_QUARTERS
        && error <= PROGRAM_BAND_QUARTERS
        && (step->ramp_cutoff_delta_c || !models[channel_index].enabled || model_states[channel_index].reliable);
    if (band && program_previous_band && dt <= 1000) program_hold_ms += dt;
    program_previous_band = band;
    unsigned minutes = step->minutes;
    if (!minutes || program_hold_ms < minutes * 60000UL) return;
    if (program_stage + 1 >= p->step_count) {
        completed = true;
        expired[channel_index] = true;
        stop();
        beep(STOP_BEEP_MS);
    } else {
        ++program_stage;
        memset(&program_pwm, 0, sizeof program_pwm);
        program_hold_ms = 0;
        program_previous_band = false;
        set_output(channel_index, false);
        model_control_reset(&model_states[channel_index]);
        beep(START_BEEP_MS);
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

static bool command_name(const char **cursor, char *name)
{
    const char *p = *cursor;
    if (*p == ' ') ++p;
    unsigned length = 0;
    while (*p && *p != ' ') {
        char c = *p++;
        if (length >= PROGRAM_NAME || !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                || (c >= '0' && c <= '9') || c == '_' || c == '-')) return false;
        name[length++] = c;
    }
    name[length] = 0;
    *cursor = p;
    return length != 0;
}

#include "control_protocol.inc"

static void handle_command(char *line)
{
    if (strncmp(line, "HT1 ", 4)) return;
    const char *space = strchr(line + 4, ' ');
    if (!space || space - (line + 4) >= 16) return;
    char operation[16] = {0};
    memcpy(operation, line + 4, (size_t)(space - (line + 4)));
    bool get2 = !strcmp(operation, "GET2"), set2 = !strcmp(operation, "SET2");
    bool mset2 = !strcmp(operation, "MSET2");
    bool get = get2 || !strcmp(operation, "GET"), mget = !strcmp(operation, "MGET");
    bool mset = mset2 || !strcmp(operation, "MSET");
    bool extended = control_command_known(operation);
    if (!extended && !get && !set2
            && !mget && !mset && strcmp(operation, "SET")) return;
    const char *cursor = space + 1;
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
    control_refresh();
    if (extended) { control_command(operation, id, cursor); return; }
    /* Old clients promise persistent writes. Do not silently persist or edit an
     * experimental RAM configuration through legacy SET/MSET/PSET commands. */
    if (control.ram && !get && !mget) { command_error(id, "RAM"); return; }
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
        ProgramBank manual_bank = program_bank; manual_bank.selected = 0;
        bool changed = memcmp(candidate_models, models, sizeof models)
            || memcmp(candidate, settings, sizeof settings)
            || sound != candidate_sound || data_output != candidate_data;
        if (changed && !persist_configuration(candidate, candidate_sound, candidate_data, candidate_models, &manual_bank)) {
            trip(FLASH_FAULT, i);
            command_error(id, "FLASH"); return;
        }
        program_bank = manual_bank;
        memcpy(settings, candidate, sizeof settings);
        memcpy(models, candidate_models, sizeof models);
        sound = candidate_sound;
        data_output = candidate_data;
        if (!sound) cancel_beep();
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
    ProgramBank manual_bank = program_bank;
    manual_bank.selected = 0;
    bool changed = memcmp(candidate, settings, sizeof candidate) != 0
        || candidate_sound != sound || candidate_data != data_output || program_bank.selected;
    if (changed && !persist_configuration(candidate, candidate_sound, candidate_data, models, &manual_bank)) {
        trip(FLASH_FAULT, HEATER_COUNT);
        command_error(id, "FLASH");
        return;
    }
    program_bank = manual_bank;
    program_stage = program_hold_ms = 0;
    memcpy(settings, candidate, sizeof settings);
    sound = candidate_sound;
    data_output = candidate_data;
    telemetry_header = true;
    if (!sound) cancel_beep();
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
    }
    /* Bound processing time even if the sender continuously floods RX. */
    for (unsigned budget = 0; budget < 32; ++budget) {
        int byte = serial_read();
        if (byte < 0) break;
        if (byte == '\n') {
            if (!discard) {
                line[used] = '\0';
                bool dispatch = !reply_length || strncmp(line, "HT1 STOP ", 9) == 0;
                if (dispatch) handle_command(line);
                if (dispatch && reply_length >= 2) {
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
        if (persist_configuration(settings, sound, data_output, candidate_models, &program_bank)) {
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
    if (persist_configuration(candidate, sound, data_output, models, &program_bank)) {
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
        selection = wrap(selection, step, 3);
        if (click == SHORT_CLICK) {
            if (selection == 0) {
                start();
            } else if (selection == 1) {
                channel = 0;
                screen = CHANNEL;
            } else {
                program_cursor = program_bank.selected;
                screen = PROGRAM_SELECT;
            }
        }
        break;
    case PROGRAM_SELECT:
        program_cursor = wrap(program_cursor, step, program_bank.count + 1);
        if (click == SHORT_CLICK) {
            if (program_cursor && !program_model_valid(&program_bank.items[program_cursor - 1])) {
                trip(MODEL_FAULT, program_bank.items[program_cursor - 1].channel - 1);
                break;
            }
            ProgramBank candidate = program_bank;
            candidate.selected = program_cursor;
            if (candidate.selected != program_bank.selected
                    && !persist_configuration(settings, sound, data_output, models, &candidate)) {
                trip(FLASH_FAULT, HEATER_COUNT);
                break;
            }
            program_bank = candidate;
            program_stage = program_hold_ms = 0;
            program_previous_band = false;
            completed = false;
            elapsed_ms = 0;
            memset(expired, 0, sizeof expired);
            screen = HOME;
            selection = 0;
        }
        if (click == LONG_CLICK) { screen = HOME; selection = 2; }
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
            if (persist_configuration(settings, editing_data ? sound : draft,
                              editing_data ? draft : data_output, models, &program_bank)) {
                *value = draft;
                if (editing_data) telemetry_header = true;
                if (!editing_data && !sound) cancel_beep();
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

static const char *temperature_error_name(int error)
{
    switch (error) {
    case TEMP_SPI_ERROR: return "SPI error";
    case TEMP_BAD_FRAME: return "Bad frame";
    case TEMP_OPEN: return "TC open";
    case TEMP_ZERO: return "Zero reading";
    default: return "Not sampled";
    }
}

static bool temperature_has_frame(int error)
{
    return error == TEMP_BAD_FRAME || error == TEMP_OPEN || error == TEMP_ZERO;
}

static void draw_status_temperature(uint32_t display_ms)
{
    unsigned i = ((running ? elapsed_ms : display_ms) / 10000) % HEATER_COUNT;
    HeaterSettings first = active_config(0), second = active_config(1);
    if (first.enabled != second.enabled) {
        i = first.enabled ? 0 : 1;
    } else if (!first.enabled && !second.enabled) {
        snprintf(desired[1], sizeof desired[1], "Heaters Off");
        return;
    }
    HeaterSettings config = active_config(i);
    char power_label[5];
    unsigned percent = model_states[i].power_permille / 10;
    snprintf(power_label, sizeof power_label, "P%u", percent > 100 ? 100 : percent);
    const char *state = !config.enabled ? "Off" :
                        expired[i] ? "Done" : (models[i].enabled || selected_program()) ?
                        power_label : energized[i] ? "Heat" : "Idle";
    if (temperature[i] < 0) {
        snprintf(desired[1], sizeof desired[1], "H%u %s", i + 1,
                 temperature_error_name(temperature[i]));
    } else {
        unsigned temp = (unsigned)temperature[i];
        snprintf(desired[1], sizeof desired[1], "H%c %u.%02uC %.4s", (char)('1' + i),
                 (temp / 4) % 1024, temp % 4 * 25, state);
    }
}

static void draw(uint32_t display_ms)
{
    if (fault == SENSOR_FAULT) {
        snprintf(desired[0], sizeof desired[0], "H%u %s", fault_channel + 1,
                 temperature_error_name(fault_temperature));
        if (temperature_has_frame(fault_temperature)) {
            snprintf(desired[1], sizeof desired[1], "0x%04X Click ack", (unsigned)fault_frame);
        } else {
            snprintf(desired[1], sizeof desired[1], "Click to ack");
        }
    } else if (fault != NO_FAULT) {
        const char *message = fault == OVERHEAT ? "Overtemperature" :
                              fault == MODEL_FAULT ? "Profile error" :
                              fault == LCD_FAULT ? "LCD error" :
                              fault == WATCHDOG_FAULT ? "Watchdog reset" : "Save failed";
        snprintf(desired[0], sizeof desired[0], "%s", message);
        if (fault_channel < HEATER_COUNT) {
            snprintf(desired[1], sizeof desired[1], "H%u Click to ack", fault_channel + 1);
        } else {
            snprintf(desired[1], sizeof desired[1], "Click to ack");
        }
    } else if (!running && control.stop_reason == STOP_LINK && screen == HOME) {
        snprintf(desired[0], sizeof desired[0], "Link timeout");
        snprintf(desired[1], sizeof desired[1], "Click to start");
    } else if (screen == PROGRAM_SELECT) {
        snprintf(desired[0], sizeof desired[0], "Programs");
        snprintf(desired[1], sizeof desired[1], ">%s", program_cursor
            ? program_bank.items[program_cursor - 1].name : "Manual");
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
    } else if (selection == 2) {
        snprintf(desired[0], sizeof desired[0], ">Programs");
        draw_status_temperature(display_ms);
    } else if (selection == 1) {
        snprintf(desired[0], sizeof desired[0], ">Options");
        draw_status_temperature(display_ms);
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
        const HeatingProgram *p = selected_program();
        if (p) {
            if (running && elapsed_ms % 10000 >= 5000) {
                unsigned minutes = program_step(&program_bank, p, program_stage)->minutes;
                if (!program_previous_band) snprintf(desired[0], sizeof desired[0], "Ramp %uC", program_step(&program_bank, p, program_stage)->degrees);
                else if (!minutes) snprintf(desired[0], sizeof desired[0], "Hold Inf");
                else {
                    unsigned left = (minutes * 60000UL - program_hold_ms + 999) / 1000;
                    snprintf(desired[0], sizeof desired[0], "Hold %u:%02u", left / 60, left % 60);
                }
            } else if (completed) snprintf(desired[0], sizeof desired[0], "Done %.11s", p->name);
            else snprintf(desired[0], sizeof desired[0], "%.8s %u/%u", p->name, program_stage+1, p->step_count);
        }
        draw_status_temperature(display_ms);
    }
    for (unsigned row = 0; row < 2; ++row) {
        size_t length = strlen(desired[row]);
        memset(desired[row] + length, ' ', LCD_COLUMNS - length);
    }
    if (running) {
        desired[0][LCD_COLUMNS - 1] = LCD_RUN_ICON;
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

    HeaterSettings first = active_config(0), second = active_config(1);
    char uptime[21], elapsed[21];
    char message[384];
    int length = snprintf(message, sizeof message,
        "%s%s,%s,%d,%d,%u,%u,%u,%u,%s,%d,%d,%u,%u,%s,%d,%d\r\n",
        telemetry_header ? header : "", format_u64(uptime_ms, uptime),
        format_u64(elapsed_ms, elapsed), running, lcd_ok, (unsigned)fault,
        fault != NO_FAULT && fault_channel < HEATER_COUNT ? fault_channel + 1 : 0,
        (unsigned)first.enabled, (unsigned)first.degrees,
        temperatures[0], energized[0], expired[0],
        (unsigned)second.enabled, (unsigned)second.degrees,
        temperatures[1], energized[1], expired[1]);
    /* Drop a sample if TX is busy; control and sensor polling never wait for USART. */
    if (length > 0 && (unsigned)length < sizeof message
        && serial_write(message, (unsigned)length)) {
        telemetry_header = false;
    }
}

int main(void)
{
    bool watchdog_reset = watchdog_reset_detected();
    board_init();
    watchdog_start();
    settings_load(settings, &sound, &data_output, models);
    control_reset();
    lcd_ok = lcd_init();
    if (!lcd_ok) trip(LCD_FAULT, HEATER_COUNT);
    else if (watchdog_reset) trip(WATCHDOG_FAULT, HEATER_COUNT);
    encoder_discard();

    uint32_t previous = HAL_GetTick();
    uint32_t last_lcd_retry = previous;
    uint64_t uptime_ms = previous;
    uint32_t last_sample = previous;
    uint32_t last_draw = previous - 100;
    uint32_t display_ms = 0;
    for (;;) {
        uint32_t now = HAL_GetTick();
        update_buzzer(now);
        control_tick(now);
        uint32_t delta = now - previous;
        previous = now;
        uptime_ms += delta;
        display_ms = (display_ms + delta) % 20000;
        if (running) elapsed_ms += delta;
        bool sampled = now - last_sample >= SAMPLE_MS;
        if (sampled) {
            for (unsigned i = 0; i < HEATER_COUNT; ++i) {
                temperature[i] = temperature_read(i, &raw_frame[i]);
                update_trend(i, now);
                bool forecast = true;
                const HeatingProgram *p = selected_program();
                if (running && p) {
                    const ProgramStep *stage = program_step(&program_bank, p, program_stage);
                    forecast = p->channel == i + 1 && !stage->ramp_cutoff_delta_c;
                }
                model_update(&model_states[i], &models[i], temperature[i], temperature_rate[i],
                             now, energized[i], forecast);
            }
            last_sample = HAL_GetTick();
        }

        process_serial();
        Click click = button_click(GPIOA->IDR, now);
        if (lcd_ok) {
            int step = encoder_read();
            handle_input(step, click);
            if (running) regulate();
            if (running && sampled) {
                program_tick(now);
                if (running) regulate();
            }

            if (step || click != NO_CLICK || now - last_draw >= 100) {
                last_draw = now;
                draw(display_ms);
            }
            lcd_ok = refresh_lcd();
            if (!lcd_ok) {
                if (fault == NO_FAULT) trip(LCD_FAULT, HEATER_COUNT);
                else {
                    stop();
                    control.stop_reason = STOP_FAULT;
                }
                screen = HOME;
                selection = 0;
                encoder_discard();
                last_lcd_retry = HAL_GetTick();
            }
        } else {
            encoder_discard();
            if (now - last_lcd_retry >= LCD_RETRY_MS) {
                lcd_ok = lcd_init();
                last_lcd_retry = HAL_GetTick();
                if (lcd_ok) {
                    memset(displayed, 0, sizeof displayed);
                    draw(display_ms);
                    encoder_discard();
                    button_click(GPIOA->IDR, last_lcd_retry);
                }
            }
        }
        if (sampled) output_telemetry(uptime_ms);
        watchdog_feed();
    }
}
