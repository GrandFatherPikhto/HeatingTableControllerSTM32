#pragma once

#include <stdbool.h>
#include <stdint.h>

enum { HEATER_COUNT = 2, MAX_MINUTES = 999, MIN_TARGET = 30,
       MAX_TARGET = 250, TRIP_C = 300, MAX_LEAD_SECONDS = 120 };
enum { POWER_PACKET_MS = 250, DEFAULT_PWM_PERIOD_S = 2, MAX_PWM_PERIOD_S = 10 };

typedef struct {
    uint16_t enabled;
    uint16_t minutes;
    uint16_t degrees;
    uint16_t lead_seconds;
    uint16_t pwm_period_s;
} HeaterSettings;

enum { M_DISK_CAPACITY, M_HEATER_CAPACITY, M_CONTACT, M_HEATER_LOSS,
       M_DISK_CONVECTION, M_DISK_RADIATION, M_POWER, M_AMBIENT_MK,
       M_MIN_TARGET, M_MAX_TARGET, MODEL_PARAMETERS };

/* Integer wire/flash representation; units/scales are defined in thermal_model.c. */
typedef struct {
    uint32_t tag;
    uint32_t value[MODEL_PARAMETERS];
    uint16_t enabled;
} ThermalModel;

typedef struct {
    float heater, disk, last_raw;
    float feedback_disk, innovation_filter, integral_rate, pwm_remainder;
    uint32_t sampled_ms, initialized_ms;
    uint32_t control_sample_ms;
    int peak_quarters;
    unsigned good_samples, power_permille, pwm_slot, pwm_on_slots;
    bool initialized, reliable, control_seen, drive;
} ModelState;

bool model_valid(const ThermalModel *model);
bool model_target_valid(const ThermalModel *model, unsigned target_c);
void model_update(ModelState *state, const ThermalModel *model, int temperature_quarters,
                  int32_t rate, uint32_t now, bool output);
void model_control_reset(ModelState *state);
bool model_power_output(ModelState *state, const ThermalModel *model, unsigned target_c,
                        unsigned pwm_period_s);

void settings_load(HeaterSettings settings[HEATER_COUNT], bool *sound, bool *data_output,
                   ThermalModel models[HEATER_COUNT]);
bool settings_save(const HeaterSettings settings[HEATER_COUNT], bool sound, bool data_output,
                   const ThermalModel models[HEATER_COUNT]);

void board_init(void);
void watchdog_start(void);
void watchdog_feed(void);
void heater_write(unsigned channel, bool on);
void buzzer_write(bool on);
/* Copies a complete message; returns immediately, false if busy or unavailable. */
bool serial_write(const char *data, unsigned length);
/* Returns a received byte, or -1 if no data is available. */
int serial_read(void);
int temperature_read(unsigned channel);
bool lcd_init(void);
bool lcd_write(unsigned row, unsigned column, char value);
