# GUI–STM32 control interface: HT1 v5, configuration schema 5

*Читать на русском: [CONTROL_INTERFACE_ru.md](CONTROL_INTERFACE_ru.md)*

The current schema replaces flash records v1–v8 and command schemas 1/2. After updating from an unsupported format, the heater outputs remain off and the working configuration must be uploaded again from the GUI.

## Communication and capabilities

USART 115200 baud, 8N1. Each message contains an ASCII body `HT1 COMMAND id ...` followed by a space, decimal CRC16/Modbus of the body, and CRLF. IDs range from 0 to 65535. The complete input line is shorter than 192 bytes. The response buffer is 160 bytes. Replies are matched by ID, with CSV messages potentially interleaved. One request is outstanding at a time. STOP interrupts a waiting request and has priority over normal transmission. Configuration-changing commands are never automatically retried after a disconnect.

Data output Off disables CSV while commands and link monitoring remain available. Loss of USB leaves an autonomous mode=0 session running. Connecting, reading, selecting and writing configurations leave heating stopped until an explicit start command.

CRC and CRLF are omitted from the following examples.

```text
HT1 INFO id
HT1 CAPS id protocol schema min_c max_c trip_c channels programs steps name_len rx_limit tx_limit lease_min_ms lease_max_ms features config_capacity config_base_bytes program_bytes step_bytes
```

Current values: `5 5 50 250 300 2 24 86 12 192 160 1000 10000 255 1024 130 26 10`.

Feature bits: 1 state, 2 diagnostics, 4 atomic configuration, 8 RAM, 16 control, 32 link monitoring, 64 control tuning, 128 compact program library and stages. programs=24 and steps=86 are mathematical maxima for the available capacity. All configurations fitting within the shared 1024-byte budget are permitted.

```text
HT1 CSTATE id
HT1 CONFIGSTATE id revision active_hash saved_hash dirty ram token received_mask
```

revision changes when the configuration or selection changes, starting at 1 after reset. active_hash/saved_hash are the IEEE CRC32 of the complete configuration, with the selection field set to zero for hashing. dirty also accounts for differences in the saved selection. The active RAM configuration and the upload draft are distinct objects.

## Atomic upload

```text
HT1 CBEGIN id token 3 program_count expected_revision
HT1 CSET id token h1_enable h1_minutes h1_target h1_lead h1_pwm h2_enable h2_minutes h2_target h2_lead h2_pwm sound data_output
HT1 CMODEL id token channel enabled tag p0 p1 p2 p3 p4 p5 p6 p7 p8 p9
HT1 CPROG id token slot name channel pwm_period_s step_count heater_response_s integral_time_s coast_quarters
HT1 CSTEP id token slot step target_c hold_min max_power_pct ramp_cutoff_delta_c approach_power_pct trip_c
HT1 CCHECK id token
HT1 DRAFT id token hash received_mask
HT1 CAPPLY id token expected_hash
HT1 CCOMMIT id token expected_hash
HT1 CABORT id token
```

slot and step start at 1. Each name is unique ASCII matching `[A-Za-z0-9_-]{1,12}`. CSET, both CMODEL commands (zero for an empty channel), every program header and every stage are required. CSTEP follows its program header. Program and stage order is unrestricted. Repeating CPROG retains stages already received. Changing step_count requires a new transaction. The pool allocates only populated programs and stages. In received_mask, bit 0 is CSET, bits 1/2 are the models, and bit(slot+2) is the program header. An internal bitmap checks completeness of every stage.

The RAM draft expires after 120 seconds of inactivity. The active configuration remains unchanged until CAPPLY/CCOMMIT. CPROG returns MEMORY if capacity is exceeded. CCHECK validates the entire configuration, model ranges and stage completeness. CAPPLY applies the full configuration in RAM. CCOMMIT writes one flash page and applies the validated configuration. Format, size and CRC are checked before writing. An active heating session returns BUSY, and an LCD fault or active alarm returns STATE. CABORT cancels only an unfinished draft. After a lost acknowledgement of a final command, the client reads CSTATE. CABORT leaves an already applied configuration in place.

### Stage and program fields

Stage fields: target_c=50–250 °C, hold_min=0–999 (0 is indefinite and allowed only in the final stage), max_power_pct=1–100, ramp_cutoff_delta_c=0–200 °C, approach_power_pct=0..max_power_pct. A zero ramp delta disables the separate temperature threshold. The threshold equals the target minus the delta. With a nonzero delta, the controller requests the fixed ramp power below that threshold (continuous heating at 100%), then starts nominal-duty PWM at the threshold using approach_power_pct, adjusted by the integral correction when enabled. At the target heating switches off and resumes 2 °C below target. Explicit stages use measured temperature and a wall-clock PWM period; delta=0 uses model-based control and the coast allowance. Ramp resumes 2 °C below the threshold, including during reheating. approach_power_pct=0 completely disables heating after the threshold until cooling below that hysteresis band. A large delta may prevent the target from being reached. The explicit duty is programmed directly; model-based mode uses 250 ms power packets.

