#include "controller.h"
#include "stm32f1xx_hal.h"
#include <string.h>

enum { LEGACY_WORDS = 10, WORDS = 11, COMMIT = 0x4854 };
static const uint32_t pages[] = { 0x0800F800U, 0x0800FC00U };
static int current_page = -1;
static uint16_t sequence;

static uint16_t checksum(const uint16_t *words, unsigned count)
{
    uint16_t crc = 0xFFFF;
    for (unsigned i = 0; i < count; ++i) {
        crc ^= words[i];
        for (unsigned bit = 0; bit < 16; ++bit) {
            crc = (crc >> 1) ^ ((crc & 1) ? 0xA001 : 0);
        }
    }
    return crc;
}

static bool decode(const uint16_t *words, HeaterSettings *settings, bool *sound)
{
    unsigned count;
    switch (words[0]) {
    case 1: count = LEGACY_WORDS; break;
    case 2: count = WORDS; break;
    default: return false;
    }
    if (words[count - 1] != COMMIT || words[count - 2] != checksum(words, count - 2)
        || (count == WORDS && words[8] > 1)) {
        return false;
    }

    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        const uint16_t *fields = &words[2 + 3 * i];
        if (fields[0] > 1 || fields[1] > MAX_MINUTES
            || fields[2] < MIN_TARGET || fields[2] > MAX_TARGET) {
            return false;
        }
        settings[i] = (HeaterSettings){ fields[0], fields[1], fields[2] };
    }
    *sound = count == LEGACY_WORDS || words[8] != 0;
    return true;
}

void settings_load(HeaterSettings *settings, bool *sound)
{
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        settings[i] = (HeaterSettings){ 0, 10, 100 };
    }

    *sound = true;
    for (unsigned page = 0; page < sizeof pages / sizeof pages[0]; ++page) {
        const uint16_t *words = (const uint16_t *)pages[page];
        HeaterSettings candidate[HEATER_COUNT];
        bool candidate_sound;
        if (decode(words, candidate, &candidate_sound)
            && (current_page < 0 || (uint16_t)(words[1] - sequence) == 1)) {
            memcpy(settings, candidate, sizeof candidate);
            *sound = candidate_sound;
            current_page = (int)page;
            sequence = words[1];
        }
    }
}

bool settings_save(const HeaterSettings *settings, bool sound)
{
    uint16_t words[WORDS] = { 2, sequence + 1 };
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        words[2 + 3 * i] = settings[i].enabled;
        words[3 + 3 * i] = settings[i].minutes;
        words[4 + 3 * i] = settings[i].degrees;
    }
    words[8] = sound;
    words[WORDS - 2] = checksum(words, WORDS - 2);
    words[WORDS - 1] = COMMIT;

    int next_page = current_page == 0 ? 1 : 0;
    uint32_t address = pages[next_page];
    FLASH_EraseInitTypeDef erase = {
        .TypeErase = FLASH_TYPEERASE_PAGES, .PageAddress = address, .NbPages = 1
    };
    uint32_t failed_page;
    if (HAL_FLASH_Unlock() != HAL_OK) {
        return false;
    }

    bool ok = HAL_FLASHEx_Erase(&erase, &failed_page) == HAL_OK;
    /* Write the commit marker last. The previous page remains readable. */
    for (unsigned i = 0; ok && i < WORDS; ++i) {
        ok = HAL_FLASH_Program(FLASH_TYPEPROGRAM_HALFWORD, address + 2 * i, words[i]) == HAL_OK;
    }
    HAL_FLASH_Lock();
    if (ok && memcmp((const void *)address, words, sizeof words) == 0) {
        current_page = next_page;
        sequence = words[1];
        return true;
    }
    return false;
}
