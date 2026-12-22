#define _GNU_SOURCE
#include <assert.h>
#include <limits.h>
#include <sys/mman.h>
#include "../../src/encoder.c"
#include "../../src/thermal_model.c"
#include "../../src/settings.c"
#define main controller_main
#include "../../src/main.c"
#undef main

GPIO_TypeDef test_gpio;
static int fail_program_after = -1;
static bool tx_ready = true;
static unsigned messages;
static char captured[384];
static const char *incoming;

static uint32_t test_clock_ms = 1000;
static bool test_buzzer_on;
uint32_t HAL_GetTick(void) { return test_clock_ms; }
void board_init(void) {}
bool watchdog_reset_detected(void) { return false; }
void watchdog_start(void) {}
void watchdog_feed(void) {}
int serial_read(void) { return incoming && *incoming ? (uint8_t)*incoming++ : -1; }
void heater_write(unsigned i, bool on) { (void)i; (void)on; }
void buzzer_write(bool on) { test_buzzer_on = on; }
int temperature_read(unsigned i, uint16_t *frame) { (void)i; *frame = 400 << 3; return 400; }
bool lcd_init(void) { return true; }
bool lcd_write(unsigned r, unsigned c, char v) { (void)r; (void)c; (void)v; return true; }

bool serial_write(const char *data, unsigned length)
{
    if (!tx_ready) return false;
    assert(length < sizeof captured);
    memcpy(captured, data, length);
    captured[length] = '\0';
    ++messages;
    return true;
}

HAL_StatusTypeDef HAL_FLASH_Unlock(void) { return HAL_OK; }
HAL_StatusTypeDef HAL_FLASH_Lock(void) { return HAL_OK; }
HAL_StatusTypeDef HAL_FLASHEx_Erase(FLASH_EraseInitTypeDef *erase, uint32_t *failed)
{
    assert(erase->NbPages == 1);
    assert(erase->PageAddress == pages[0] || erase->PageAddress == pages[1]);
    memset((void *)(uintptr_t)erase->PageAddress, 0xFF, 1024);
    *failed = UINT32_MAX;
    return HAL_OK;
}

HAL_StatusTypeDef HAL_FLASH_Program(uint32_t type, uint32_t address, uint64_t data)
{
    (void)type;
    if (fail_program_after == 0) return HAL_ERROR;
    if (fail_program_after > 0) --fail_program_after;
    uint16_t *word = (uint16_t *)(uintptr_t)address;
    assert(*word == 0xFFFF);
    *word = (uint16_t)data;
    return HAL_OK;
}

static void reboot_settings(void)
{
    current_page = -1;
    sequence = 0;
    settings_load(settings, &sound, &data_output, models);
    control_reset();
}

static void test_settings(void)
{
    void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(flash != MAP_FAILED); memset(flash, 0xFF, 4096);
    reboot_settings();
    assert(sound && !data_output && !settings[0].enabled);
    settings[0] = (HeaterSettings){1, 0, 80, 40, 2};
    assert(settings_save(settings, false, true, models));
    reboot_settings(); assert(!sound && data_output && settings[0].degrees == 80);
    fail_program_after = 4;
    assert(!settings_save(settings, true, false, models)); fail_program_after = -1;
    reboot_settings(); assert(!sound && data_output);
    uint16_t *record = (uint16_t *)(uintptr_t)pages[current_page];
    record[0] = 8; /* Old formats are deliberately rejected, no migration. */
    reboot_settings(); assert(settings[0].degrees == 100 && !program_bank.count);
    assert(munmap(flash, 4096) == 0);
}

static void test_prediction(void)
{
    fault = NO_FAULT;
    settings[0] = (HeaterSettings){ 1, 0, 100, 60, DEFAULT_PWM_PERIOD_S };
    settings[1].enabled = 0;
    expired[0] = false;
    running = true;
    temperature[0] = 320;  /* 80 C, rising at 0.5 C/s: forecast is 110 C. */
    temperature_rate[0] = 2000;
    energized[0] = true;
    regulate();
    assert(!energized[0]);
    settings[0].lead_seconds = 0;
    regulate();
    assert(energized[0]);  /* Lead=0 preserves the original thermostat. */
    settings[0].lead_seconds = 60;
    temperature_rate[0] = -2000;
    regulate();
    assert(energized[0]);  /* A cooling trend cannot predict a temperature below the sensor. */

    trend_ready[0] = false;
    for (unsigned step = 0; step <= 200; ++step) {
        temperature[0] = 100 + 2 * (int)step;  /* 2 C/s ramp. */
        update_trend(0, 0xFFFFFF00U + step * 250U);
    }
    assert(temperature_rate[0] > 7500 && temperature_rate[0] <= 8100);
    temperature[0] = -1;
    update_trend(0, 50000);
    assert(!trend_ready[0] && temperature_rate[0] == 0);
    stop();
}

static void test_overtemperature(void)
{
    for (unsigned channel = 0; channel < HEATER_COUNT; ++channel) {
        fault = NO_FAULT;
        completed = false;
        for (unsigned i = 0; i < HEATER_COUNT; ++i) {
            settings[i] = (HeaterSettings){ 1, 0, 250, 0, DEFAULT_PWM_PERIOD_S };
            temperature[i] = 200 * 4;
            temperature_rate[i] = 0;
            expired[i] = false;
        }
        start();
        regulate();
        assert(running && energized[0] && energized[1]);

        temperature[channel] = 270 * 4;  /* Old trip point now permits coasting. */
        regulate();
        assert(running && fault == NO_FAULT && !energized[channel]);
        assert(energized[1 - channel]);
        temperature[channel] = 299 * 4 + 3;
        regulate();
        assert(running && fault == NO_FAULT && !energized[channel]);

        temperature[channel] = 300 * 4;
        regulate();
        assert(!running && fault == OVERHEAT && fault_channel == channel);
        assert(!energized[0] && !energized[1]);

        fault = NO_FAULT;
        start();  /* A new start also rejects a channel at the trip point. */
        assert(!running && fault == OVERHEAT && fault_channel == channel);
        assert(!energized[0] && !energized[1]);
    }
}

