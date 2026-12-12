#define _GNU_SOURCE
#include <assert.h>
#include <limits.h>
#include <sys/mman.h>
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
    settings_load(settings, &sound, &data_output);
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
    settings[0].lead_seconds = 70;
    assert(settings_save(settings, sound, true));
    reboot_settings();
    assert(!sound && data_output && settings[0].enabled);
    assert(settings[0].minutes == 0 && settings[1].degrees == 150);
    assert(settings[0].lead_seconds == 70 && settings[1].lead_seconds == 0);

    /* A torn write must preserve the previous committed settings. */
    fail_program_after = 4;
    assert(!settings_save(settings, true, false));
    fail_program_after = -1;
    reboot_settings();
    assert(!sound && data_output);

    uint16_t *words = (uint16_t *)(uintptr_t)pages[current_page];
    bool candidate_sound, candidate_data;
    HeaterSettings candidate[HEATER_COUNT];
    words[9] = 2;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    assert(!decode(words, candidate, &candidate_sound, &candidate_data));
    words[4] ^= 1;
    words[10] = MAX_LEAD_SECONDS + 1;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    assert(!decode(words, candidate, &candidate_sound, &candidate_data));
    words[9] = 1;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    words[4] ^= 1;  /* Corrupt the payload without updating its checksum. */
    assert(!decode(words, candidate, &candidate_sound, &candidate_data));
    assert(munmap(flash, 4096) == 0);
}

static void test_prediction(void)
{
    fault = NO_FAULT;
    settings[0] = (HeaterSettings){ 1, 0, 100, 60 };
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
    temperature[0] = 269 * 4 + 3;
    assert(temperature_fault(0) == NO_FAULT);
    temperature[0] = 270 * 4;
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

    settings[0] = (HeaterSettings){ 1, 0, 100, 0 };
    settings[1] = (HeaterSettings){ 0, 10, 100, 0 };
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
    test_settings_protocol();
    puts("PASS: settings v1-v4, torn writes, menu, CSV, prediction, CRC, upload, busy, flash failure");
}
