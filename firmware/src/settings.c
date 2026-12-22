#include "controller.h"
#include "stm32f1xx_hal.h"
#include <string.h>

enum { WORDS = CONFIG_CAPACITY / 2, RECORD_VERSION = 11, PROGRAM_TRIP_VERSION = 10, LEGACY_RECORD_VERSION = 9, COMMIT = 0x4854,
       MODEL_WORDS = 3 + 2 * MODEL_PARAMETERS, RECORD_PREFIX = 63 };
ProgramBank program_bank;
_Static_assert(sizeof(ProgramBank) <= 2000, "RAM pool budget exceeded");

const uint16_t *tuning_values(const ControlTuning *t)
{
    static const uint16_t defaults[] = {100, 0, 20, 15, 300, 8};
    if (t) for (unsigned i = 0; i < TUNING_PARAMETERS; ++i)
        if (t->value[i]) return t->value;
    return defaults;
}
bool tuning_valid(const ControlTuning *t)
{
    const uint16_t *v = tuning_values(t);
    return v[0] >= 1 && v[0] <= 100 && v[1] <= 200 && v[2] <= v[0]
        && v[3] >= 5 && v[3] <= 120 && v[4] <= 3600 && v[5] <= 40;
}
unsigned configuration_size(const ProgramBank *b)
{ return CONFIG_BASE_BYTES + PROGRAM_BYTES * b->count + STEP_BYTES * b->used_steps; }

bool program_allocate(ProgramBank *b, unsigned slot, const HeatingProgram *p)
{
    if (slot >= b->count || !p->step_count || p->step_count > PROGRAM_STEPS) return false;
    HeatingProgram *old = &b->items[slot];
    if (old->step_count && old->step_count != p->step_count) return false;
    unsigned first = old->step_count ? old->first_step : b->used_steps;
    unsigned used = b->used_steps + (old->step_count ? 0 : p->step_count);
    if (used > PROGRAM_STEPS || CONFIG_BASE_BYTES + PROGRAM_BYTES * b->count + STEP_BYTES * used > CONFIG_CAPACITY)
        return false;
    *old = *p; old->first_step = first; b->used_steps = used;
    return true;
}

bool programs_valid(const ProgramBank *b)
{
    if (b->count > PROGRAM_COUNT || b->selected > b->count || b->used_steps > PROGRAM_STEPS
            || configuration_size(b) > CONFIG_CAPACITY) return false;
    bool seen[PROGRAM_STEPS] = {0}; unsigned used = 0;
    for (unsigned i = 0; i < b->count; ++i) {
        const HeatingProgram *p = &b->items[i];
        unsigned length = 0;
        while (length <= PROGRAM_NAME && p->name[length]) {
            char c = p->name[length++];
            if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                || (c >= '0' && c <= '9') || c == '_' || c == '-')) return false;
        }
        if (!length || length > PROGRAM_NAME || p->channel < 1 || p->channel > HEATER_COUNT
                || p->pwm_period_s < 1 || p->pwm_period_s > MAX_PWM_PERIOD_S || !p->step_count
                || p->first_step + p->step_count > b->used_steps || !tuning_valid(&p->tuning)) return false;
        for (unsigned j = 0; j < i; ++j) if (!strcmp(p->name, b->items[j].name)) return false;
        for (unsigned j = 0; j < p->step_count; ++j) {
            unsigned index = p->first_step + j;
            const ProgramStep *step = &b->steps[index];
            if (seen[index] || step->degrees < MIN_TARGET || step->degrees > MAX_TARGET || step->degrees >= step->trip_c || step->trip_c > TRIP_C
                    || step->minutes > MAX_MINUTES || (!step->minutes && j + 1 < p->step_count)
                    || step->max_power_pct < 1 || step->max_power_pct > 100
                    || step->ramp_cutoff_delta_c > 200 || step->approach_power_pct > step->max_power_pct) return false;
            seen[index] = true; ++used;
        }
    }
    return used == b->used_steps;
}
bool settings_configuration_valid(const HeaterSettings *h, const ThermalModel *m,
                                  const ProgramBank *b, bool all)
{
    if (!programs_valid(b)) return false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i)
        if (h[i].enabled > 1 || h[i].minutes > MAX_MINUTES || h[i].degrees < MIN_TARGET
                || h[i].degrees > MAX_TARGET || h[i].lead_seconds > MAX_LEAD_SECONDS
                || h[i].pwm_period_s < 1 || h[i].pwm_period_s > MAX_PWM_PERIOD_S
                || !model_valid(&m[i]) || !model_target_valid(&m[i], h[i].degrees)) return false;
    if (all) for (unsigned i = 0; i < b->count; ++i) {
        const HeatingProgram *p = &b->items[i];
        if (!m[p->channel - 1].enabled) return false;
        for (unsigned j = 0; j < p->step_count; ++j)
            if (!model_target_valid(&m[p->channel - 1], program_step(b, p, j)->degrees)) return false;
    }
    return true;
}
static const uint32_t pages[] = {0x0800F800U, 0x0800FC00U};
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