static void test_send_command(const char *payload, bool bad_crc)
{
    static char line[192];
    unsigned crc = command_crc(payload);
    snprintf(line, sizeof line, "%s %u\r\n", payload, bad_crc ? crc ^ 1U : crc);
    incoming = line;
    reply_length = 0;
    for (unsigned attempts = 0; (incoming && *incoming) || reply_length; ++attempts) {
        assert(attempts < 100);
        process_serial();
    }
    incoming = NULL;
    char *separator = strrchr(captured, ' ');
    assert(separator != NULL);
    unsigned actual;
    assert(sscanf(separator + 1, "%u", &actual) == 1);
    *separator = '\0';
    assert(command_crc(captured) == actual);
}

static void test_settings_protocol(void)
{
    void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(flash != MAP_FAILED);
    memset(flash, 0xFF, 4096);
    reboot_settings();
    fault = NO_FAULT;
    lcd_ok = true;
    running = false;
    assert(command_crc("123456789") == 0x4B37);
    test_send_command("HT1 GET 7", false);
    assert(strcmp(captured, "HT1 CONFIG 7 0 10 100 0 0 10 100 0 1 0") == 0);
    const char *set = "HT1 SET 42 1 10 100 60 0 10 100 0 1 1";
    test_send_command(set, true);
    assert(strcmp(captured, "HT1 ERR 42 CRC") == 0 && current_page == -1);
    running = true;
    test_send_command(set, false);
    assert(strcmp(captured, "HT1 ERR 42 BUSY") == 0 && current_page == -1);
    stop();
    test_send_command("HT1 SET 43 1 10 100 121 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 ERR 43 RANGE") == 0 && current_page == -1);
    test_send_command("HT1 SET 43 1 10 100 99999999999999999999 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 ERR 43 RANGE") == 0 && current_page == -1);
    test_send_command(set, false);
    assert(strcmp(captured, "HT1 OK 42") == 0 && !running && data_output);
    assert(settings[0].lead_seconds == 60 && !energized[0] && !energized[1]);
    unsigned old_sequence = sequence;
    test_send_command(set, false);
    assert(sequence == old_sequence); /* Repeating identical settings does not wear flash. */
    reboot_settings();
    assert(settings[0].lead_seconds == 60 && data_output);
    test_send_command("HT1 SET 45 1 10 250 60 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 OK 45") == 0 && settings[0].degrees == 250);
    test_send_command("HT1 SET 46 1 10 251 60 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 ERR 46 RANGE") == 0 && settings[0].degrees == 250);
    test_send_command("HT1 SET 47 1 10 50 60 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 OK 47") == 0 && settings[0].degrees == 50);
    test_send_command("HT1 SET 48 1 10 49 60 0 10 100 0 1 1", false);
    assert(strcmp(captured, "HT1 ERR 48 RANGE") == 0 && settings[0].degrees == 50);
    reboot_settings();
    assert(settings[0].degrees == 50 && settings[0].lead_seconds == 60 && data_output);
    temperature[0] = 299 * 4 + 3;
    assert(temperature_fault(0) == NO_FAULT);
    temperature[0] = 300 * 4;
    assert(temperature_fault(0) == OVERHEAT);
    fail_program_after = 0;
    test_send_command("HT1 SET 44 1 10 100 50 0 10 100 0 1 1", false);
    fail_program_after = -1;
    assert(strcmp(captured, "HT1 ERR 44 FLASH") == 0 && settings[0].lead_seconds == 60);
    assert(fault == FLASH_FAULT && !running);
    assert(munmap(flash, 4096) == 0);
}

static void test_menu_and_telemetry(void)
{
    void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(flash != MAP_FAILED);
    memset(flash, 0xFF, 4096);
    reboot_settings();
    screen = HOME;
    handle_input(1, SHORT_CLICK);  /* Options. */
    assert(screen == CHANNEL && channel == 0);
    handle_input(-1, NO_CLICK);  /* Wrap backwards to Data output. */
    assert(channel == HEATER_COUNT + 1);
    draw(0);
    assert(memcmp(desired[1], ">Data output Off", 16) == 0);
    handle_input(0, SHORT_CLICK);
    handle_input(1, NO_CLICK);
    assert(screen == DATA_EDIT && draft && !data_output && current_page == -1);
    draw(0);
    assert(memcmp(desired[1], "*Data output On ", 16) == 0);
    handle_input(0, LONG_CLICK);
    assert(screen == CHANNEL && data_output && sound);
    reboot_settings();
    assert(data_output && sound);

    /* Other edits must retain Data output. */
    handle_input(-1, SHORT_CLICK);
    assert(screen == SOUND_EDIT);
    handle_input(1, LONG_CLICK);
    assert(!sound && data_output);
    channel = 0;
    option = 2;
    draft = 125;
    save_edit();
    reboot_settings();
    assert(!sound && data_output && settings[0].degrees == 125);

    settings[0] = (HeaterSettings){ 1, 0, 100, 0, DEFAULT_PWM_PERIOD_S };
    settings[1] = (HeaterSettings){ 0, 10, 100, 0, DEFAULT_PWM_PERIOD_S };
    temperature[0] = 388;
    temperature[1] = 97;
    lcd_ok = true;
    start();
    elapsed_ms = 5000;
    regulate();
    temperature[0] = 399;
    regulate();
    tx_ready = false;
    output_telemetry(10000);
    assert(messages == 0 && telemetry_header);
    tx_ready = true;
    output_telemetry(10000);
    assert(messages == 1 && !telemetry_header);
    assert(strstr(captured, "uptime_ms,run_ms,") == captured);
    assert(strstr(captured, "\r\n10000,5000,1,1,0,0,1,100,99.75,1,0,0,100,24.25,0,0\r\n"));

    temperature[0] = 400;
    regulate();
    output_telemetry(10250);
    assert(strcmp(captured, "10250,5000,1,1,0,0,1,100,100.00,0,0,0,100,24.25,0,0\r\n") == 0);
    stop();
    temperature[0] = 410;  /* Overshoot after power is removed. */
    output_telemetry(10500);
    assert(strcmp(captured, "10500,5000,0,1,0,0,1,100,102.50,0,0,0,100,24.25,0,0\r\n") == 0);

    temperature[0] = -1;
    trip(SENSOR_FAULT, 0);
    output_telemetry(10750);
    assert(strcmp(captured, "10750,5000,0,1,1,1,1,100,,0,0,0,100,24.25,0,0\r\n") == 0);
    output_telemetry(4294967546ULL);
    assert(strstr(captured, "4294967546,5000,") == captured);
    telemetry_header = true;
    elapsed_ms = UINT64_MAX;
    output_telemetry(UINT64_MAX);
    assert(strstr(captured, "\r\n18446744073709551615,18446744073709551615,") != NULL);

    fault = NO_FAULT;
    screen = CHANNEL;
    channel = HEATER_COUNT + 1;
    handle_input(0, SHORT_CLICK);
    handle_input(1, LONG_CLICK);
    assert(!data_output);
    unsigned before = messages;
    output_telemetry(11000);
    assert(messages == before);

    /* Failed persistence must not turn telemetry on. */
    handle_input(0, SHORT_CLICK);
    fail_program_after = 0;
    handle_input(1, LONG_CLICK);
    fail_program_after = -1;
    assert(!data_output && fault == FLASH_FAULT && !running);
    assert(munmap(flash, 4096) == 0);
}

