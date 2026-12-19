#include "encoder.h"

enum { QUEUE_SIZE = 64 };
static unsigned previous;
static int movement;
/* Aligned indices and entries are atomic on Cortex-M3. Volatile also keeps the
 * entry store before publication of head, and the entry read before tail moves. */
static volatile unsigned head, tail;
static volatile int8_t steps[QUEUE_SIZE];

void encoder_init(uint32_t pins)
{
    previous = pins & 3U;
    movement = 0;
    head = tail = 0;
}

void encoder_sample(uint32_t pins)
{
    static const int8_t transitions[16] = {
        0, 1, -1, 0, -1, 0, 0, 1, 1, 0, 0, -1, 0, -1, 1, 0
    };
    unsigned phase = pins & 3U;
    if ((previous ^ phase) == 3) movement = 0;
    movement += transitions[(previous << 2) | phase];
    previous = phase;
    if (phase != 3) return;

    int step = (movement == 4) - (movement == -4);
    movement = 0;
    if (!step) return;
    unsigned next = (head + 1) % QUEUE_SIZE;
    if (next == tail) return; /* Full: keep the existing ordered input. */
    steps[head] = (int8_t)step;
    head = next;
}

int encoder_read(void)
{
    if (tail == head) return 0;
    int step = steps[tail];
    tail = (tail + 1) % QUEUE_SIZE;
    return step;
}

void encoder_discard(void)
{
    tail = head;
}
