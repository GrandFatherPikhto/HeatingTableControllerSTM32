/* Private HT1 v5 implementation. Included after main.c's parsers so it shares
 * the control state without exporting hardware/runtime globals. */
static void capture_configuration(ControllerConfiguration *c)
{
    memset(c, 0, sizeof *c);
    memcpy(c->heaters, settings, sizeof settings);
    memcpy(c->models, models, sizeof models);
    c->programs = program_bank;
    c->sound = sound;
    c->data_output = data_output;
}

static uint32_t configuration_fingerprint(const ControllerConfiguration *c)
{
    return settings_fingerprint(c->heaters, c->sound, c->data_output, c->models, &c->programs);
}

static void control_reset(void)
{
    stop();
    memset(&control, 0, sizeof control);
    capture_configuration(&control.saved);
    control.hash = control.saved_hash = configuration_fingerprint(&control.saved);
    control.observed_selection = program_bank.selected;
    control.revision = 1;
    control.initialized = true;
    program_stage = program_hold_ms = 0;
    program_previous_band = completed = false;
    elapsed_ms = 0;
    memset(expired, 0, sizeof expired);
}

static void control_refresh(void)
{
    if (!control.initialized) { control_reset(); return; }
    uint32_t hash = settings_fingerprint(settings, sound, data_output, models, &program_bank);
    if (hash != control.hash || program_bank.selected != control.observed_selection) {
        control.hash = hash;
        control.observed_selection = program_bank.selected;
        if (++control.revision == 0) ++control.revision;
        control.armed_token = 0;
    }
}

static void remember_saved(const HeaterSettings *heaters, bool new_sound, bool new_data,
                           const ThermalModel *new_models, const ProgramBank *bank)
{
    memset(&control.saved, 0, sizeof control.saved);
    memcpy(control.saved.heaters, heaters, sizeof control.saved.heaters);
    memcpy(control.saved.models, new_models, sizeof control.saved.models);
    control.saved.programs = *bank;
    control.saved.sound = new_sound;
    control.saved.data_output = new_data;
    control.saved_hash = configuration_fingerprint(&control.saved);
}

static bool persist_configuration(const HeaterSettings *heaters, bool new_sound, bool new_data,
                                  const ThermalModel *new_models, const ProgramBank *bank)
{
    control_refresh();
    if (!settings_configuration_valid(heaters, new_models, bank, false)) return false;
    /* LCD edits of a RAM experiment remain in RAM. Legacy serial writes are
     * rejected separately, since old clients promise that an OK means flash. */
    if (control.ram) return true;
    uint32_t hash = settings_fingerprint(heaters, new_sound, new_data, new_models, bank);
    if (hash != control.saved_hash || bank->selected != control.saved.programs.selected) {
        if (!settings_save_programs(heaters, new_sound, new_data, new_models, bank)) return false;
    }
    remember_saved(heaters, new_sound, new_data, new_models, bank);
    return true;
}

static void apply_configuration(const ControllerConfiguration *c, bool ram)
{
    stop();
    for (unsigned i = 0; i < HEATER_COUNT; ++i) {
        if (memcmp(&models[i], &c->models[i], sizeof models[i]))
            memset(&model_states[i], 0, sizeof model_states[i]);
        else model_control_reset(&model_states[i]); /* Preserve stored-heat estimate. */
    }
    memcpy(settings, c->heaters, sizeof settings);
    memcpy(models, c->models, sizeof models);
    program_bank = c->programs;
    sound = c->sound;
    data_output = c->data_output;
    if (!sound) cancel_beep();
    program_stage = program_hold_ms = 0;
    program_previous_band = completed = false;
    elapsed_ms = 0;
    memset(expired, 0, sizeof expired);
    control.ram = ram;
    control.stop_reason = STOP_NONE;
    control.armed_token = 0;
    screen = HOME; selection = 0;
    telemetry_header = true;
    control_refresh();
}

