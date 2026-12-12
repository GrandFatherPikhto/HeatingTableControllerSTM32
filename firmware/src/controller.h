#pragma once

#include <stdbool.h>
#include <stdint.h>

enum { HEATER_COUNT = 2, MAX_MINUTES = 999, MIN_TARGET = 30,
       MAX_TARGET = 250, TRIP_C = 270, MAX_LEAD_SECONDS = 120 };

typedef struct {
    uint16_t enabled;
    uint16_t minutes;
    uint16_t degrees;
    uint16_t lead_seconds;
} HeaterSettings;

void settings_load(HeaterSettings settings[HEATER_COUNT], bool *sound, bool *data_output);
bool settings_save(const HeaterSettings settings[HEATER_COUNT], bool sound, bool data_output);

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
