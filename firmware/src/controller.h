#pragma once

#include <stdbool.h>
#include <stdint.h>

enum { HEATER_COUNT = 2, MAX_MINUTES = 999, MIN_TARGET = 50,
       MAX_TARGET = 250, TRIP_C = 300, MAX_LEAD_SECONDS = 120 };
enum { POWER_PACKET_MS = 250, DEFAULT_PWM_PERIOD_S = 2, MAX_PWM_PERIOD_S = 10 };

typedef struct {
    uint16_t enabled;
    uint16_t minutes;
    uint16_t degrees;
    uint16_t lead_seconds;
    uint16_t pwm_period_s;
} HeaterSettings;

enum { CONFIG_CAPACITY = 1024, CONFIG_BASE_BYTES = 130,
       PROGRAM_BYTES = 26, STEP_BYTES = 10,
       PROGRAM_COUNT = (CONFIG_CAPACITY - CONFIG_BASE_BYTES) / (PROGRAM_BYTES + STEP_BYTES),
       PROGRAM_STEPS = (CONFIG_CAPACITY - CONFIG_BASE_BYTES - PROGRAM_BYTES) / STEP_BYTES,
       PROGRAM_NAME = 12,
       PROGRAM_BAND_QUARTERS = 8 };
enum { T_MAX_POWER, T_RAMP_DELTA, T_APPROACH_POWER, T_HEATER_TIME,
       T_INTEGRAL_TIME, T_COAST_QUARTERS, TUNING_PARAMETERS };
typedef struct { uint16_t value[TUNING_PARAMETERS]; } ControlTuning;
/* All-zero is the legacy/default sentinel. Temperatures are deltas, not times. */
const uint16_t *tuning_values(const ControlTuning *tuning);
bool tuning_valid(const ControlTuning *tuning);
typedef struct {
    uint16_t degrees, minutes, max_power_pct, ramp_cutoff_delta_c, approach_power_pct, trip_c;
} ProgramStep;
typedef struct {
    char name[PROGRAM_NAME + 1];
    uint16_t channel, pwm_period_s, step_count, first_step;
    ControlTuning tuning;
} HeatingProgram;
typedef struct {
    uint16_t count, selected; /* 0 = Manual; otherwise one-based slot. */
    uint16_t used_steps;
    HeatingProgram items[PROGRAM_COUNT];
    ProgramStep steps[PROGRAM_STEPS];
} ProgramBank;
extern ProgramBank program_bank;
bool programs_valid(const ProgramBank *bank);
unsigned configuration_size(const ProgramBank *bank);
bool program_allocate(ProgramBank *bank, unsigned slot, const HeatingProgram *program);
static inline const ProgramStep *program_step(const ProgramBank *bank, const HeatingProgram *p, unsigned index)
{ return &bank->steps[p->first_step + index]; }

enum { M_DISK_CAPACITY, M_HEATER_CAPACITY, M_CONTACT, M_HEATER_LOSS,
       M_DISK_CONVECTION, M_DISK_RADIATION, M_POWER, M_AMBIENT_MK,
       M_MIN_TARGET, M_MAX_TARGET, MODEL_PARAMETERS };

/* Integer wire/flash representation; units/scales are defined in thermal_model.c. */
typedef struct {
    uint32_t tag;
    uint32_t value[MODEL_PARAMETERS];
    uint16_t enabled;
} ThermalModel;

enum { CONTROL_PROTOCOL = 5, CONFIGURATION_SCHEMA = 5 };
typedef struct {
    HeaterSettings heaters[HEATER_COUNT];
    ThermalModel models[HEATER_COUNT];
    ProgramBank programs;
    bool sound, data_output;
} ControllerConfiguration;
bool settings_configuration_valid(const HeaterSettings *settings, const ThermalModel *models,
                                  const ProgramBank *bank, bool check_all_programs);
uint32_t settings_fingerprint(const HeaterSettings *settings, bool sound, bool data_output,
                              const ThermalModel *models, const ProgramBank *bank);

typedef struct {
    float heater, disk, last_raw;
    float feedback_disk, innovation_filter, integral_rate, pwm_remainder;
    uint32_t sampled_ms, initialized_ms;
    uint32_t control_sample_ms;
    int peak_quarters;
    unsigned good_samples, power_permille, pwm_slot, pwm_on_slots;
    bool initialized, reliable, control_seen, drive, approaching;
} ModelState;

bool model_valid(const ThermalModel *model);
bool model_target_valid(const ThermalModel *model, unsigned target_c);
void model_update(ModelState *state, const ThermalModel *model, int temperature_quarters,
                  int32_t rate, uint32_t now, bool output, bool forecast);
void model_control_reset(ModelState *state);
bool model_power_output(ModelState *state, const ThermalModel *model, unsigned target_c,
                        unsigned pwm_period_s);

bool model_power_output_tuned(ModelState *state, const ThermalModel *model, int raw_quarters,
                              unsigned target_c, unsigned pwm_period_s, const ControlTuning *tuning);

void settings_load(HeaterSettings settings[HEATER_COUNT], bool *sound, bool *data_output,
                   ThermalModel models[HEATER_COUNT]);
bool settings_save(const HeaterSettings settings[HEATER_COUNT], bool sound, bool data_output,
                   const ThermalModel models[HEATER_COUNT]);

void board_init(void);
bool watchdog_reset_detected(void);
void watchdog_start(void);
void watchdog_feed(void);
void heater_write(unsigned channel, bool on);
void buzzer_write(bool on);
/* Copies a complete message; returns immediately, false if busy or unavailable. */
bool serial_write(const char *data, unsigned length);
/* Returns a received byte, or -1 if no data is available. */
int serial_read(void);
typedef enum {
    TEMP_SPI_ERROR = -1,
    TEMP_BAD_FRAME = -2,
    TEMP_OPEN = -3,
    TEMP_ZERO = -4,
    TEMP_NOT_SAMPLED = -5
} TemperatureError;
int temperature_read(unsigned channel, uint16_t *raw_frame);
enum { LCD_RUN_ICON = 1 };
bool lcd_init(void);
bool lcd_write(unsigned row, unsigned column, char value);

/* Same atomic flash record, including a replacement program bank. */
bool settings_save_programs(const HeaterSettings *settings, bool sound, bool data_output,
                            const ThermalModel *models, const ProgramBank *bank);