static ThermalModel test_model(void)
{
    ThermalModel m = {0};
    m.enabled = 1;
    m.tag = 12345;
    const uint32_t values[] = { 402300, 379737, 1162525, 312127, 10000, 2869865,
                                 1000000, 300150, 400, 1000 };
    memcpy(m.value, values, sizeof values);
    return m;
}

static void test_model_protocol(void)
{
    void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(flash != MAP_FAILED);
    memset(flash, 0xFF, 4096);
    reboot_settings();
    fault = NO_FAULT;
    running = false;
    lcd_ok = true;
    const char *command = "HT1 MSET 80 1 1 12345 402300 379737 1162525 312127 10000 2869865 1000000 300150 400 1000 1 0 100 0 0 0 100 0 1 1";
    test_send_command("HT1 MGET 79 1", false);
    assert(strcmp(captured, "HT1 MODEL 79 1 0 0 0 0 0 0 0 0 0 0 0 0") == 0);
    test_send_command(command, true);
    assert(strcmp(captured, "HT1 ERR 80 CRC") == 0 && !models[0].enabled);
    running = true;
    test_send_command(command, false);
    assert(strcmp(captured, "HT1 ERR 80 BUSY") == 0 && !models[0].enabled);
    stop();
    test_send_command(command, false);
    assert(strcmp(captured, "HT1 OK 80") == 0 && models[0].enabled);
    assert(settings[0].enabled && settings[0].minutes == 0 && data_output);
    assert(!running && !energized[0] && !energized[1]);
    unsigned old_sequence = sequence;
    test_send_command(command, false);
    assert(sequence == old_sequence);
    reboot_settings();
    assert(models[0].enabled && models[0].value[M_DISK_CAPACITY] == 402300);
    test_send_command("HT1 MGET 81 1", false);
    assert(strcmp(captured, "HT1 MODEL 81 1 1 12345 402300 379737 1162525 312127 10000 2869865 1000000 300150 400 1000") == 0);
    settings[0].pwm_period_s = 7;
    assert(settings_save(settings, sound, data_output, models));
    reboot_settings();
    assert(settings[0].pwm_period_s == 7 && models[0].tag == 12345);
    test_send_command("HT1 GET2 83", false);
    assert(strcmp(captured, "HT1 CONFIG2 83 1 0 100 0 7 0 0 100 0 2 1 1") == 0);
    test_send_command("HT1 SET2 84 1 0 100 0 0 0 0 100 0 2 1 1", false);
    assert(strcmp(captured, "HT1 ERR 84 RANGE") == 0 && settings[0].pwm_period_s == 7);
    test_send_command("HT1 MSET2 85 1 1 12345 402300 379737 1162525 312127 10000 2869865 1000000 300150 400 1000 1 0 100 0 3 0 0 100 0 5 1 1", false);
    assert(strcmp(captured, "HT1 OK 85") == 0 && settings[0].pwm_period_s == 3);
    assert(settings[1].pwm_period_s == 5);
    test_send_command("HT1 SET 82 1 0 99 0 0 0 100 0 1 1", false);
    assert(strcmp(captured, "HT1 ERR 82 RANGE") == 0 && settings[0].degrees == 100);
    /* Both settings and model must remain committed together after a torn write. */
    ThermalModel candidate[HEATER_COUNT];
    memcpy(candidate, models, sizeof candidate);
    candidate[0].value[M_POWER] = 900000;
    HeaterSettings next_settings[HEATER_COUNT];
    memcpy(next_settings, settings, sizeof next_settings);
    next_settings[0].pwm_period_s = 6;
    fail_program_after = 20;
    assert(!settings_save(next_settings, sound, data_output, candidate));
    fail_program_after = -1;
    reboot_settings();
    assert(models[0].value[M_POWER] == 1000000 && settings[0].degrees == 100);
    assert(settings[0].pwm_period_s == 3);
    channel = 0; option = 5; screen = OPTION;
    handle_input(0, SHORT_CLICK);
    handle_input(1, LONG_CLICK);
    reboot_settings();
    assert(settings[0].pwm_period_s == 4 && settings[1].pwm_period_s == 5);
    draw(0);
    assert(strncmp(desired[1], ">PWM period 4 s", 15) == 0);
    channel = 0; option = 4; screen = OPTION;
    handle_input(0, SHORT_CLICK);
    handle_input(1, LONG_CLICK);
    assert(!models[0].enabled);
    reboot_settings();
    assert(!models[0].enabled && models[0].value[M_POWER] == 1000000);
    assert(munmap(flash, 4096) == 0);
}

