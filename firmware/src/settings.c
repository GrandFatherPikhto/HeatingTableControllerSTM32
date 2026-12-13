#include "controller.h"
#include "stm32f1xx_hal.h"
#include <string.h>

enum { V1_WORDS = 10, V2_WORDS = 11, V3_WORDS = 12, V4_WORDS = 14,
       MODEL_WORDS = 3 + 2 * MODEL_PARAMETERS,
       V5_WORDS = V4_WORDS + HEATER_COUNT * MODEL_WORDS,
       WORDS = V5_WORDS + HEATER_COUNT, COMMIT = 0x4854 };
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

static bool decode(const uint16_t *words, HeaterSettings *settings, bool *sound,
                   bool *data_output, ThermalModel *models)
{
    unsigned count;
    switch (words[0]) {
    case 1: count = V1_WORDS; break;
    case 2: count = V2_WORDS; break;
    case 3: count = V3_WORDS; break;
    case 4: count = V4_WORDS; break;
    case 5: count = V5_WORDS; break;
    case 6: count = WORDS; break;
    default: return false;
    }
    if (words[count - 1] != COMMIT || words[count - 2] != checksum(words, count - 2)
        || (count >= V2_WORDS && words[8] > 1)
        || (count >= V3_WORDS && words[9] > 1)) {
        return false;
    }

    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        const uint16_t *fields = &words[2 + 3 * i];
        if (fields[0] > 1 || fields[1] > MAX_MINUTES
            || fields[2] < MIN_TARGET || fields[2] > MAX_TARGET) {
            return false;
        }
        unsigned lead = count >= V4_WORDS ? words[10 + i] : 0;
        if (lead > MAX_LEAD_SECONDS) return false;
        unsigned period = count == WORDS ? words[V5_WORDS - 2 + i] : DEFAULT_PWM_PERIOD_S;
        if (period < 1 || period > MAX_PWM_PERIOD_S) return false;
        settings[i] = (HeaterSettings){ fields[0], fields[1], fields[2], lead, period };
        memset(&models[i], 0, sizeof models[i]);
        if (count >= V5_WORDS) {
            const uint16_t *record = &words[12 + MODEL_WORDS * i];
            models[i].enabled = record[0];
            models[i].tag = record[1] | ((uint32_t)record[2] << 16);
            for (unsigned j = 0; j < MODEL_PARAMETERS; ++j) {
                models[i].value[j] = record[3 + 2 * j] | ((uint32_t)record[4 + 2 * j] << 16);
            }
            if (!model_valid(&models[i]) || !model_target_valid(&models[i], fields[2])) return false;
        }
    }
    *sound = count == V1_WORDS || words[8] != 0;
    *data_output = count >= V3_WORDS && words[9] != 0;
    return true;
}

void settings_load(HeaterSettings *settings, bool *sound, bool *data_output, ThermalModel *models)
{
    memset(models, 0, HEATER_COUNT * sizeof *models);
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        settings[i] = (HeaterSettings){ 0, 10, 100, 0, DEFAULT_PWM_PERIOD_S };
    }

    *sound = true;
    *data_output = false;
    for (unsigned page = 0; page < sizeof pages / sizeof pages[0]; ++page) {
        const uint16_t *words = (const uint16_t *)pages[page];
        HeaterSettings candidate[HEATER_COUNT];
        ThermalModel candidate_models[HEATER_COUNT];
        bool candidate_sound;
        bool candidate_data_output;
        if (decode(words, candidate, &candidate_sound, &candidate_data_output, candidate_models)
            && (current_page < 0 || (uint16_t)(words[1] - sequence) == 1)) {
            memcpy(settings, candidate, sizeof candidate);
            memcpy(models, candidate_models, sizeof candidate_models);
            *sound = candidate_sound;
            *data_output = candidate_data_output;
            current_page = (int)page;
            sequence = words[1];
        }
    }
}

bool settings_save(const HeaterSettings *settings, bool sound, bool data_output, const ThermalModel *models)
{
    uint16_t words[WORDS] = { 6, sequence + 1 };
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        if (!model_valid(&models[i]) || !model_target_valid(&models[i], settings[i].degrees)) return false;
        if (settings[i].pwm_period_s < 1 || settings[i].pwm_period_s > MAX_PWM_PERIOD_S) return false;
        words[2 + 3 * i] = settings[i].enabled;
        words[3 + 3 * i] = settings[i].minutes;
        words[4 + 3 * i] = settings[i].degrees;
        words[10 + i] = settings[i].lead_seconds;
        words[V5_WORDS - 2 + i] = settings[i].pwm_period_s;
        uint16_t *record = &words[12 + MODEL_WORDS * i];
        record[0] = models[i].enabled;
        record[1] = (uint16_t)models[i].tag;
        record[2] = (uint16_t)(models[i].tag >> 16);
        for (unsigned j = 0; j < MODEL_PARAMETERS; ++j) {
            record[3 + 2 * j] = (uint16_t)models[i].value[j];
            record[4 + 2 * j] = (uint16_t)(models[i].value[j] >> 16);
        }
    }
    words[8] = sound;
    words[9] = data_output;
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