static void control_tick(uint32_t now)
{
    if (!control.initialized) return;
    if (control.draft_open && now - control.draft_ms >= 120000) control.draft_open = false;
    if (running && control.mode == 1 && now - control.renewed_ms >= control.lease_ms) {
        stop();
        completed = false;
        control.stop_reason = STOP_LINK;
        beep(STOP_BEEP_MS);
    }
}

static bool control_command_known(const char *op)
{
    static const char *const names[] = {
        "INFO", "CSTATE", "STATUS", "DIAG", "CBEGIN", "CSET", "CMODEL", "CPROG",
        "CCHECK", "CAPPLY", "CCOMMIT", "CABORT", "CSAVE", "CRESTORE", "SELECT",
        "ARM", "START", "STOP", "PING", "CSTEP", "PGET", "SGET"
    };
    for (unsigned i = 0; i < sizeof names / sizeof *names; ++i)
        if (!strcmp(op, names[i])) return true;
    return false;
}

static void control_ok(unsigned id)
{
    reply_length = (unsigned)snprintf(command_reply, sizeof command_reply, "HT1 OK %u\r\n", id);
}

static bool control_number(const char **cursor, unsigned *value)
{
    return command_number(cursor, UINT_MAX, value);
}

static bool parse_heating_program(const char **cursor, unsigned count, unsigned *slot,
                                  HeatingProgram *p)
{
    unsigned value;
    memset(p, 0, sizeof *p);
    memcpy(p->tuning.value, tuning_values(NULL), sizeof p->tuning.value);
    if (!command_number(cursor, count, slot) || !*slot || !command_name(cursor, p->name)
            || !command_number(cursor, HEATER_COUNT, &value) || !value) return false;
    p->channel = value;
    if (!command_number(cursor, MAX_PWM_PERIOD_S, &value) || !value) return false;
    p->pwm_period_s = value;
    if (!command_number(cursor, PROGRAM_STEPS, &value) || !value) return false;
    p->step_count = value;
    for (unsigned i = T_HEATER_TIME; i < TUNING_PARAMETERS; ++i) {
        if (!command_number(cursor, 3600, &value)) return false;
        p->tuning.value[i] = value;
    }
    return !**cursor && tuning_valid(&p->tuning);
}

static bool draft_ready(unsigned id, unsigned token)
{
    if (!control.draft_open || token != control.draft_token) { command_error(id, "TOKEN"); return false; }
    if (control.draft_revision != control.revision) { command_error(id, "STALE"); return false; }
    unsigned required = (1U << (3 + control.draft.programs.count)) - 1;
    for (unsigned i = 0; i < control.draft.programs.used_steps; ++i)
        if (!(control.draft_steps[i/32] & (1U << (i%32)))) {
            command_error(id, "INCOMPLETE"); return false;
        }
    if (control.draft_mask != required) { command_error(id, "INCOMPLETE"); return false; }
    if (!settings_configuration_valid(control.draft.heaters, control.draft.models, &control.draft.programs, true)) {
        command_error(id, "RANGE"); return false;
    }
    return true;
}

static bool expected_configuration(unsigned id, unsigned revision, unsigned hash)
{
    if (revision != control.revision || hash != control.hash) {
        command_error(id, "STALE"); return false;
    }
    return true;
}