static void test_model_control(void)
{
    memset(models, 0, sizeof models);
    memset(model_states, 0, sizeof model_states);
    models[0] = test_model();
    assert(model_valid(&models[0]));
    ThermalModel drying_model = models[0];
    drying_model.value[M_MIN_TARGET] = 50 * 4;
    assert(model_valid(&drying_model) && model_target_valid(&drying_model, 50));
    assert(model_target_valid(&drying_model, 80) && !model_target_valid(&drying_model, 49));
    drying_model.value[M_MIN_TARGET] = 49 * 4;
    assert(!model_valid(&drying_model));
    settings[0] = (HeaterSettings){ 1, 0, 100, 0, DEFAULT_PWM_PERIOD_S };
    settings[1].enabled = 0;
    temperature[0] = 80 * 4;
    expired[0] = false;
    fault = NO_FAULT;
    start();
    regulate();
    assert(!energized[0]); /* Never energize on an uninitialized model. */
    model_states[0].reliable = true;
    model_states[0].heater = 100;
    model_states[0].disk = model_states[0].feedback_disk = 80;
    model_states[0].sampled_ms = 1000;
    model_states[0].peak_quarters = 110 * 4;
    regulate();
    assert(!energized[0]); /* Full model turns off early even with Lead=0. */
    model_states[0].peak_quarters = 97 * 4;
    model_states[0].sampled_ms += 250;
    regulate();
    assert(energized[0]);
    temperature[0] = 300 * 4;
    regulate();
    assert(!running && fault == OVERHEAT && !energized[0] && !energized[1]);
    ModelState state = {0};
    for (unsigned i = 0; i < 128; ++i) model_update(&state, &models[0], 100*4, 0, i*250, false, true);
    assert(state.reliable);
    model_update(&state, &models[0], 70*4, 0, 32000, false, true);
    assert(!state.reliable);
    for (unsigned i = 129; i < 135; ++i) model_update(&state, &models[0], 100*4, 0, i*250, false, true);
    assert(state.reliable);
    memset(models, 0, sizeof models);
    fault = NO_FAULT;
}

static double plant_power = 1000, plant_loss_scale = 1;

static void plant_slope(double h, double d, bool on, double *dh, double *dd)
{
    /* Independent continuous heat balance; not the predictor's implicit solver. */
    const double kelvin = d + 273.15, room = 300.15;
    double radiation = 2.869865e-9 * (kelvin*kelvin*kelvin*kelvin - room*room*room*room);
    double transfer = 1.162525 * (h-d);
    *dh = ((on ? plant_power : 0) - transfer - .312127*(h-27)) / 379.737;
    *dd = (transfer - plant_loss_scale * (.01*(d-27) + radiation)) / 402.3;
}

static void test_model_power_packets(void)
{
    const unsigned periods[] = {1, 2, 5, 10};
    for (unsigned period_index = 0; period_index < sizeof periods / sizeof periods[0]; ++period_index) {
    unsigned period = periods[period_index];
    ThermalModel m = test_model();
    Physics p = physics(&m);
    ModelState s = {0};
    model_control_reset(&s);
    s.reliable = true;
    s.disk = s.feedback_disk = 100;
    s.heater = 100 + disk_loss(&p, 100) / p.g;
    s.peak_quarters = 400;
    unsigned pulses = 0;
    const unsigned count = 8000;
    for (unsigned i = 0; i < count; ++i) {
        s.sampled_ms = 0xFFFF0000U + i * POWER_PACKET_MS;
        bool on = model_power_output(&s, &m, 100, period);
        pulses += on;
        unsigned slot = s.pwm_slot;
        float integral = s.integral_rate;
        for (unsigned loop = 0; loop < 10; ++loop) {
            assert(model_power_output(&s, &m, 100, period) == on);
            assert(s.pwm_slot == slot && s.integral_rate == integral);
        }
    }
    float expected = requested_power(&p, &s, 100, tuning_values(NULL)) / p.p;
    assert(absolute(pulses / (float)count - expected) < .001f);
    assert(s.power_permille > 0 && s.power_permille < 200);
    s.reliable = false;
    assert(!model_power_output(&s, &m, 100, period) && !s.power_permille);
    assert(s.integral_rate == 0 && s.pwm_remainder == 0);
    }
}

static void test_model_closed_loop(void)
{
    for (unsigned scenario = 0; scenario < 8; ++scenario) {
        unsigned warm = scenario % 2;
        unsigned target = scenario % 4 < 2 ? 100 : 250;
        const unsigned periods[] = {1, 2, 5, 10};
        unsigned period = periods[scenario % 4];
        bool noisy = scenario >= 4;
        plant_power = noisy ? 1100 : 1000;
        plant_loss_scale = noisy ? 1.2 : 1;
        uint32_t noise_state = 12345;
        memset(models, 0, sizeof models);
        memset(model_states, 0, sizeof model_states);
        models[0] = test_model();
        settings[0] = (HeaterSettings){ 1, 0, target, 0, period };
        settings[1].enabled = 0;
        expired[0] = false;
        fault = NO_FAULT;
        double h = warm ? (target == 100 ? 180 : 400) : 27;
        double d = warm ? (target == 100 ? 70 : 200) : 27;
        double maximum = d, last_min = 1000, last_max = -1000;
        unsigned late_on_run = 0, late_off_run = 0, max_on_run = 0, max_off_run = 0;
        unsigned switches = 0;
        temperature[0] = (int)(d*4 + .5);
        start();
        bool previous_output = false;
        for (unsigned sample = 0; sample < 12000; ++sample) {
            noise_state = noise_state * 1664525U + 1013904223U;
            double noise = noisy ? ((int)((noise_state >> 16) % 7) - 3) * .25 : 0;
            temperature[0] = (int)((d+noise)*4 + .5);
            model_update(&model_states[0], &models[0], temperature[0], 0,
                         sample*250, energized[0], true);
            regulate();
            assert(running && fault == NO_FAULT);
            if (energized[0] != previous_output) ++switches;
            previous_output = energized[0];
            for (unsigned step = 0; step < 10; ++step) {
                const double dt = .025;
                double h1,d1,h2,d2,h3,d3,h4,d4;
                plant_slope(h,d,energized[0],&h1,&d1);
                plant_slope(h+h1*dt/2,d+d1*dt/2,energized[0],&h2,&d2);
                plant_slope(h+h2*dt/2,d+d2*dt/2,energized[0],&h3,&d3);
                plant_slope(h+h3*dt,d+d3*dt,energized[0],&h4,&d4);
                h += dt*(h1+2*h2+2*h3+h4)/6;
                d += dt*(d1+2*d2+2*d3+d4)/6;
            }
            if (d > maximum) maximum = d;
            if (sample >= 10000) {
                if (d < last_min) last_min = d;
                if (d > last_max) last_max = d;
                late_on_run = energized[0] ? late_on_run + 1 : 0;
                late_off_run = energized[0] ? 0 : late_off_run + 1;
                if (late_on_run > max_on_run) max_on_run = late_on_run;
                if (late_off_run > max_off_run) max_off_run = late_off_run;
            }
        }
        printf("Model PWM (%s, %u C, %u s%s): max=%.2f C, late=%.2f..%.2f C, longest late on/off=%.2f/%.2f s\n",
               warm ? "warm" : "cold", target, period, noisy ? ", noise + power/loss mismatch" : "",
               maximum, last_min, last_max, max_on_run*.25, max_off_run*.25);
        fflush(stdout);
        assert(maximum < target + (noisy ? 5 : 3) && last_min > target - 2
               && last_max < target + 2 && last_max - last_min < 2 && switches >= 100);
        assert(max_on_run <= period * 4 && max_off_run <= (noisy ? 120U : 80U));
        stop();
    }
    memset(models, 0, sizeof models);
    plant_power = 1000;
    plant_loss_scale = 1;
}

