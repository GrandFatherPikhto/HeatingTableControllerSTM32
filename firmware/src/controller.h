#pragma once

#include <stdbool.h>
#include <stdint.h>

enum { HEATER_COUNT = 2, MAX_MINUTES = 999, MIN_TARGET = 30,
       MAX_TARGET = 200, TRIP_C = 250 };

typedef struct {
    uint16_t enabled;
    uint16_t minutes;
    uint16_t degrees;
} HeaterSettings;

void settings_load(HeaterSettings settings[HEATER_COUNT], bool *sound);
bool settings_save(const HeaterSettings settings[HEATER_COUNT], bool sound);

void board_init(void);
void watchdog_start(void);
void watchdog_feed(void);
void heater_write(unsigned channel, bool on);
void buzzer_write(bool on);
int temperature_read(unsigned channel);
bool lcd_init(void);
bool lcd_write(unsigned row, unsigned column, char value);
