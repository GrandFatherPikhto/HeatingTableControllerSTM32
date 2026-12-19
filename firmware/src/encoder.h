#pragma once
#include <stdint.h>

/* PA0/PA1 quadrature, one menu step per full cycle returning to 11.
 * Initialize once before sampling starts. One ISR producer, one main-loop consumer.
 * Sampling must continue every millisecond even while the foreground is busy. */
void encoder_init(uint32_t pins);
void encoder_sample(uint32_t pins);
/* Returns the oldest detent (+1/-1), or zero when the queue is empty. */
int encoder_read(void);
void encoder_discard(void);