Program fields: channel=1/2, pwm_period_s=1–10, heater_response_s=5–120 (default 15, inner controller response time), integral_time_s=0–3600 (default 300; 0 disables and resets correction), coast_quarters=0–40 quarter degrees Celsius (default 8, called coast_allowance_c in °C in TOML/GUI). The physical model is shared by all programs on a channel. Library validation requires enabled valid models for the channels in use. Manual uses the original settings. Changing stages resets the controller while retaining the stored-heat estimate. The active stage trip_c is an absolute measured-temperature limit, greater than its target and at most 300 °C (default 300). LCD/sensor checks and STOP remain active.

For a nonzero cutoff delta, `integral_time_s` (0–3600 s, default 300) also adjusts
the approach power. In the approach phase, fresh measurements within ±5 °C of the
target accumulate: a 1 °C error sustained for this time changes the duty by one
percentage point (not by one percent of the previous power). The correction is
clamped to ±10 points and the total power to the range 0 through ramp power;
beyond these limits the integrator does not accumulate. A single measurement is
not integrated more than once, and gaps longer than one second are not counted.
Resetting the model estimator neither clears this correction nor breaks the PWM
window. The correction resets on stop, fault and stage change and is kept during
reheating within the same stage. Zero approach power remains off. Integral
adjustments retain the PWM window phase. `heater_response_s` and `coast_quarters`
apply only to zero-delta model mode.

## Reading, selecting and saving

```text
HT1 PGET id 0
HT1 PBANK id count selected
HT1 PGET id slot
HT1 PROGRAM id slot name channel pwm_period_s step_count heater_response_s integral_time_s coast_quarters
HT1 SGET id slot step
HT1 STEP id slot step target_c hold_min max_power_pct ramp_cutoff_delta_c approach_power_pct trip_c
```

GET2 reads the standard settings of both channels and MGET reads the models in their existing format. For a consistent snapshot, read CSTATE before and after the entire configuration and compare the revision/hash. Read again if they differ. Reads are allowed during heating. PBEGIN/PSET/PCOMMIT and TGET/CTUNE were removed from the program protocol.

```text
HT1 SELECT id slot expected_revision expected_hash
HT1 CSAVE id expected_revision expected_hash
HT1 CRESTORE id expected_revision expected_hash
```

SELECT selects a slot (0=Manual) without starting heating, CSAVE persists the active configuration, and CRESTORE restores the saved configuration. They require a stopped session, a working LCD and valid state. An identical saved configuration skips flash erase. LCD changes to a RAM configuration likewise remain in RAM. Legacy SET/MSET are available for standard settings, with a RAM error returned in RAM mode to prevent an unintended flash write.

## Flash v11 and CRC32

Two 1024-byte pages at 0x0800F800 / 0x0800FC00 are alternated. The other page retains the previous committed record as recovery from an interrupted save. Flash v9 is read with trip_c = 300 °C for every stage; v10 copies the former program trip_c into each stage. Versions prior to v9 require reloading the configuration.

| Halfwords | Contents |
|---|---|
| 0, 1 | Version 11, sequence |
| 2 | Actual record length in halfwords including CRC16/commit |
| 3, 4 | sound, data_output |
| 5, 6 | Program count, selected program |
| 7..16 | Five halfwords of settings per channel |
| 17..62 | 23 halfwords of model per channel: enabled, tag low/high, p0..p9 low/high |
| From 63 | Programs: seven halfwords for name (14 bytes including null), channel, pwm, step_count, heater_response_s, integral_time_s, coast_quarters, then five halfwords per stage (low byte of first word is target, high byte is 300 - trip_c) |
| Penultimate, last | CRC16 over the record preceding CRC16; commit 0x4854, written last |

Full configuration size in bytes is **130 + 26 × program count + 10 × total stage count**. This includes both models, settings, header and integrity fields. IEEE CRC32 (zlib.crc32) is calculated over halfwords 2..length-3 inclusive in little-endian order. Word 6 is set to zero. The calculation is independent of UUIDs and uses the fixed format. An empty configuration with defaults (minutes=10, target=100, both channels Off, PWM=2, sound=1, data_output=0) has CRC32 **964036268**.

The RAM pool is static, without malloc. Separate copies of the active configuration, saved snapshot and draft fit in STM32 RAM. The same library capacity is enforced by the PC and the firmware, independently of JSON/TOML file size.

## Runtime state and diagnostics

```text
HT1 STATUS id
HT1 STATE id running run_sequence run_session last_session mode lease_left_ms selected stage phase hold_ms remaining_ms fault fault_channel lcd_ok stop_reason
```