static bool encode_record(uint16_t *w, const HeaterSettings *h, bool sound, bool data,
                          const ThermalModel *m, const ProgramBank *b)
{
    if (!settings_configuration_valid(h, m, b, false)) return false;
    memset(w, 0, WORDS * sizeof *w);
    w[0] = RECORD_VERSION; w[1] = sequence + 1; w[2] = configuration_size(b) / 2;
    w[3] = sound; w[4] = data; w[5] = b->count; w[6] = b->selected;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        unsigned base = 7 + 5*i;
        w[base] = h[i].enabled; w[base+1] = h[i].minutes; w[base+2] = h[i].degrees;
        w[base+3] = h[i].lead_seconds; w[base+4] = h[i].pwm_period_s;
        base = 17 + MODEL_WORDS*i;
        w[base] = m[i].enabled; w[base+1] = m[i].tag; w[base+2] = m[i].tag >> 16;
        for (unsigned j = 0; j < MODEL_PARAMETERS; ++j) {
            w[base+3+2*j] = m[i].value[j]; w[base+4+2*j] = m[i].value[j] >> 16;
        }
    }
    unsigned cursor = RECORD_PREFIX;
    for (unsigned i = 0; i < b->count; ++i) {
        const HeatingProgram *p = &b->items[i];
        for (unsigned j = 0; j <= PROGRAM_NAME && p->name[j]; ++j)
            w[cursor+j/2] |= (uint16_t)(uint8_t)p->name[j] << (8*(j%2));
        cursor += 7;
        w[cursor++] = p->channel; w[cursor++] = p->pwm_period_s; w[cursor++] = p->step_count;
        const uint16_t *t = tuning_values(&p->tuning);
        for (unsigned j = T_HEATER_TIME; j < TUNING_PARAMETERS; ++j) w[cursor++] = t[j];
        for (unsigned j = 0; j < p->step_count; ++j) {
            const ProgramStep *step = program_step(b, p, j);
            /* The target fits in one byte; its high byte stores 300 minus trip_c. */
            w[cursor++] = step->degrees | ((TRIP_C - step->trip_c) << 8);
            w[cursor++] = step->minutes;
            w[cursor++] = step->max_power_pct; w[cursor++] = step->ramp_cutoff_delta_c;
            w[cursor++] = step->approach_power_pct;
        }
    }
    w[cursor] = checksum(w, cursor); w[cursor+1] = COMMIT;
    return cursor + 2 == w[2];
}
static bool decode(const uint16_t *w, HeaterSettings *h, bool *sound, bool *data,
                   ThermalModel *m, ProgramBank *b)
{
    unsigned n = w[2];
    if ((w[0] != RECORD_VERSION && w[0] != PROGRAM_TRIP_VERSION && w[0] != LEGACY_RECORD_VERSION) || n < CONFIG_BASE_BYTES/2 || n > WORDS || w[n-1] != COMMIT
            || w[n-2] != checksum(w, n-2) || w[3] > 1 || w[4] > 1 || w[5] > PROGRAM_COUNT) return false;
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        unsigned base = 7 + 5*i;
        h[i] = (HeaterSettings){w[base], w[base+1], w[base+2], w[base+3], w[base+4]};
        base = 17 + MODEL_WORDS*i;
        memset(&m[i], 0, sizeof m[i]); m[i].enabled = w[base];
        m[i].tag = w[base+1] | ((uint32_t)w[base+2] << 16);
        for (unsigned j = 0; j < MODEL_PARAMETERS; ++j)
            m[i].value[j] = w[base+3+2*j] | ((uint32_t)w[base+4+2*j] << 16);
    }
    memset(b, 0, sizeof *b); b->count = w[5]; b->selected = w[6];
    unsigned cursor = RECORD_PREFIX;
    for (unsigned i = 0; i < b->count; ++i) {
        if (cursor + PROGRAM_BYTES/2 > n-2) return false;
        HeatingProgram p = {0};
        for (unsigned j = 0; j <= PROGRAM_NAME; ++j) p.name[j] = w[cursor+j/2] >> (8*(j%2));
        unsigned legacy_trip = w[0] == PROGRAM_TRIP_VERSION ? TRIP_C - (w[cursor+6] >> 8) : TRIP_C;
        cursor += 7;
        p.channel = w[cursor++]; p.pwm_period_s = w[cursor++]; p.step_count = w[cursor++];
        memcpy(p.tuning.value, tuning_values(NULL), sizeof p.tuning.value);
        for (unsigned j = T_HEATER_TIME; j < TUNING_PARAMETERS; ++j) p.tuning.value[j] = w[cursor++];
        if (cursor + p.step_count*STEP_BYTES/2 > n-2 || !program_allocate(b, i, &p)) return false;
        for (unsigned j = 0; j < p.step_count; ++j) {
            ProgramStep *step = &b->steps[b->items[i].first_step+j];
            unsigned target = w[cursor];
            unsigned trip = legacy_trip;
            if (w[0] == RECORD_VERSION) {
                trip = TRIP_C - (target >> 8);
                target &= 0xFF;
            }
            *step = (ProgramStep){target, w[cursor+1], w[cursor+2], w[cursor+3], w[cursor+4], trip};
            cursor += 5;
        }
    }
    if (cursor != n-2 || configuration_size(b) != n*2 || !settings_configuration_valid(h, m, b, false)) return false;
    *sound = w[3]; *data = w[4];
    return true;
}
void settings_load(HeaterSettings *h, bool *sound, bool *data, ThermalModel *m)
{
    memset(&program_bank, 0, sizeof program_bank); memset(m, 0, HEATER_COUNT*sizeof *m);
    for (unsigned i = 0; i < HEATER_COUNT; ++i) h[i] = (HeaterSettings){0, 10, 100, 0, DEFAULT_PWM_PERIOD_S};
    *sound = true; *data = false;
    for (unsigned page = 0; page < 2; ++page) {
        const uint16_t *w = (const uint16_t *)pages[page];
        HeaterSettings candidate[HEATER_COUNT]; ThermalModel models[HEATER_COUNT]; ProgramBank bank;
        bool s, d;
        if (decode(w, candidate, &s, &d, models, &bank)
                && (current_page < 0 || (uint16_t)(w[1]-sequence) == 1)) {
            memcpy(h, candidate, sizeof candidate); memcpy(m, models, sizeof models);
            program_bank = bank; *sound = s; *data = d; current_page = page; sequence = w[1];
        }
    }
}
bool settings_save(const HeaterSettings *h, bool sound, bool data, const ThermalModel *m)
{ return settings_save_programs(h, sound, data, m, &program_bank); }
uint32_t settings_fingerprint(const HeaterSettings *h, bool sound, bool data, const ThermalModel *m, const ProgramBank *b)
{
    uint16_t w[WORDS];
    if (!encode_record(w, h, sound, data, m, b)) return 0;
    uint32_t crc = UINT32_MAX;
    for (unsigned i = 2; i < w[2]-2U; ++i) {
        unsigned value = i == 6 ? 0 : w[i];
        for (unsigned byte = 0; byte < 2; ++byte) {
            crc ^= (value >> (8*byte)) & 255;
            for (unsigned bit = 0; bit < 8; ++bit) crc = (crc >> 1) ^ ((crc & 1) ? 0xEDB88320U : 0);
        }
    }
    return ~crc;
}

bool settings_save_programs(const HeaterSettings *settings, bool sound, bool data_output,
                            const ThermalModel *models, const ProgramBank *bank)
{
    uint16_t words[WORDS];
    if (!encode_record(words, settings, sound, data_output, models, bank)) return false;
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
    for (unsigned i = 0; ok && i < words[2]; ++i) {
        ok = HAL_FLASH_Program(FLASH_TYPEPROGRAM_HALFWORD, address + 2 * i, words[i]) == HAL_OK;
    }
    HAL_FLASH_Lock();
    if (ok && memcmp((const void *)address, words, words[2] * sizeof *words) == 0) {
        current_page = next_page;
        sequence = words[1];
        return true;
    }
    return false;
}
