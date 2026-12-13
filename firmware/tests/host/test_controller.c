#define _GNU_SOURCE
#include <assert.h>
#include <limits.h>
#include <sys/mman.h>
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

uint32_t HAL_GetTick(void) { return 1000; }
void board_init(void) {}
void watchdog_start(void) {}
void watchdog_feed(void) {}
int serial_read(void) { return incoming && *incoming ? (uint8_t)*incoming++ : -1; }
void heater_write(unsigned i, bool on) { (void)i; (void)on; }
void buzzer_write(bool on) { (void)on; }
int temperature_read(unsigned i) { (void)i; return 400; }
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
}

static void test_settings(void)
{
    void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(flash != MAP_FAILED);
    memset(flash, 0xFF, 4096);
    reboot_settings();
    assert(sound && !data_output && !settings[0].enabled);
    assert(settings[0].degrees == 100 && settings[0].minutes == 10);

    /* Fixtures written by the two previous firmware formats. */
    const uint16_t v1[] = { 1, 17, 1, 0, 120, 0, 45, 150, 0xFCF3, 0x4854 };
    const uint16_t v2[] = { 2, 18, 1, 0, 120, 0, 45, 150, 0, 0x04F4, 0x4854 };
    memcpy((void *)(uintptr_t)pages[0], v1, sizeof v1);
    reboot_settings();
    assert(sound && !data_output && settings[0].degrees == 120);
    memcpy((void *)(uintptr_t)pages[1], v2, sizeof v2);
    reboot_settings();
    assert(!sound && !data_output && settings[1].minutes == 45);
    const uint16_t v3[] = { 3, 19, 1, 0, 120, 0, 45, 150, 0, 1, 0xBE2A, 0x4854 };
    memcpy((void *)(uintptr_t)pages[0], v3, sizeof v3);
    reboot_settings();
    assert(!sound && data_output && settings[0].lead_seconds == 0);
    uint16_t v4[] = { 4, 20, 1, 0, 120, 0, 45, 150, 0, 1, 70, 0, 0, 0x4854 };
    v4[12] = checksum(v4, 12);
    memcpy((void *)(uintptr_t)pages[1], v4, sizeof v4);
    reboot_settings();
    assert(settings[0].lead_seconds == 70 && !models[0].enabled);
    settings[0].lead_seconds = 70;
    assert(settings_save(settings, sound, true, models));
    reboot_settings();
    assert(!sound && data_output && settings[0].enabled);
    assert(settings[0].minutes == 0 && settings[1].degrees == 150);
    assert(settings[0].lead_seconds == 70 && settings[1].lead_seconds == 0);

    /* A torn write must preserve the previous committed settings. */
    fail_program_after = 4;
    assert(!settings_save(settings, true, false, models));
    fail_program_after = -1;
    reboot_settings();
    assert(!sound && data_output);

    uint16_t *words = (uint16_t *)(uintptr_t)pages[current_page];
    bool candidate_sound, candidate_data;
    HeaterSettings candidate[HEATER_COUNT];
    ThermalModel candidate_models[HEATER_COUNT];
    words[9] = 2;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    assert(!decode(words, candidate, &candidate_sound, &candidate_data, candidate_models));
    words[4] ^= 1;
    words[10] = MAX_LEAD_SECONDS + 1;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    assert(!decode(words, candidate, &candidate_sound, &candidate_data, candidate_models));
    words[9] = 1;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    words[4] ^= 1;  /* Corrupt the payload without updating its checksum. */
    assert(!decode(words, candidate, &candidate_sound, &candidate_data, candidate_models));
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
    /* A real v5 record has no PWM fields: retain its complete model on migration. */
    uint16_t v5[V5_WORDS];
    memcpy(v5, (const void *)(uintptr_t)pages[current_page], sizeof v5);
    v5[0] = 5;
    v5[1] = sequence + 1;
    v5[V5_WORDS - 2] = checksum(v5, V5_WORDS - 2);
    v5[V5_WORDS - 1] = COMMIT;
    memcpy((void *)(uintptr_t)pages[current_page == 0 ? 1 : 0], v5, sizeof v5);
    reboot_settings();
    assert(models[0].enabled && models[0].tag == 12345 && settings[0].pwm_period_s == 2);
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
    for (unsigned i = 0; i < 128; ++i) model_update(&state, &models[0], 100*4, 0, i*250, false);
    assert(state.reliable);
    model_update(&state, &models[0], 70*4, 0, 32000, false);
    assert(!state.reliable);
    for (unsigned i = 129; i < 135; ++i) model_update(&state, &models[0], 100*4, 0, i*250, false);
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
    float expected = requested_power(&p, &s, 100) / p.p;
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
                         sample*250, energized[0]);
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

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--uart") == 0) {
        void *flash = mmap((void *)0x0800F000, 4096, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
        assert(flash != MAP_FAILED);
        memset(flash, 0xFF, 4096);
        reboot_settings();
        lcd_ok = true;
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
    test_model_closed_loop();
    puts("PASS: settings v1-v6, model migration, PWM periods, torn writes, model protocol/control, menu, CSV, 300 C trip, CRC, upload, busy, flash failure");
}
