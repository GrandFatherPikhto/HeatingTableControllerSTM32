#include "controller.h"
#include <math.h>
#include <stddef.h>

/* Capacities J/K * 1000, conductances W/K * 1e6, radiation W/K^4 * 1e15,
 * power W * 1000, ambient kelvin * 1000, target bounds in quarter-degrees. */
bool model_valid(const ThermalModel *m)
{
    if (m->enabled > 1) return false;
    bool empty = m->tag == 0;
    for (unsigned i = 0; i < MODEL_PARAMETERS; ++i) empty &= m->value[i] == 0;
    if (empty) return !m->enabled;
    static const uint32_t lower[] = {
        1000, 20000, 1000, 0, 0, 0, 1000, 233150, MIN_TARGET * 4, MIN_TARGET * 4
    };
    static const uint32_t upper[] = {
        50000000, 50000000, 500000000, 100000000, 100000000, 10000000,
        20000000, 373150, MAX_TARGET * 4, MAX_TARGET * 4
    };
    for (unsigned i = 0; i < MODEL_PARAMETERS; ++i) {
        if (m->value[i] < lower[i] || m->value[i] > upper[i]) return false;
    }
    return m->value[M_MIN_TARGET] < m->value[M_MAX_TARGET];
}

bool model_target_valid(const ThermalModel *m, unsigned target_c)
{
    return !m->enabled || (model_valid(m) && target_c * 4 >= m->value[M_MIN_TARGET]
                          && target_c * 4 <= m->value[M_MAX_TARGET]);
}

typedef struct { float cd, ch, g, kh, kd, kr, p, ambient; } Physics;

static Physics physics(const ThermalModel *m)
{
    return (Physics){ m->value[M_DISK_CAPACITY] / 1000.0f,
        m->value[M_HEATER_CAPACITY] / 1000.0f, m->value[M_CONTACT] / 1000000.0f,
        m->value[M_HEATER_LOSS] / 1000000.0f, m->value[M_DISK_CONVECTION] / 1000000.0f,
        m->value[M_DISK_RADIATION] / 1.0e15f, m->value[M_POWER] / 1000.0f,
        m->value[M_AMBIENT_MK] / 1000.0f - 273.15f };
}

static float fourth(float value) { float square = value * value; return square * square; }
static float absolute(float value) { return value < 0 ? -value : value; }
static float bounded(float value, float lower, float upper)
{
    return value < lower ? lower : value > upper ? upper : value;
}

static float disk_loss(const Physics *p, float disk)
{
    return p->kd * (disk - p->ambient)
        + p->kr * (fourth(disk + 273.15f) - fourth(p->ambient + 273.15f));
}

/* Same stable semi-implicit heat balances as the PC model; radiation is linearized. */
static bool advance(const Physics *p, float *heater, float *disk, float dt, bool on)
{
    float kelvin = *disk + 273.15f;
    float gradient = 4 * p->kr * kelvin * kelvin * kelvin;
    float a = p->ch / dt + p->g + p->kh;
    float b = p->cd / dt + p->g + p->kd + gradient;
    float rh = p->ch / dt * *heater + (on ? p->p : 0) + p->kh * p->ambient;
    float rd = p->cd / dt * *disk + p->kd * p->ambient
        - p->kr * (fourth(kelvin) - fourth(p->ambient + 273.15f)) + gradient * *disk;
    float determinant = a * b - p->g * p->g;
    *heater = (rh * b + p->g * rd) / determinant;
    *disk = (rd * a + p->g * rh) / determinant;
    return isfinite(*heater) && isfinite(*disk)
        && *heater >= -100 && *heater <= 2000 && *disk >= -100 && *disk <= 1500;
}

static int coast_peak(const Physics *p, float heater, float disk)
{
    float peak = disk;
    for (unsigned second = 0; second < 1200; ++second) {
        float previous = disk;
        if (!advance(p, &heater, &disk, 1, false)) return -1;
        if (disk > peak) peak = disk;
        if (disk <= previous) return (int)(peak * 4 + 0.5f);
    }
    return -1;  /* An unbounded/unresolved forecast never grants heating. */
}

void model_update(ModelState *s, const ThermalModel *m, int temperature_quarters,
                  int32_t rate, uint32_t now, bool output)
{
    if (!m->enabled || !model_valid(m) || temperature_quarters < 0) {
        s->initialized = s->reliable = false;
        return;
    }
    Physics p = physics(m);
    float raw = temperature_quarters / 4.0f;
    uint32_t elapsed = now - s->sampled_ms;
    if (!s->initialized || elapsed > 1000) {
        s->heater = raw + (p.cd * (rate / 4000.0f) + disk_loss(&p, raw)) / p.g;
        if (s->heater < p.ambient) s->heater = p.ambient;
        if (s->heater > 1500) s->heater = 1500;
        s->disk = s->last_raw = raw;
        s->feedback_disk = raw;
        s->innovation_filter = 0;
        model_control_reset(s);
        s->sampled_ms = now;
        s->initialized_ms = now;
        s->initialized = true;
        s->reliable = false;
        s->good_samples = 0;
        return;
    }
    if (!elapsed) return;
    s->sampled_ms = now;
    float dt = elapsed / 1000.0f;
    if (!advance(&p, &s->heater, &s->disk, dt, output)) {
        s->initialized = s->reliable = false;
        return;
    }
    /* Reject gross sensor jumps in the observer only. Raw temperature still trips
     * protection immediately in main.c; heating is held off until readings settle. */
    float limit = 2 + 4 * p.p / p.cd * dt;
    if (absolute(raw - s->last_raw) > limit) {
        s->good_samples = 0;
        s->reliable = false;
        return;
    }
    float innovation = raw - s->disk;
    float gain = p.cd / (p.g * 15);  /* About 15 s hidden-heater convergence. */
    if (gain > 30) gain = 30;
    /* Suppress differentiation of thermocouple noise into hidden-heater energy. */
    s->innovation_filter += dt / (2 + dt) * (innovation - s->innovation_filter);
    s->heater += gain * s->innovation_filter;
    s->feedback_disk += dt / (2 + dt) * (raw - s->feedback_disk);
    s->disk = raw;
    s->last_raw = raw;
    if (s->heater < p.ambient) s->heater = p.ambient;
    if (s->heater > 1500) s->heater = 1500;
    if (s->good_samples < 4) ++s->good_samples;
    s->peak_quarters = coast_peak(&p, s->heater, raw);
    /* Observe with output off after boot/model replacement, including warm starts.
     * A single disk reading cannot reveal the hidden heater's stored energy. */
    s->reliable = now - s->initialized_ms >= 30000 && s->good_samples >= 4
        && s->peak_quarters >= temperature_quarters;
}