- `run_sequence` increments on every accepted start, including local starts.
- `run_session` is the current/last remote session ID, or 0 for a local start.
- `last_session` is the last accepted remote ID. The next must be greater.
- `mode` is 0 for autonomous operation and 1 for link-monitored operation. It becomes 0 after stopping.
- `selected` is 0 for Manual or the selected slot. `stage` is the one-based program stage, or 0 for Manual.
- `phase` is 0 stopped, 1 approaching target, 2 in the holding band, 3 hold paused, 4 completed, or 5 fault (including LCD).
- `hold_ms` is accumulated holding time, excluding warm-up and pauses.
- `remaining_ms=4294967295` indicates an indefinite final stage or Manual.
- `fault` uses 0..6: 0 none, 1 sensor, 2 overtemperature, 3 flash save, 4 invalid model/setpoint, 5 LCD, 6 watchdog. `fault_channel` is 0/1/2.
- `stop_reason` is 0 none, 1 local stop, 2 remote stop, 3 completion, 4 fault, or 5 link timeout.

```text
HT1 DIAG id channel
HT1 DIAG id channel raw_q feedback_q heater_q coast_peak_q rate_q1000 target_q power_permille output model_enabled model_ready model_tag
```

Temperatures use quarter degrees Celsius. `rate_q1000` is the rate in quarter degrees Celsius per second ×1000. Feedback is the filtered controller measurement, heater is the hidden heater-temperature estimate and coast_peak is the model's predicted peak with no power. For an uninitialized estimator, these three fields are -1. A negative raw value indicates a read fault: -1 SPI error, -2 Bad frame, -3 TC open, -4 Zero reading, and -5 not yet sampled. `power_permille` is the requested 0..1000 power fraction rather than measured power. It is 0 when stopped or the channel is disabled. `output` is a 0/1 command. Readiness of the estimator is separate from raw-data protection.

STATUS/DIAG/CSTATE/INFO and legacy reads are allowed during heating and faults and with Data output Off. Send requests sequentially, for example STATUS and diagnostics at 2 Hz, to avoid saturating the UART. The CSV remains at 16 fields and skips measurements when TX is busy. HT1 does not currently emit unsolicited events.

## Selection, Arm, Start, Stop and link monitoring

```text
HT1 ARM id expected_revision expected_hash
HT1 ARMED id arm_token revision active_hash last_session
HT1 START id arm_token session mode lease_ms
HT1 STOP id
HT1 PING id session
```

ARM explicitly prepares a start with the session stopped, LCD working and no active fault. It is bound to revision/hash. Changing configuration or selection, applying a configuration or starting locally invalidates the ticket. Manual requires at least one enabled channel. Repeating ARM with the same ID while the ticket is valid returns the same ticket. ARM leaves the outputs off.

START checks the ticket, selected program/settings, LCD state and raw sensor readings. `session` is a nonzero uint32 greater than the last accepted last_session. A successful start consumes the ticket. An exact repeat of the latest START returns OK **without restarting, resetting timers or resuming a stopped, faulted or timed-out session**. Different parameters with the same session return SESSION, and an older session returns STALE. This enables a retry of the latest START only when its acknowledgement was lost during the current device uptime.

After device reset there is no ARM ticket, RAM changes are lost, last_session/run_sequence begin at 0, and heating is off. The client reads the state again after reconnection or reset. A new start requires explicit user action. The protocol is not an authentication mechanism for UART senders.

The two modes are chosen with explicit START parameters.

| mode / lease_ms | Behavior |
|---|---|
| 0 / 0 | Autonomous run. Closing the GUI, absence of CSV and USB disconnect leave heating running |
| 1 / 1000..10000 | Link-monitored run. PING for this session extends the interval, for example 5000 ms |

Other requests, including STATUS, leave the mode=1 lease unchanged. Expiry switches both outputs off. The session remains stopped, the LCD shows `Link timeout`, CSV fault remains 0 and running becomes 0, and STATUS reports stop_reason=5. This is a normal stop reason. PING for a stopped or different session returns SESSION. Data output Off leaves PING available. Starting from the panel always uses mode=0 and requires no USB or PING.

STOP is accepted in any state, including an LCD or sensor fault, once format and CRC checks pass. It switches both outputs off and cancels the ticket and link monitoring. The fault stays latched until acknowledgement on the panel. Repetition is safe. Uploading, reading, applying, saving and selecting require a separate start command to begin heating.

## Errors

CRC/FORMAT/RANGE/BUSY/STATE/FLASH indicate an invalid frame or parameters, active heating, invalid state or flash error. TOKEN means no matching draft, INCOMPLETE a missing object or stage, STALE a changed revision/hash, HASH a CRC32 mismatch, MEMORY exceeded capacity, SESSION an invalid session, and RAM a legacy write prohibited in RAM mode. STOP remains available during faults.

Each stage has its own `trip_c` emergency cutoff of the selected channel in °C. It defaults to 300 and must exceed that stage target, with a maximum of 300. The GUI stage table exposes this value; uploads, readback and flash retain it. A watchdog restart displays `Watchdog reset`.