static void control_status(unsigned id, uint32_t now)
{
    const HeatingProgram *p = selected_program();
    unsigned phase = fault != NO_FAULT || !lcd_ok ? 5 : completed ? 4 : !running ? 0 : 1;
    uint32_t remaining = UINT32_MAX;
    if (p) {
        unsigned minutes = program_step(&program_bank, p, program_stage)->minutes;
        if (minutes) {
            uint32_t total = minutes * 60000UL;
            remaining = program_hold_ms < total ? total - program_hold_ms : 0;
        }
        if (running && phase != 5) phase = program_previous_band ? 2 : program_hold_ms ? 3 : 1;
    } else if (running && phase != 5) {
        bool band = true;
        for (unsigned i = 0; i < HEATER_COUNT; ++i) {
            HeaterSettings h = active_config(i);
            int error = temperature[i] - h.degrees * 4;
            if (h.enabled && (error < -PROGRAM_BAND_QUARTERS || error > PROGRAM_BAND_QUARTERS)) band = false;
        }
        if (band) phase = 2;
    }
    uint32_t spent = now - control.renewed_ms;
    unsigned lease_left = running && control.mode == 1 && spent < control.lease_ms ? control.lease_ms - spent : 0;
    reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
        "HT1 STATE %u %u %lu %lu %lu %lu %u %u %u %u %lu %lu %u %u %u %u\r\n",
        id, running, (unsigned long)control.run_sequence, (unsigned long)control.run_session,
        (unsigned long)control.last_session, (unsigned long)control.mode, lease_left,
        program_bank.selected, p ? program_stage + 1 : 0, phase,
        (unsigned long)(p ? program_hold_ms : 0), (unsigned long)remaining,
        (unsigned)fault, fault == NO_FAULT || fault_channel >= HEATER_COUNT ? 0 : fault_channel + 1,
        lcd_ok, control.stop_reason);
}