static void seed_program(ProgramBank *b, unsigned slot, const char *name, unsigned steps)
{
    HeatingProgram p = {.channel=1, .pwm_period_s=2, .step_count=steps};
    snprintf(p.name, sizeof p.name, "%s", name);
    memcpy(p.tuning.value, tuning_values(NULL), sizeof p.tuning.value);
    assert(program_allocate(b, slot, &p));
    for (unsigned j=0; j<steps; ++j)
        b->steps[b->items[slot].first_step+j] = (ProgramStep){80, 1, 100, 0, 20, TRIP_C};
}
static void test_programs(void)
{
    memset(&program_bank, 0, sizeof program_bank);
    program_bank.count=4;
    seed_program(&program_bank, 0, "Long", 76);
    seed_program(&program_bank, 1, "Two", 1);
    seed_program(&program_bank, 2, "Three", 1);
    seed_program(&program_bank, 3, "Four", 1);
    assert(programs_valid(&program_bank) && configuration_size(&program_bank)==1024);
    program_bank.used_steps++; assert(!programs_valid(&program_bank)); program_bank.used_steps--;
    memset(&program_bank, 0, sizeof program_bank); program_bank.count=24;
    for (unsigned i=0; i<24; ++i) {
        char name[13]; snprintf(name, sizeof name, "P%u", i);
        seed_program(&program_bank, i, name, 1);
    }
    assert(programs_valid(&program_bank) && configuration_size(&program_bank)==994);
    memset(&program_bank, 0, sizeof program_bank); program_bank.count=1;
    seed_program(&program_bank, 0, "Sequence", 6);
    program_bank.selected=1; models[0]=test_model(); models[0].value[M_MIN_TARGET]=200;
    lcd_ok=true; fault=NO_FAULT; temperature[0]=320; test_clock_ms=1000;
    program_bank.steps[0].ramp_cutoff_delta_c=40;
    program_bank.steps[0].approach_power_pct=10;
    program_bank.steps[1].ramp_cutoff_delta_c=20;
    program_bank.steps[1].approach_power_pct=30;
    start(); assert(running && program_stage==0);
    model_states[0]=(ModelState){.reliable=true,.last_raw=50,.disk=50,.feedback_disk=50,
        .heater=50,.peak_quarters=200,.sampled_ms=1000};
    temperature[0]=200; regulate();
    assert(model_states[0].approaching && model_states[0].power_permille<=100);
    program_stage=1; model_control_reset(&model_states[0]); model_states[0].sampled_ms+=250;
    regulate();
    assert(!model_states[0].approaching && model_states[0].power_permille == 1000 && energized[0]);
    program_stage=0; temperature[0]=320;
    program_bank.steps[0].trip_c=90;
    temperature[0]=359; assert(temperature_fault(0)==NO_FAULT);
    temperature[0]=360; assert(temperature_fault(0)==OVERHEAT);
    temperature[0]=320;

    for (unsigned i=0; i<6; ++i) {
        program_previous_band=true; program_hold_ms=60000;
        program_tick(test_clock_ms += 250);
        assert(program_stage == (i<5 ? i+1 : 5));
    }
    assert(!running && completed);
    memset(&program_bank, 0, sizeof program_bank);
}