void model_control_reset(ModelState *s)
{
    s->integral_rate = s->pwm_remainder = 0;
    s->power_permille = s->pwm_on_slots = 0;
    s->pwm_slot = 0;
    s->control_seen = s->drive = s->approaching = false;
}

static float requested_power(const Physics *p, const ModelState *s, float target, const uint16_t *t)
{
    /* Outer loop requests a disk ramp; inner loop supplies the required heater
     * energy. At equilibrium the command replenishes losses continuously. */
    float disk = s->feedback_disk;
    float flux = disk_loss(p, disk) + p->cd * ((target - disk) / 90 + s->integral_rate);
    float desired_heater = disk + flux / p->g;
    return p->g * (s->heater - disk) + p->kh * (s->heater - p->ambient)
        + p->ch * (desired_heater - s->heater) / t[T_HEATER_TIME];
}

bool model_power_output(ModelState *s, const ThermalModel *m, unsigned target_c, unsigned pwm_period_s)
{
    return model_power_output_tuned(s, m, target_c, pwm_period_s, NULL);
}

bool model_power_output_tuned(ModelState *s, const ThermalModel *m, unsigned target_c,
                              unsigned pwm_period_s, const ControlTuning *tuning)
{
    const uint16_t *t = tuning_values(tuning);
    if (!s->reliable || !m->enabled || !model_valid(m) || !model_target_valid(m, target_c)
            || pwm_period_s < 1 || pwm_period_s > MAX_PWM_PERIOD_S || !tuning_valid(tuning)) {
        model_control_reset(s);
        return false;
    }
    /* main.c may call regulate many times per sample; a packet must not advance
     * or integrate the same measurement twice. Transitions stay on sample edges. */
    if (s->control_seen && s->control_sample_ms == s->sampled_ms) return s->drive;
    unsigned window_packets = pwm_period_s * 1000 / POWER_PACKET_MS;
    if (!s->control_seen) s->pwm_slot = window_packets - 1;
    float dt = s->control_seen ? (s->sampled_ms - s->control_sample_ms) / 1000.0f : .25f;
    dt = bounded(dt, 0, 1);
    s->control_seen = true;
    s->control_sample_ms = s->sampled_ms;
    Physics p = physics(m);
    float cutoff = (float)target_c - t[T_RAMP_DELTA];
    if (!t[T_RAMP_DELTA]) s->approaching = false;
    else if (s->last_raw >= cutoff) s->approaching = true;
    else if (s->last_raw < cutoff - 2) s->approaching = false;
    unsigned cap = s->approaching ? t[T_APPROACH_POWER] : t[T_MAX_POWER];
    float maximum = p.p * cap / 100;
    if (!t[T_INTEGRAL_TIME]) s->integral_rate = 0;
    float error = target_c - s->feedback_disk;
    float power = requested_power(&p, s, (float)target_c, t);
    bool coast_limit = s->peak_quarters > (int)(target_c * 4 + t[T_COAST_QUARTERS]);
    /* Slow near-target correction, with saturation anti-windup. */
    if (t[T_INTEGRAL_TIME] && !coast_limit && absolute(error) <= 5
            && ((power > 0 && power < maximum) || (power <= 0 && error > 0)
                || (power >= maximum && error < 0))) {
        s->integral_rate = bounded(s->integral_rate + error * dt / (90.0f * t[T_INTEGRAL_TIME]), -.1f, .1f);
        power = requested_power(&p, s, (float)target_c, t);
    }
    float duty = coast_limit ? 0 : bounded(power / p.p, 0, cap / 100.0f);
    s->power_permille = (unsigned)(duty * 1000 + .5f);
    s->pwm_slot = (s->pwm_slot + 1) % window_packets;
    if (s->pwm_slot == 0) {
        float packets = duty * window_packets + s->pwm_remainder;
        s->pwm_on_slots = (unsigned)packets;
        if (s->pwm_on_slots > window_packets) s->pwm_on_slots = window_packets;
        s->pwm_remainder = packets - s->pwm_on_slots;
    }
    unsigned capped_slots = (cap * window_packets + 99) / 100;
    if (s->pwm_on_slots > capped_slots) s->pwm_on_slots = capped_slots;
    if (s->power_permille == 0) {
        s->pwm_on_slots = 0;
        if (coast_limit) s->pwm_remainder = 0;
    } else if (s->power_permille == 1000) {
        s->pwm_on_slots = window_packets;
    }
    s->drive = s->pwm_slot < s->pwm_on_slots;
    return s->drive;
}