static void control_command(const char *op, unsigned id, const char *cursor)
{
    uint32_t now = HAL_GetTick();
    control_tick(now);
    if (!strcmp(op, "INFO")) {
        if (*cursor) { command_error(id, "FORMAT"); return; }
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 CAPS %u %u %u %u %u %u %u %u %u %u 192 160 1000 10000 255 1024 130 26 10\r\n",
            id, CONTROL_PROTOCOL, CONFIGURATION_SCHEMA, MIN_TARGET, MAX_TARGET, TRIP_C,
            HEATER_COUNT, PROGRAM_COUNT, PROGRAM_STEPS, PROGRAM_NAME);
        return;
    }
    if (!strcmp(op, "PGET")) {
        unsigned slot;
        if (!command_number(&cursor, program_bank.count, &slot) || *cursor) { command_error(id, "RANGE"); return; }
        if (!slot) reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 PBANK %u %u %u\r\n", id, program_bank.count, program_bank.selected);
        else {
            const HeatingProgram *p = &program_bank.items[slot-1];
            const uint16_t *v = tuning_values(&p->tuning);
            reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
                "HT1 PROGRAM %u %u %s %u %u %u %u %u %u\r\n", id, slot, p->name, p->channel,
                p->pwm_period_s, p->step_count, v[T_HEATER_TIME], v[T_INTEGRAL_TIME], v[T_COAST_QUARTERS]);
        }
        return;
    }
    if (!strcmp(op, "SGET")) {
        unsigned slot, index;
        if (!command_number(&cursor, program_bank.count, &slot) || !slot
                || !command_number(&cursor, program_bank.items[slot-1].step_count, &index) || !index || *cursor) {
            command_error(id, "RANGE"); return;
        }
        const ProgramStep *step = program_step(&program_bank, &program_bank.items[slot-1], index-1);
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 STEP %u %u %u %u %u %u %u %u %u\r\n", id, slot, index, step->degrees, step->minutes,
            step->max_power_pct, step->ramp_cutoff_delta_c, step->approach_power_pct, step->trip_c);
        return;
    }
    if (!strcmp(op, "CSTATE")) {
        if (*cursor) { command_error(id, "FORMAT"); return; }
        unsigned dirty = control.hash != control.saved_hash || program_bank.selected != control.saved.programs.selected;
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 CONFIGSTATE %u %lu %lu %lu %u %u %lu %lu\r\n", id,
            (unsigned long)control.revision, (unsigned long)control.hash, (unsigned long)control.saved_hash,
            dirty, control.ram, (unsigned long)(control.draft_open ? control.draft_token : 0),
            (unsigned long)(control.draft_open ? control.draft_mask : 0));
        return;
    }
    if (!strcmp(op, "STATUS")) {
        if (*cursor) { command_error(id, "FORMAT"); return; }
        control_status(id, now); return;
    }
    if (!strcmp(op, "DIAG")) {
        unsigned channel_number;
        if (!command_number(&cursor, HEATER_COUNT, &channel_number) || !channel_number || *cursor) {
            command_error(id, "RANGE"); return;
        }
        unsigned i = channel_number - 1;
        HeaterSettings h = active_config(i);
        ModelState *m = &model_states[i];
        reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
            "HT1 DIAG %u %u %d %d %d %d %ld %u %u %u %u %u %lu\r\n", id, channel_number,
            temperature[i], m->initialized ? (int)(m->feedback_disk * 4) : -1,
            m->initialized ? (int)(m->heater * 4) : -1, m->initialized ? m->peak_quarters : -1,
            (long)temperature_rate[i], h.degrees * 4,
            running && h.enabled ? m->power_permille : 0, energized[i], models[i].enabled,
            m->reliable, (unsigned long)models[i].tag);
        return;
    }
    if (!strcmp(op, "STOP")) {
        if (*cursor) { command_error(id, "FORMAT"); return; }
        stop(); completed = false; control.stop_reason = STOP_REMOTE;
        control_ok(id); return;
    }
    if (!strcmp(op, "PING")) {
        unsigned session;
        if (!control_number(&cursor, &session) || *cursor) { command_error(id, "FORMAT"); return; }
        if (!running || control.mode != 1 || session != control.run_session) { command_error(id, "SESSION"); return; }
        control.renewed_ms = now;
        control_ok(id); return;
    }
    if (!strcmp(op, "START")) {
        unsigned token, session, mode, lease;
        if (!control_number(&cursor, &token) || !token || !control_number(&cursor, &session) || !session
                || !command_number(&cursor, 1, &mode) || !command_number(&cursor, 10000, &lease) || *cursor
                || (!mode && lease) || (mode && lease < 1000)) { command_error(id, "RANGE"); return; }
        /* Retransmission never restarts or renews a finished/stopped session. */
        if (session == control.last_session) {
            if (token == control.last_start_token && mode == control.last_mode && lease == control.last_lease)
                control_ok(id);
            else command_error(id, "SESSION");
            return;
        }
        if (session < control.last_session) { command_error(id, "STALE"); return; }
        if (running) { command_error(id, "BUSY"); return; }
        if (!lcd_ok || fault != NO_FAULT || token != control.armed_token
                || control.armed_revision != control.revision || control.armed_hash != control.hash) {
            command_error(id, "STATE"); return;
        }
        control.armed_token = 0;
        start();
        if (!running) { command_error(id, "STATE"); return; }
        control.last_start_token = token; control.last_session = session;
        control.last_mode = mode; control.last_lease = lease;
        control.run_session = session; control.mode = mode;
        control.lease_ms = lease; control.renewed_ms = now;
        control_ok(id); return;
    }
    if (running) { command_error(id, "BUSY"); return; }
    if (!lcd_ok || fault != NO_FAULT) { command_error(id, "STATE"); return; }
    if (!strcmp(op, "CBEGIN")) {
        unsigned token, schema, count, revision;
        if (!control_number(&cursor, &token) || !token || !command_number(&cursor, CONFIGURATION_SCHEMA, &schema)
                || schema != CONFIGURATION_SCHEMA || !command_number(&cursor, PROGRAM_COUNT, &count)
                || !control_number(&cursor, &revision) || *cursor) { command_error(id, "RANGE"); return; }
        if (revision != control.revision) { command_error(id, "STALE"); return; }
        memset(&control.draft, 0, sizeof control.draft);
        control.draft.programs.count = count;
        control.draft_token = token; control.draft_revision = revision;
        memset(control.draft_steps, 0, sizeof control.draft_steps);
        control.draft_mask = 0; control.draft_open = true; control.draft_ms = now;
        control_ok(id); return;
    }
    if (!strcmp(op, "CSAVE") || !strcmp(op, "CRESTORE") || !strcmp(op, "ARM")) {
        unsigned revision, hash;
        if (!control_number(&cursor, &revision) || !control_number(&cursor, &hash) || *cursor) {
            command_error(id, "FORMAT"); return;
        }
        if (!expected_configuration(id, revision, hash)) return;
        if (!strcmp(op, "CRESTORE")) {
            apply_configuration(&control.saved, false);
            control.draft_open = false;
        } else if (!strcmp(op, "CSAVE")) {
            if (!settings_configuration_valid(settings, models, &program_bank, true)) {
                command_error(id, "RANGE"); return;
            }
            if ((control.hash != control.saved_hash || program_bank.selected != control.saved.programs.selected)
                    && !settings_save_programs(settings, sound, data_output, models, &program_bank)) {
                trip(FLASH_FAULT, HEATER_COUNT); command_error(id, "FLASH"); return;
            }
            remember_saved(settings, sound, data_output, models, &program_bank);
            control.ram = false;
        } else {
            bool enabled = false;
            const HeatingProgram *p = selected_program();
            if (p && !program_model_valid(p)) { command_error(id, "RANGE"); return; }
            for (unsigned i = 0; i < HEATER_COUNT; ++i) enabled |= active_config(i).enabled != 0;
            if (!enabled) { command_error(id, "STATE"); return; }
            if (!control.armed_token || control.arm_request != id) {
                if (++control.arm_counter == 0) ++control.arm_counter;
                control.armed_token = control.arm_counter;
            }
            control.arm_request = id; control.armed_revision = revision; control.armed_hash = hash;
            reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
                "HT1 ARMED %u %lu %lu %lu %lu\r\n", id, (unsigned long)control.armed_token,
                (unsigned long)control.revision, (unsigned long)control.hash, (unsigned long)control.last_session);
            return;
        }
        control_ok(id); return;
    }
    if (!strcmp(op, "SELECT")) {
        unsigned slot, revision, hash;
        if (!command_number(&cursor, program_bank.count, &slot) || !control_number(&cursor, &revision)
                || !control_number(&cursor, &hash) || *cursor) { command_error(id, "RANGE"); return; }
        if (!expected_configuration(id, revision, hash)) return;
        if (slot && !program_model_valid(&program_bank.items[slot - 1])) { command_error(id, "RANGE"); return; }
        if (slot != program_bank.selected) {
            program_bank.selected = slot; control.ram = true;
            program_stage = program_hold_ms = 0; completed = program_previous_band = false;
            elapsed_ms = 0; memset(expired, 0, sizeof expired);
            screen = HOME; selection = 0;
            control_refresh();
        }
        control_ok(id); return;
    }
    unsigned token;
    if (!control_number(&cursor, &token) || !token) { command_error(id, "RANGE"); return; }
    if (!control.draft_open || token != control.draft_token) { command_error(id, "TOKEN"); return; }
    control.draft_ms = now;
    if (!strcmp(op, "CABORT")) {
        if (*cursor) { command_error(id, "FORMAT"); return; }
        control.draft_open = false; control_ok(id); return;
    }
    if (control.draft_revision != control.revision) { command_error(id, "STALE"); return; }
    if (!strcmp(op, "CSET")) {
        HeaterSettings candidate[HEATER_COUNT]; bool new_sound, new_data;
        if (!command_settings(&cursor, candidate, &new_sound, &new_data, true)) { command_error(id, "RANGE"); return; }
        memcpy(control.draft.heaters, candidate, sizeof candidate);
        control.draft.sound = new_sound; control.draft.data_output = new_data;
        control.draft_mask |= 1;
    } else if (!strcmp(op, "CMODEL")) {
        unsigned channel_number, value;
        ThermalModel m = {0};
        if (!command_number(&cursor, HEATER_COUNT, &channel_number) || !channel_number
                || !command_number(&cursor, 1, &value)) { command_error(id, "RANGE"); return; }
        m.enabled = value;
        if (!control_number(&cursor, &value)) { command_error(id, "RANGE"); return; }
        m.tag = value;
        for (unsigned i = 0; i < MODEL_PARAMETERS; ++i) {
            if (!control_number(&cursor, &value)) { command_error(id, "RANGE"); return; }
            m.value[i] = value;
        }
        if (*cursor || !model_valid(&m)) { command_error(id, "RANGE"); return; }
        control.draft.models[channel_number - 1] = m;
        control.draft_mask |= 1U << channel_number;
    } else if (!strcmp(op, "CPROG")) {
        unsigned slot; HeatingProgram p;
        if (!parse_heating_program(&cursor, control.draft.programs.count, &slot, &p)) {
            command_error(id, "RANGE"); return;
        }
        if (!program_allocate(&control.draft.programs, slot-1, &p)) { command_error(id, "MEMORY"); return; }
        control.draft_mask |= 1U << (slot + 2);
    } else if (!strcmp(op, "CSTEP")) {
        unsigned slot, index, value;
        if (!command_number(&cursor, control.draft.programs.count, &slot) || !slot
                || !(control.draft_mask & (1U << (slot+2)))
                || !command_number(&cursor, control.draft.programs.items[slot-1].step_count, &index) || !index) {
            command_error(id, "RANGE"); return;
        }
        ProgramStep step;
        uint16_t *fields[] = {&step.degrees, &step.minutes, &step.max_power_pct,
                             &step.ramp_cutoff_delta_c, &step.approach_power_pct, &step.trip_c};
        for (unsigned i = 0; i < sizeof fields / sizeof fields[0]; ++i) {
            if (!command_number(&cursor, 65535, &value)) { command_error(id, "RANGE"); return; }
            *fields[i] = value;
        }
        const HeatingProgram *p = &control.draft.programs.items[slot-1];
        if (*cursor || step.degrees < MIN_TARGET || step.degrees > MAX_TARGET || step.degrees >= step.trip_c || step.trip_c > TRIP_C || step.minutes > MAX_MINUTES
                || (!step.minutes && index < p->step_count) || !step.max_power_pct || step.max_power_pct > 100
                || step.ramp_cutoff_delta_c > 200 || step.approach_power_pct > step.max_power_pct) {
            command_error(id, "RANGE"); return;
        }
        unsigned position = p->first_step + index-1;
        control.draft.programs.steps[position] = step;
        control.draft_steps[position/32] |= 1U << (position%32);
    } else if (!strcmp(op, "CCHECK") || !strcmp(op, "CAPPLY") || !strcmp(op, "CCOMMIT")) {
        unsigned hash = 0;
        if (strcmp(op, "CCHECK") && !control_number(&cursor, &hash)) { command_error(id, "FORMAT"); return; }
        if (*cursor) { command_error(id, "FORMAT"); return; }
        if (!draft_ready(id, token)) return;
        uint32_t expected = configuration_fingerprint(&control.draft);
        if (!strcmp(op, "CCHECK")) {
            reply_length = (unsigned)snprintf(command_reply, sizeof command_reply,
                "HT1 DRAFT %u %lu %lu %lu\r\n", id, (unsigned long)token,
                (unsigned long)expected, (unsigned long)control.draft_mask);
            return;
        }
        if (hash != expected) { command_error(id, "HASH"); return; }
        bool persistent = !strcmp(op, "CCOMMIT");
        if (persistent) {
            if ((expected != control.saved_hash || control.saved.programs.selected != control.draft.programs.selected)
                    && !settings_save_programs(control.draft.heaters, control.draft.sound, control.draft.data_output,
                                              control.draft.models, &control.draft.programs)) {
                trip(FLASH_FAULT, HEATER_COUNT); command_error(id, "FLASH"); return;
            }
            remember_saved(control.draft.heaters, control.draft.sound, control.draft.data_output,
                           control.draft.models, &control.draft.programs);
        }
        apply_configuration(&control.draft, !persistent);
        control.draft_revision = control.revision; /* Supports APPLY -> COMMIT and lost-ACK retry. */
    } else { command_error(id, "FORMAT"); return; }
    control_ok(id);
}