static void test_temperature_tuning(void)
{
    ThermalModel m = test_model();
    m.value[M_MIN_TARGET] = 200;
    program_bank = (ProgramBank){0};
    program_bank.count = program_bank.selected = 1;
    seed_program(&program_bank, 0, "Sold_180", 1);
    program_bank.steps[0] = (ProgramStep){180, 0, 100, 10, 30, 200};
    models[0] = m;
    fault = NO_FAULT;
    temperature[0] = 40 * 4;
    test_clock_ms = 1000;
    start();
    assert(running);
    regulate();
    assert(energized[0] && model_states[0].power_permille == 1000);
    temperature[0] = 170 * 4 - 1;
    test_clock_ms += 1250;
    regulate();
    assert(energized[0]);
    temperature[0] = 170 * 4;
    uint32_t cutoff_ms = test_clock_ms;
    unsigned on_ms = 0;
    for (unsigned tick = 0; tick < 10000; ++tick) {
        test_clock_ms = cutoff_ms + tick;
        /* A model reset cannot affect PWM timing, even with a stale forecast. */
        if (tick % 250 == 0) model_control_reset(&model_states[0]);
        model_states[0].peak_quarters = TRIP_C * 4;
        regulate();
        assert(running && model_states[0].power_permille == 300);
        on_ms += energized[0];
    }
    assert(on_ms == 3000);
    temperature[0] = 180 * 4;
    regulate();
    assert(running && !energized[0] && model_states[0].power_permille == 0);
    temperature[0] = 179 * 4;
    regulate();
    assert(!energized[0]);
    temperature[0] = 178 * 4;
    regulate();
    assert(model_states[0].power_permille == 300);
    temperature[0] = 167 * 4;
    regulate();
    assert(energized[0] && model_states[0].power_permille == 1000);
    temperature[0] = 200 * 4;
    regulate();
    assert(!running && fault == OVERHEAT && !energized[0]);
    fault = NO_FAULT;
    memset(&program_bank, 0, sizeof program_bank);
    memset(models, 0, sizeof models);

    HeaterSettings h[2]={{0,0,80,0,2},{0,0,100,0,2}};
    ThermalModel models[2]={m,{0}};
    ProgramBank b={0}, decoded;
    b.count=1; seed_program(&b,0,"Photo80",1);
    uint32_t initial=settings_fingerprint(h,true,true,models,&b);
    b.steps[0].ramp_cutoff_delta_c=30; b.steps[0].approach_power_pct=12;
    uint32_t tuned=settings_fingerprint(h,true,true,models,&b);
    assert(initial!=tuned);
    uint16_t record[WORDS]; bool sound,data;
    assert(encode_record(record,h,true,true,models,&b) && record[0]==11);
    assert(decode(record,h,&sound,&data,models,&decoded));
    assert(decoded.steps[0].ramp_cutoff_delta_c==30 && decoded.steps[0].approach_power_pct==12);
    assert(settings_fingerprint(h,sound,data,models,&decoded)==tuned);
    record[0]=9; record[record[2]-2]=checksum(record,record[2]-2);
    assert(decode(record,h,&sound,&data,models,&decoded) && decoded.steps[0].trip_c==TRIP_C);
    record[0]=10; record[RECORD_PREFIX+6] |= (TRIP_C-90)<<8;
    record[record[2]-2]=checksum(record,record[2]-2);
    assert(decode(record,h,&sound,&data,models,&decoded) && decoded.steps[0].trip_c==90);
    b.steps[0].trip_c=90;
    assert(settings_fingerprint(h,true,true,models,&b)!=tuned);
    assert(encode_record(record,h,true,true,models,&b));
    assert(decode(record,h,&sound,&data,models,&decoded) && decoded.steps[0].trip_c==90);
    b.steps[0].trip_c=80; assert(!programs_valid(&b));
    record[2]=WORDS+1; assert(!decode(record,h,&sound,&data,models,&decoded));
}

static void integral_test_start(unsigned approach, unsigned maximum, unsigned seconds)
{
    program_bank = (ProgramBank){0};
    program_bank.count = program_bank.selected = 1;
    seed_program(&program_bank, 0, "Integral80", 1);
    program_bank.steps[0] = (ProgramStep){80, 0, maximum, 40, approach, 100};
    HeatingProgram *p = &program_bank.items[0];
    memcpy(p->tuning.value, tuning_values(NULL), sizeof p->tuning.value);
    p->tuning.value[T_INTEGRAL_TIME] = seconds;
    models[0] = test_model();
    models[0].value[M_MIN_TARGET] = MIN_TARGET * 4;
    model_states[0] = (ModelState){0};
    fault = NO_FAULT; lcd_ok = true; test_clock_ms = 1000;
    temperature[0] = 78 * 4; trend_sample_ms[0] = test_clock_ms;
    start(); regulate();
    assert(running && program_pwm.integral_pp == 0);
}

static void integral_test_sample(int quarters, uint32_t dt)
{
    test_clock_ms += dt;
    temperature[0] = quarters;
    update_trend(0, test_clock_ms);
    regulate();
}

static void test_program_integral(void)
{
    /* A two-degree underheat for 150 s at Ti=300 adds one percentage point. */
    integral_test_start(30, 100, 300);
    for (unsigned n = 0; n < 150; ++n) integral_test_sample(78 * 4, 1000);
    assert(program_pwm.integral_pp > .99f && program_pwm.integral_pp < 1.01f);
    assert(model_states[0].power_permille == 310);
    float correction = program_pwm.integral_pp;
    /* Foreground calls, stale measurements, and observer resets add no integral. */
    for (unsigned n = 0; n < 1000; ++n) {
        ++test_clock_ms;
        if (n % 10 == 0) model_control_reset(&model_states[0]);
        regulate();
    }
    assert(program_pwm.integral_pp == correction);
    integral_test_sample(78 * 4, 2000); /* Gap > 1 s is not integrated. */
    assert(program_pwm.integral_pp == correction);
    integral_test_sample(70 * 4, 250); /* Outside the five-degree band. */
    assert(program_pwm.integral_pp == correction);
    integral_test_sample(81 * 4, 1000); /* Overheat unwinds even with output off. */
    assert(program_pwm.integral_pp < correction && !energized[0]);

    /* Integrator saturates at +10 points, then immediately responds to reversal. */
    integral_test_start(30, 100, 1);
    for (unsigned n = 0; n < 50; ++n) integral_test_sample(78 * 4, 1000);
    assert(program_pwm.integral_pp == 10 && model_states[0].power_permille == 400);
    integral_test_sample(81 * 4, 1000);
    assert(program_pwm.integral_pp == 9);
    for (unsigned n = 0; n < 50; ++n) integral_test_sample(81 * 4, 1000);
    assert(program_pwm.integral_pp == -10 && !energized[0]);
    integral_test_sample(78 * 4, 1000);
    assert(program_pwm.integral_pp == -8 && model_states[0].power_permille == 220);

    /* Both physical power bounds constrain the stored integral, without windup. */
    integral_test_start(28, 30, 1);
    for (unsigned n = 0; n < 20; ++n) integral_test_sample(78 * 4, 1000);
    assert(program_pwm.integral_pp == 2 && model_states[0].power_permille == 300);
    integral_test_sample(81 * 4, 1000); assert(program_pwm.integral_pp == 1);
    integral_test_start(3, 100, 1);
    for (unsigned n = 0; n < 20; ++n) integral_test_sample(81 * 4, 1000);
    assert(program_pwm.integral_pp == -3);
    integral_test_sample(78 * 4, 1000);
    assert(program_pwm.integral_pp == -1 && model_states[0].power_permille == 20);

    /* Explicit zero approach remains off; Ti=0 reproduces fixed duty exactly. */
    integral_test_start(0, 100, 1);
    for (unsigned n = 0; n < 20; ++n) integral_test_sample(78 * 4, 1000);
    assert(!program_pwm.integral_pp && !energized[0]);
    integral_test_start(30, 100, 0);
    unsigned on_ms = 0;
    for (unsigned n = 0; n < 10000; ++n) {
        if (n % 250 == 0) integral_test_sample(78 * 4, 1);
        else { ++test_clock_ms; regulate(); }
        on_ms += energized[0];
    }
    assert(on_ms == 3000 && !program_pwm.integral_pp);

    /* Changing the duty every sample must never restart the PWM off interval. */
    integral_test_start(30, 100, 1);
    on_ms = 0;
    for (unsigned n = 0; n < 4000; ++n) {
        ++test_clock_ms;
        if (n % 250 == 0) update_trend(0, test_clock_ms);
        regulate();
        assert((program_pwm.window_started - 1000) % 2000 == 0);
        on_ms += energized[0];
    }
    assert(on_ms > 1200 && on_ms < 1600);

    /* Ramp power is untouched by a learned approach correction. */
    integral_test_sample(30 * 4, 250);
    assert(model_states[0].power_permille == 1000 && energized[0]);
    assert(program_pwm.integral_pp > 0);
    /* A stage transition, a fault and a new start each discard learned power. */
    program_bank.items[0].step_count = 2;
    program_bank.used_steps = 2;
    program_bank.steps[1] = program_bank.steps[0];
    program_bank.steps[0].minutes = 1;
    program_hold_ms = 60000;
    program_tick(test_clock_ms);
    assert(program_stage == 1 && !program_pwm.integral_pp && !program_pwm.integral_seen);
    integral_test_sample(78 * 4, 250);
    integral_test_sample(78 * 4, 250);
    assert(program_pwm.integral_pp > 0);
    integral_test_sample(100 * 4, 250);
    assert(fault == OVERHEAT && !running && !energized[0] && !energized[1]
           && !program_pwm.integral_pp);
    fault = NO_FAULT; temperature[0] = 78 * 4;
    start(); assert(running && !program_pwm.integral_pp);
    stop(); assert(!program_pwm.integral_pp);
    memset(&program_bank, 0, sizeof program_bank);
    memset(models, 0, sizeof models);
}

static float integral_closed_loop(unsigned seconds, float *peak)
{
    /* A first-order plate requiring 60% at 80 C; the saved approach is 58%.
     * Exercise real output pulses and sampled readings, not an averaged duty. */
    integral_test_start(58, 100, seconds);
    float disk = 20, sum = 0;
    *peak = disk;
    for (unsigned tick = 0; tick < 400000; ++tick) {
        test_clock_ms += 10;
        if (tick % 25 == 0) {
            temperature[0] = (int)(disk * 4 + .5f);
            update_trend(0, test_clock_ms);
        }
        regulate();
        assert(running && fault == NO_FAULT);
        disk += (100 * energized[0] - (disk - 20)) * .01f / 200;
        if (disk > *peak) *peak = disk;
        if (tick >= 340000) sum += disk;
    }
    stop();
    memset(&program_bank, 0, sizeof program_bank);
    memset(models, 0, sizeof models);
    return sum / 60000;
}

static void test_program_integral_closed_loop(void)
{
    float peak_off, peak_on;
    float fixed = integral_closed_loop(0, &peak_off);
    float corrected = integral_closed_loop(300, &peak_on);
    printf("Stage PWM integral: fixed=%.2f C, Ti=300=%.2f C, peaks=%.2f/%.2f C\n",
           fixed, corrected, peak_off, peak_on);
    assert(corrected > fixed + .5f && corrected < 80.1f && peak_on < 81);
}

static void encoder_cycle(int direction)
{
    static const unsigned forward[] = {2, 0, 1, 3};
    static const unsigned reverse[] = {1, 0, 2, 3};
    const unsigned *phases = direction > 0 ? forward : reverse;
    for (unsigned phase = 0; phase < 4; ++phase) {
        /* A phase lasts three 1 ms interrupt samples. No foreground polling. */
        for (unsigned tick = 0; tick < 3; ++tick) encoder_sample(phases[phase]);
    }
}

static void test_encoder(void)
{
    encoder_init(3);
    for (unsigned i = 0; i < 100; ++i) encoder_sample(3);
    assert(encoder_read() == 0);
    /* Foreground blocked for 480 ms, e.g. by model/LCD work. Preserve detents
     * and their direction, rather than collapsing turns into a signed sum. */
    for (unsigned i = 0; i < 40; ++i) encoder_cycle(i < 25 ? 1 : -1);
    for (unsigned i = 0; i < 40; ++i) assert(encoder_read() == (i < 25 ? 1 : -1));
    assert(encoder_read() == 0);

    /* Contact bounce and a cancelled partial turn produce no extra step. */
    const unsigned bounce[] = {1, 3, 1, 0, 1, 0, 2, 0, 2, 3, 2, 3};
    for (unsigned i = 0; i < sizeof bounce / sizeof *bounce; ++i) encoder_sample(bounce[i]);
    assert(encoder_read() == -1 && encoder_read() == 0);
    encoder_sample(1); encoder_sample(0); encoder_sample(1); encoder_sample(3);
    assert(encoder_read() == 0);

    /* A missed/invalid two-bit transition must never invent a detent. */
    encoder_sample(0); encoder_sample(2); encoder_sample(3);
    assert(encoder_read() == 0);
    encoder_cycle(-1);
    assert(encoder_read() == -1 && encoder_read() == 0);
    encoder_init(0); /* Power-on between detents. */
    encoder_sample(2); encoder_sample(3);
    assert(encoder_read() == 0);

    /* Bounded queue: retain existing events and recover after overflow/wrap. */
    encoder_init(3);
    for (unsigned i = 0; i < 100; ++i) encoder_cycle(1);
    unsigned count = 0;
    while (encoder_read()) ++count;
    assert(count == 63);
    for (unsigned i = 0; i < 300; ++i) {
        encoder_cycle(-1);
        assert(encoder_read() == -1 && encoder_read() == 0);
    }

    /* Apply delayed events through the real menu: boolean settings must see
     * every detent too, even when several turns occurred during one calculation. */
    running = false; fault = NO_FAULT; screen = EDIT; channel = option = 0; draft = 0;
    encoder_cycle(1); encoder_cycle(1); encoder_cycle(-1);
    for (unsigned i = 0; i < 3; ++i) {
        int step = encoder_read();
        assert(step != 0);
        handle_input(step, NO_CLICK);
        assert(draft == (int)((i + 1) % 2));
    }
    assert(encoder_read() == 0);
    screen = HOME;
}

#include "test_control_protocol.inc"

static void test_home_temperature(void)
{
    memset(&program_bank, 0, sizeof program_bank);
    memset(models, 0, sizeof models);
    memset(energized, 0, sizeof energized);
    memset(expired, 0, sizeof expired);
    running = completed = false;
    fault = NO_FAULT;
    control.stop_reason = STOP_NONE;
    screen = HOME;
    temperature[0] = 400;
    temperature[1] = 480;

    settings[0].enabled = settings[1].enabled = 1;
    selection = 0;
    draw(0);
    assert(!strncmp(desired[1], "H1 100.00C", 10));
    draw(10000);
    assert(!strncmp(desired[1], "H2 120.00C", 10));

    settings[1].enabled = 0;
    temperature[1] = TEMP_BAD_FRAME;
    for (selection = 0; selection < 3; ++selection) {
        draw(10000);
        assert(!strncmp(desired[1], "H1 100.00C", 10));
    }
    selection = 2;
    handle_input(0, SHORT_CLICK);
    assert(screen == PROGRAM_SELECT);
    draw(0);
    assert(!strncmp(desired[0], "Programs", 8));

    screen = HOME;
    selection = 0;
    settings[0].enabled = 0;
    draw(10000);
    assert(!strncmp(desired[1], "Heaters Off", 11));

    program_bank.count = 1;
    seed_program(&program_bank, 0, "H2Test", 1);
    program_bank.selected = 1;
    program_bank.items[0].channel = 2;
    temperature[1] = 480;
    draw(0);
    assert(!strncmp(desired[1], "H2 120.00C", 10));
    assert(desired[0][LCD_COLUMNS - 1] == ' ');
    running = true;
    elapsed_ms = 0;
    draw(0);
    assert(desired[0][LCD_COLUMNS - 1] == LCD_RUN_ICON);
    stop();
    draw(0);
    assert(desired[0][LCD_COLUMNS - 1] == ' ');

    temperature[1] = TEMP_BAD_FRAME;
    raw_frame[1] = 0xFFFF;
    trip(SENSOR_FAULT, 1);
    temperature[1] = 480;
    draw(0);
    assert(!strncmp(desired[0], "H2 Bad frame", 12));
    assert(!strncmp(desired[1], "0xFFFF Click ack", 16));
}

static void test_start_beeps(void)
{
    sound = true;
    cancel_beep();
    test_clock_ms = 1000;
    beep_start();
    assert(test_buzzer_on && start_beeps_left == 3);
    for (unsigned i = 0; i < 3; ++i) {
        update_buzzer(test_clock_ms += START_BEEP_MS);
        assert(!test_buzzer_on && start_beeps_left == 2 - i);
        if (i < 2) {
            beep(MENU_BEEP_MS);
            assert(!test_buzzer_on);
            update_buzzer(test_clock_ms += START_BEEP_GAP_MS);
            assert(test_buzzer_on);
        }
    }
    assert(!beep_duration);

    beep_start();
    update_buzzer(test_clock_ms += START_BEEP_MS);
    beep(STOP_BEEP_MS);
    assert(test_buzzer_on && !start_beeps_left && beep_duration == STOP_BEEP_MS);
    update_buzzer(test_clock_ms += STOP_BEEP_MS);
    assert(!test_buzzer_on && !beep_duration);

    beep_start();
    stop();
    assert(!test_buzzer_on && !start_beeps_left);
    sound = false;
    beep_start();
    assert(!test_buzzer_on && !start_beeps_left);
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--uart") == 0) {
        void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
        assert(flash != MAP_FAILED);
        memset(flash, 0xFF, 4096);
        reboot_settings();
        lcd_ok = true;
        temperature[0] = temperature[1] = 80 * 4;
        char line[192];
        while (fgets(line, sizeof line, stdin)) {
            incoming = line;
            for (unsigned attempt = 0; *incoming || reply_length; ++attempt) {
                assert(attempt < 100);
                process_serial();
            }
            fputs(captured, stdout);
            fflush(stdout);
        }
        assert(munmap(flash, 4096) == 0);
        return 0;
    }
    test_settings();
    test_menu_and_telemetry();
    test_prediction();
    test_overtemperature();
    test_settings_protocol();
    test_model_protocol();
    test_model_control();
    test_model_power_packets();
    test_temperature_tuning();
    test_model_closed_loop();
    test_programs();
    test_control_protocol();
    test_encoder();
    test_home_temperature();
    test_start_beeps();
    test_program_integral();
    test_program_integral_closed_loop();
    puts("PASS: packed settings v11, temperature ramp/approach/reheat, programs/stage timing, full bundles/RAM/replay/lease/diagnostics, PWM periods, torn writes, model protocol/control, menu, CSV, 300 C trip, CRC, upload, busy, flash failure, queued encoder/bounce/foreground stalls");
}
