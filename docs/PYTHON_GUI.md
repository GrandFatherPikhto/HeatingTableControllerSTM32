# Oven control, heating programs and CSV recording

*Читать на русском: [PYTHON_GUI_ru.md](PYTHON_GUI_ru.md)*

Run all Python commands **from the `scripts/` directory** using Python 3.10 or later. The virtual environment, dependencies, source files, caches and results are local to this directory. Dependencies are specified in [pyproject.toml](../scripts/pyproject.toml). The gui and model extras install the desktop application and thermal modeling tools.

Linux / macOS:

```sh
# From the repository root:
cd scripts
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[gui,model]"
```

Windows (PowerShell):

```powershell
cd scripts
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,model]"
.\.venv\Scripts\python.exe -m gui
```

All subsequent examples assume scripts/ is the current directory. requirements.txt, requirements-gui.txt and requirements-model.txt also use this directory. On Windows, substitute `.\.venv\Scripts\python.exe` for `.venv/bin/python` in the remaining commands. Ordinary CSV recording and JSON profiles work without tomlkit, which is required for TOML.

## Uploading a complete profile without GUI

For a command-line setup that only uploads profiles, the base package is sufficient. Install it from scripts/ in the virtual environment with `python -m pip install -e .` (the interpreter should be the one in .venv).

```sh
.venv/bin/python upload_profile.py profiles/aluminium-disk-447g-programs.toml
# Or use the installed command:
.venv/bin/heating-upload profiles/aluminium-disk-447g-programs.toml --port /dev/ttyACM0
```

Windows (PowerShell):

```powershell
.\.venv\Scripts\python.exe upload_profile.py profiles/aluminium-disk-447g-programs.toml --port COM3
```

The profile must contain both H1 and H2 channel definitions. Upload always replaces the complete configuration, including both models and the program library. An omitted model is cleared, and a missing or empty programs section stores an empty library. The uploader checks the profile, uses HT1 v5 CBEGIN…CCOMMIT just like the GUI, and verifies the active and saved hashes and the readback configuration. Heating remains off.

The serial port and baud can be specified with --port/--baud; otherwise the uploader uses gui.port/gui.baud from the profile or automatic port detection and 115200 baud. For telemetry capture, calibration, profile inspection or legacy partial-setting transfers, use the auxiliary read_telemetry.py tool described below.

## Graphical user interface (GUI)

The GUI provides a program and physical-model editor, start/stop controls, plotting and telemetry recording. It requires PyQt6 and pyqtgraph.

```sh
.venv/bin/python -m pip install -e ".[gui]"
.venv/bin/python -m gui --profile profiles/oven-template.toml
# Alternatively, after installing the package:
.venv/bin/heating-gui --profile profiles/oven-template.toml
```

Without --profile it opens profiles/oven.toml if available, or the default settings.

For the current aluminium-disk hot plate, open the working configuration:

```sh
.venv/bin/python -m gui --profile profiles/aluminium-disk-447g-programs.toml
```

Use matching GUI and firmware versions **HT1 v5 / schema 5 / flash v11**. Flash v9 migrates with trip_c = 300 °C and v10 copies the program threshold to every stage. Earlier records require a fresh upload. After flashing an incompatible version, upload the working TOML again. To flash from scripts/:

```sh
pio run -d ../firmware -e bluepill_f103c8 -t upload
```

Click Connect (`Подключиться`), wait for the configuration to be read, select the 80 °C program on the left, verify the stage row and click Start selected (`Запустить выбранную`). If the configurations differ, the GUI automatically uploads the working set to RAM. To persist the program library, use Save all profiles to flash (`Сохранить все профили во flash`) before starting. Saving the TOML file and starting are separate actions.

The solid curves show measured h1_temp_c/h2_temp_c. Dashed curves in the channel colors show the actual target histories h1_target_c/h2_target_c. The gray dashed curve is the plan of the selected program or heating_points when no program is selected. The dotted line marks the upper display limit. The status bar shows the port, sample count, receive rate, measured temperature, target (for example 245.50 °C → 250 °C), output states and firmware fault codes (sensor, overtemperature, flash, profile, LCD, watchdog). An empty h2_temp_c denotes a sensor fault and H2 is absent from the graph, with a sensor error in the status bar. An uptime_ms reset is marked by a vertical reset line.

Live power and diagnostics in the status bar are read with DIAG for the channel of the program running on the device (the slot from STATUS), not the program selected in the editor. In Manual mode, the enabled channels of the active set are polled: a single enabled channel is used, both enabled channels are polled in turn, and both disabled channels are also polled in turn. The displayed power is labelled H1/H2. Without a valid device snapshot, or after a slot, channel, set or connection change, stale diagnostics are hidden until a fresh response arrives.

- **Program tree and editor on the left.** Create, copy and delete programs and reorder stages. Each stage has a target, hold time, ramp power, ramp cutoff delta, approach power and emergency temperature. The common program fields are its ASCII name, channel, PWM period and three controller tuning parameters. The physical model is shared by all programs on that channel and is opened with a separate button. The bottom of the editor shows the model range and used/free configuration memory. The shared capacity replaces the previous independent 8 × 4 limits.
- **Oven → Oven settings (`Печь → Параметры печи…`).** Port (with refresh), baud rate, CSV filename template, oven name and ID, plot temperature limit, H1/H2 calibration checkboxes and targets, and a warm-up points table.
- **Oven → Read configuration / Replace editor (`Печь → Прочитать набор / Заменить редактор…`).** Uses INFO/CAPS, CSTATE, GET2, MGET for both channels, PGET and SGET. Reading is allowed during heating. Connecting and automatic synchronization update only the immutable device snapshot. The editor draft and open TOML stay as they are until a separate confirmed replacement operation. File saving is manual.
- **Apply to RAM / Save all profiles to flash (`Применить в RAM / Сохранить все профили во flash`).** CBEGIN → CSET → CMODEL ×2 → CPROG/CSTEP… → CCHECK → CAPPLY/CCOMMIT. The GUI checks CAPS.features, targets against model ranges and that the controller is stopped. Configuration CRC32 covers program headers and all stage fields, checked against CCHECK. The complete configuration is written atomically.
- **Save status banner.** The GUI displays “Writing profiles…” (`Запись профилей…`) from the time a save is queued until validation completes. “Writing complete” (`Запись окончена`) appears after controller acknowledgement and readback. An error or unknown result is shown separately. A lost ACK without confirmation from the state remains unconfirmed. Save all profiles to flash occupies its own toolbar row and writes the entire editor configuration regardless of the selected program. Saving a TOML file on the computer is a separate action.
- **CSAVE / CRESTORE / Select on controller.** Save the active RAM set, restore the saved set, or issue SELECT without starting. Highlighting a node in the tree is a local selection and sends no command.
- **Stop (`Стоп`).** STOP is sent immediately, before any INFO/STATUS, and has priority over a pending response. Its ACK and subsequent STATUS are checked separately. If acknowledgement is lost, the output shutdown remains unconfirmed. Stop also cancels queued start/configuration tasks.
- **File → Export CSV (`Файл → Экспорт CSV…`).** Export a snapshot of received samples in CLI format, received_at_utc followed by all 16 firmware columns. The file is directly compatible with --analyze, --check-run and --fit-profile. Existing files are preserved.
- **On-disk recording.** After connection, the first received sample creates a file according to [gui] csv (default logs/{oven}_{target_c}-{timestamp}.csv). Each accepted row is appended and flushed immediately. The associated *.events.jsonl records commands, revision, active_hash and the snapshot filename. A *-applied-<active_hash>.toml snapshot records the actual read/applied configuration: channels, programs, nonempty thermal models for both channels, and revision/active_hash/saved_hash. Each hash's snapshot is immutable. Subsequent saves of the RAM set to flash are recorded as events and leave the original snapshot metadata intact. If a name is occupied, -2, -3, etc. are appended. After disconnect, recording resumes in a new segment; delayed write commands are cancelled and automatic commands are not replayed.
- **File → Open/Save (`Файл → Открыть/Сохранить`).** One TOML file per oven. Equipment specifications, calibration reports and comments are preserved. An explicit channel-model editor is available. programs[].id is a UUID v4 used on the PC and omitted from STM32 and CRC32; a copied program receives a new ID.

The configured ceiling limits the plot scale only. Recording accepts the full sensor range 0–1023.75 °C, so overshoot above a 250 °C target (for example 270 °C due to inertia) is included in CSV and plot memory. With Y auto enabled, the scale expands beyond the ceiling as required. Otherwise, temperatures above the limit lie outside the visible region and recording continues. Firmware performs starting, stopping and fault shutdown with TRIP_C = 300 °C, monitoring the sensor, LCD and link timeout where applicable. Start selected explicitly performs ARM/START after validating and selecting the program. Ordinary connection, read, Apply and Save leave heating stopped. See [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md). heating_points describes the graph plan on the PC. Automatic sequences on the STM32 use the separate programs library with a shared capacity and selection from LCD or GUI.

The channel editor's PWM period sets a 1–10 second window, default 2 s, for the Profile On regulator independently of the physical model's coefficients. On the controller it is labeled PWM period, and in TOML it is pwm_period_s. Standard settings are read via GET2 and the program period via PGET. At low power, some windows may be empty as fractions of the 250 ms packet are carried forward.

Example equipment profile and Manual settings with a plot plan:

```toml
version = 1

[oven]
id = "plate-01"
name = "Hot plate with disk"
max_temp_c = 300.0 # Plot scale only

[[channels]]
channel = 1
enabled = true
target_c = 120
minutes = 30 # 0 = no timer
lead_s = 60
pwm_period_s = 2 # 1–10 seconds, applies with Profile On

[[channels]]
channel = 2
enabled = false
target_c = 60
minutes = 0
lead_s = 0
pwm_period_s = 2

[[heating_points]]
temperature_c = 80.0
minutes = 15
label = "Warm-up"

[[heating_points]]
temperature_c = 120.0
minutes = 20

[gui]
port = "/dev/ttyACM0" # Omit or leave empty for automatic detection
baud = 115200
csv = "logs/{oven}_{target_c}-{timestamp}.csv" # {oven}, {id}, {target_c}, {timestamp}
```

gui.csv is the automatic filename template, default logs/{oven}_{target_c}-{timestamp}.csv. The placeholders are {oven} (oven name sanitized for a filename), {id} (oven.id), {target_c} (active stage target or first available enabled channel, or the highest ordinary channel target if state is unknown) and {timestamp} (YYYYMMDD-HHMMSS). Relative paths use the scripts/ working directory, so logs/… points to scripts/logs/…. Absolute paths are used as given, with a required .csv extension. For duplicate names, the GUI appends -2, -3, etc. The export dialog suggests a nearby copy with the suffix -export.

Received samples are added to plot memory and CSV with immediate flushing. Data already saved remains on disk after disconnect. Reconnection opens a new segment on receiving the next samples. Closing the window finishes recording. If the CSV cannot be opened, the GUI reports an error and disables disk recording until manually resumed. If exiting with samples that have neither been recorded nor exported, the GUI offers to save them.

## Recording CSV from the CLI

The reader selects a unique DAPLink, or a unique available USB–UART interface if none exists. If there are multiple candidates, specify the port. By default it creates a new file named scripts/logs/heating-DATE-TIME-MICROSECONDS.csv. The port and output can be set explicitly:

```sh
.venv/bin/python read_telemetry.py --port /dev/ttyACM0 --output logs/inertia-01.csv
```

To list ports, run `.venv/bin/python read_telemetry.py --list-ports`. On Windows specify, for example, --port COM3. On Linux a stable port path under /dev/serial/by-id/ can be used.

Connect 3.3 V logic J3.2 (TX) to debugger/adapter RX and J3.1 or J3.3 to GND. On the controller enable Options → Data output → On. Serial settings are 115200, 8N1, no flow control. Close PlatformIO's monitor and other applications reading the same port.

Stop with Ctrl+C. Each row is flushed from Python's buffer to disk, preserving existing files. On USB disconnect, the program reports an error and ends recording. Already recorded rows stay in the CSV. After reconnecting, run the script again with a new filename.

CSV contains received_at_utc (PC reception time) followed by all 16 firmware columns. The separator is a comma and the decimal mark is a period. See [firmware telemetry fields](FIRMWARE.md#data-output-temperature-recording-over-usart). To plot overshoot, use uptime_ms, h1_temp_c/h2_temp_c and h1_output/h2_output.

The script can connect while output is already on, without waiting for a header. Repeated headers after controller reset or Data output toggling are skipped. On reset uptime_ms restarts, while received_at_utc distinguishes recording segments. Failed sensors are stored as empty temperature fields. Incomplete and corrupted rows are skipped with a terminal message. Rows with any known fault code 0–6 (including LCD failure and watchdog restart) are accepted and recorded by both the CLI reader and the GUI.

Output states are stored in h1_output and h2_output, with 1 indicating an on command and 0 an off command. The menu enable state is recorded separately as h1_enabled/h2_enabled. The terminal displays temperature, output ON/OFF and enabled ON/OFF immediately upon an output change and about every 10 seconds. These fields describe controller commands rather than measured heater current.

## Estimating lead compensation from a recording

```sh
.venv/bin/python read_telemetry.py --analyze logs/inertia-04.csv
.venv/bin/python read_telemetry.py --analyze logs/inertia-04.csv --save-profile profiles/next.toml
```

The analyzer finds output transitions from ON to OFF, cutoff temperature, the subsequent peak and delay to peak. Use an experiment with Lead=0: heat to the setpoint, switch off and record cooling long enough to observe the peak. For a completed segment, the analyzer estimates Lead as overshoot divided by the temperature rise rate before cutoff. Rate is obtained by linear regression over the last 10 seconds before cutoff.

This is an initial estimate for the next experiment with the same load, sensor position and initial conditions. It assumes that the OFF command actually removes heater power. CSV alone cannot electrically verify that. Continue recording after the peak. The analyzer requires at least 30 seconds following the maximum and a reduction of at least 1 °C in the median of the last 10 seconds. Gaps longer than one second, output reactivation, changing setpoints and controller resets limit the analyzed segment.

The profile stores the calculation and original measured values. analysis.complete=true means a peak followed by cooling was found and the estimate lies within 0–120 s. A repeat experiment is required to verify control accuracy. An incomplete experiment is saved as a draft with complete=false, which the uploader rejects. Manual shutdown, timer expiry and faults are excluded from automatic Lead calculation.

For inertia-04.csv, the output switched off at 100.00 °C, the observed maximum was 167.50 °C after 195.25 s, and the rate before cutoff was approximately 0.703 °C/s. The initial Lead=97 s estimate is stored in [profiles/inertia-04.json](../scripts/profiles/inertia-04.json).

## Checking USART without writing settings

Close other serial readers. From scripts/:

```sh
.venv/bin/python read_telemetry.py --probe
```

The probe sends only GET and MGET, reporting received bytes/telemetry rows and replies. It verifies wiring and basic communication. The GUI additionally checks v5 support through INFO/CAPS. It leaves settings and flash intact and heating stopped. If GET replies but MGET does not, check the firmware version and the presence of Options → Heater 01 → Profile. If telemetry arrives while both commands time out, check the return wire from adapter TX to J3.4 (PA10/controller RX), common GND and firmware reception. Receiving telemetry tests only one direction. To choose a port explicitly, add --port /dev/ttyACM0.

## Reading and uploading settings

Use the dedicated uploader above for normal full-profile uploads. The older read_telemetry.py options below remain available for diagnostics, readback and historical partial model/settings files.

First update the firmware over SWD so that it supports USART commands. For bidirectional communication, add **debugger TX → J3.4 (RX, PA10)** while retaining controller TX → debugger RX and common GND. Use 3.3 V logic levels.

Stop the heating session with the controller button and close the Python reader or PlatformIO monitor before exchanging settings:

```sh
.venv/bin/python read_telemetry.py --read-profile profiles/before.toml
.venv/bin/python read_telemetry.py --upload-profile profiles/aluminium-disk-447g.toml
```

In v5, --read-profile reads a consistent complete set: standard settings for both channels, Sound/Data output, models, the program library, current selection and configuration state. It is permitted during heating.

--upload-profile with a programs section **replaces the complete configuration** in one atomic CBEGIN…CCOMMIT transaction: settings, both models and the full library. An empty programs = [] clears the library. Omitted models are sent as empty models, and omitted ordinary settings use their defaults. Readback verification follows writing.

A file without programs uses the regular-settings path. It reads the current state and changes only the specified fields. An included thermal_model section updates one channel's model via MSET/MSET2. Example for Manual:

```toml
version = 1

[[channels]]
channel = 1
lead_s = 60 # Lead compensation, seconds
```

Valid channel fields are enabled (true/false), minutes (0–999, 0=Inf), target_c (50–250), lead_s (0–120) and pwm_period_s (1–10). Common fields are sound and data_output (true/false). A partial upload without programs preserves read values for omitted fields. In RAM mode, legacy SET/MSET writes are rejected. Use a complete configuration through GUI for experiments. Communication uses CRC16/Modbus and request IDs. Writes are rejected during an active session, while a fault is unacknowledged, or when LCD communication is unhealthy. Repeating identical settings skips flash erase.

Uploading leaves heating stopped. Afterwards select and start a program from the controller or GUI. For ordinary settings, select Programs → Manual and press Start on the controller. heating_points remains the PC-side plot plan.

## TOML and multiple ovens

Keep a separate TOML file for each oven. [oven-template.toml](../scripts/profiles/oven-template.toml) is the example template, and [aluminium-disk-447g.toml](../scripts/profiles/aluminium-disk-447g.toml) contains the initial measurements of the first hot plate: 50.8 Ω and a 0.447 kg aluminium disk.

```sh
.venv/bin/python read_telemetry.py --describe-profile profiles/aluminium-disk-447g.toml
.venv/bin/python read_telemetry.py --upload-profile profiles/aluminium-disk-447g.toml
```

The [oven], [calibration] and [channels.hardware] tables hold the oven name, experiment conditions, mass, material, resistance, power and sensor mounting. For a complete configuration containing programs, both models are included in one transaction. For a separate file containing [thermal_model] with no program library, MSET/MSET2 is used together with one channel's ordinary settings. Equipment details, original CSV recordings, calculation tables and comments stay on the PC. See [THERMAL_CALIBRATION.md](THERMAL_CALIBRATION.md).

To read back current settings while preserving specifications and comments, use the original TOML as a template and write the result to a new file:

```sh
.venv/bin/python read_telemetry.py --read-profile profiles/plate-readback.toml --template profiles/aluminium-disk-447g.toml
```

The PC template supplies the oven name, physical data and comments. The controller supplies setting values. During the update, channels are matched by number, retaining their order and comments. The automatically computed analysis table is recreated. Write manual notes in oven, calibration or channels.hardware.

Calculate into TOML or convert an older JSON file:

```sh
.venv/bin/python read_telemetry.py --analyze logs/inertia-04.csv --save-profile profiles/new-fit.toml --template profiles/aluminium-disk-447g.toml
.venv/bin/python read_telemetry.py --convert-profile profiles/inertia-04.json --save-profile profiles/inertia-04.toml
```

TOML has no null value, so unknown values are omitted from the automatically generated report. An incomplete calculation is still marked complete=false and rejected by upload. JSON and TOML are both supported. The converter changes the file format only, without migrating obsolete program schemas or flash formats. Existing files are preserved.

## Fitting a common model from several recordings

--fit-profile jointly identifies heater/disk parameters with convective and radiative losses. It uses warm-up, overshoot, cooling and repeated heater activations. Cold and warm starts are supported. The local experimental history is stored in scripts/handoff/CALIBRATION_RUNS.md. [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) defines the current program format and communication.

```sh
.venv/bin/python -m pip install -r requirements-model.txt
.venv/bin/python read_telemetry.py --fit-profile logs/cal-100.csv logs/cal-150.csv --template profiles/aluminium-disk-447g.toml --ambient-c 25 --voltage 230 --save-profile profiles/plate-model.toml
```

Specify the actual initial ambient temperature and line voltage. The power estimate can be overridden using --power-w. Multiple CSV files jointly identify one model. --validation-run adds a separate verification experiment. The file contains the computed cutoff reference surface as a function of setpoint and rate of rise. A plot and predictions CSV are saved alongside it.

### Short dips and spikes caused by interference

Add --despike to --check-run for preliminary checking or to --fit-profile for fitting with short temperature spikes excluded. The filter is disabled by default. Original CSV data and the complete heater-command history are retained. Temperatures at marked points are excluded from model residuals instead of being replaced with interpolated values. Sensor operation, firmware fault protection and GUI recording are independent of the filter.

The filter estimates local slope using medians on either side within a ±15-second window, leaving a ±2-second gap around the sample under examination. The deviation must exceed both 3 °C and six robust noise-level estimates. Only episodes bounded on both sides and lasting no more than 10 seconds are excluded. Long temperature changes and unverifiable edges of recordings are retained. This diagnostic method is designed for slow thermal processes. Inspect excluded points on the graph. Missing temperatures, timestamp resets and use of the other heater remain rejection conditions.

The report marks excluded points with red crosses. excluded-temperatures.csv contains the file, row number, time and original value of each point. predictions.csv includes a temperature_accepted flag. TOML stores filter parameters, the exclusion count and errors over both accepted points and all raw observations (raw_rmse_c, raw_max_error_c). Isolated measurement spikes should remain distinguishable from a poor fit of the physical model.

The firmware's Profile executes a thermal_model of type heater_disk_convection_radiation_v1. A complete library configuration is uploaded via the C* transaction. An individual model without programs is uploaded via MSET/MSET2 and verified by readback. Update older firmware first, since a single Lead value cannot represent the physical model. Setpoints are limited to 250 °C and the model's range. The output trip temperature is 300 °C. See the [model upload procedure](FIRMWARE.md#uploading-the-thermal-model).

Tests without an attached board:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The complete suite requires gui,model extras. To run the GUI tests without a display:

```sh
QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v
```

### Low setpoints for drying

The common software/firmware setpoint range is **50–250 °C**. With Profile On, the setpoint must also be within the loaded model's range. The earlier 100 °C trial file retains its 100–250 °C range. A separate 80 °C test was prepared in profiles/aluminium-disk-447g-test-80.toml with H1=80 °C, H2 disabled, 2 s PWM period, and an allowed model range of 50–250 °C. The physical coefficients and original fit results are retained. Expanding the allowable range does not establish accuracy at 50–80 °C.

From scripts/, with heating stopped and the serial port released:

```sh
.venv/bin/python read_telemetry.py --upload-profile profiles/aluminium-disk-447g-test-80.toml
```

This command saves the extended model and settings with readback verification. Heating is started using the controller button. The firmware must support the lower menu limit of 50 °C. Flash v11 reads v9 with a default trip_c of 300 °C and v10 with the previous program trip_c copied to each stage; records prior to v9 are incompatible, so reload TOML with the appropriate model range after an incompatible update. For everyday operation of Photo_80, use profiles/aluminium-disk-447g-programs.toml. The test-80 file is a separate Manual experiment.

## LCD programs: shared memory budget

Names and stages are defined in [[programs]] / [[programs.steps]]. The total 1024-byte configuration size determines the number of programs and stages. A name has 1–12 ASCII letters, digits, underscores or hyphens. Each stage specifies target_c (50–250 °C), hold_min (0–999 minutes), max_power_pct (1–100%), ramp_cutoff_delta_c (0–200 °C) and approach_power_pct (0..max_power_pct). A zero hold time means indefinite maintenance in the final stage only. The hold accumulates within ±2 °C and pauses outside the band. Outputs switch off after the last finite hold.

A complete example with the experimental model already included:

```sh
# From scripts/, after updating the firmware and stopping heating:
.venv/bin/python upload_profile.py profiles/aluminium-disk-447g-programs.toml
```

On the LCD home screen, select Programs → Photo_80 / Heat_100 / Sold_240 / Metall_160, then press Start separately. Manual restores ordinary Heater 01/02 settings. A program runs on its specified channel, leaving the other heater off. Program names and all stage fields can be edited in the GUI and saved in TOML. Reading via CLI/GUI returns the library and selected_program (0=Manual). The library upload selects Manual, leaving heating stopped.

Models, ordinary settings and the program library are saved in a single atomic transaction. [PROGRAMS.md](PROGRAMS.md) describes hold timing, flash format and a two-stage example. Older formats need a reload.

## Current firmware contract for the GUI

See [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) for complete C* atomic configuration upload, temporary RAM configuration, CSAVE/CRESTORE, STATUS/DIAG, selection and explicit ARM/START/STOP. The GUI and CLI library uploader use this contract. Data output Off disables CSV while command reception continues. Panel starts are always autonomous. Link monitoring is available only with explicit START mode=1 and a lease interval.

## Starting a selected program from the GUI

1. Open a configuration file such as profiles/aluminium-disk-447g-programs.toml.
2. Click Connect (`Подключиться`) and wait for the state to be read.
3. Select a program on the left and click **Start selected** (`Запустить выбранную`).

The GUI takes a snapshot of the editor at the time the button is pressed. If the configuration differs from the active STM32 set, it is automatically uploaded and applied **in RAM**. The GUI then selects the appropriate slot, checks the complete configuration and performs ARM/START. An identical active set is reused. Starting leaves flash unchanged. Persistence is a separate action.

Start uses autonomous operation (mode=0). Closing the GUI, setting Data output Off or disconnecting USB leaves the heater running. Stop sends STOP and cancels preparation and queued tasks to ensure that an earlier start does not execute after the stop. A repeated Start during preparation or heating leaves the existing session in progress. When the Start ACK is lost, the GUI reconciles the session state. It never automatically repeats ARM/START on reconnection.

On closing the window, the GUI completes already-requested flash saves and their verification while still processing window events. It cancels background requests and queued starts, closes the CSV and window after the USART worker finishes, and treats cancelled background tasks during exit quietly. If a flash write fails or its outcome is unconfirmed, exit is cancelled and the window remains open with a message to reread state. The write is not automatically repeated on reconnection.

Changes in the editor after pressing Start leave the running program unchanged. To use another mode, stop heating and start the newly selected profile. Matching GUI and CONTROL_INTERFACE v5 firmware are required. Upgrade older firmware and reload the configuration.

### Manual stage tuning and memory

Each stage row contains target, hold, ramp power, ramp cutoff delta, approach power and emergency temperature. The threshold is target minus delta. For example, with an 80 °C target and a 40 °C delta, the approach phase begins at 40 °C. With a nonzero delta, ramp power is fixed before the threshold (100% gives continuous heating); the approach value is the nominal PWM duty after the threshold, adjusted by the integral correction when `integral_time_s` is nonzero. At the target heating switches off and resumes 2 °C below it. The trip threshold is checked against measured temperature. A delta of 0 enables model-based regulation from the start. An approach power of 0 switches off output after the threshold until it cools 2 °C below the threshold, so a large delta may prevent the target from being reached. The threshold also applies during reheating with 2 °C hysteresis. Each stage can have its own settings.

The channel, PWM period, inner regulator response time, integral correction and predicted peak allowance belong to the program. The thermal model is shared per channel and is opened using a separate button. Its physical coefficients are saved in TOML.

The integral-time field above the stage table also applies to nonzero cutoff
deltas. In that mode, approach power is the nominal duty: fresh readings within
±5 °C of target gradually adjust it by up to ±10 percentage points, bounded by
0 and ramp power. A 1 °C error sustained for `integral_time_s` seconds changes
power by one percentage point. The default is 300 seconds; zero disables and
clears correction, preserving fixed approach power. Zero approach power keeps
output off. Stopping or changing stages clears the learned correction. Inner
regulator response and predicted peak allowance apply only to model mode
(zero cutoff delta). Target shutoff and reheating 2 °C below target remain in
effect in cutoff mode.

The editor counter shows the size of the complete binary configuration and available memory. The size in bytes is 130 + 26 × program count + 10 × total stage count, already including overhead, two models and channel settings. Connected capacity comes from CAPS. When offline, the file schema's budget is used. A new program/stage is rejected if there is insufficient space, and the controller independently verifies the same budget. The shared budget replaces fixed independent 8 × 4 quotas. Programs with many stages use individual CSTEP frames.

After stopping, edit the draft, choose File → Save settings to preserve the TOML, use Apply in RAM or Save all profiles to flash, then Start selected. Start can also upload an edited configuration to RAM automatically. Applied settings are included in the CRC32 and in the TOML snapshot alongside CSV. Saving TOML and saving flash are separate actions.

Matching GUI and firmware HT1 v5 / schema 5 / flash v11 are required. Flash v9 is read with trip_c = 300 °C; v10 copies the program threshold to every stage. Earlier formats require a fresh upload. After upgrading from an incompatible format, the controller starts with the heaters off and default settings. Reload profiles/aluminium-disk-447g-programs.toml from GUI. Historical CSVs and experimental snapshots are preserved.

See [PROGRAMS.md](PROGRAMS.md) and [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) for the TOML schema and full protocol.

## Project documentation

Current specifications and operating instructions:

- [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) — HT1 v5, configuration schema 5, CRC32 and flash v11.
- [PROGRAMS.md](PROGRAMS.md) — programs, stages and a TOML example.
- [THERMAL_CALIBRATION.md](THERMAL_CALIBRATION.md) — physical model and measurement conditions.
- [FIRMWARE.md](FIRMWARE.md) — firmware build, operation and bench checks.

Local development notes, if present:

- scripts/handoff/CALIBRATION_RUNS.md — experiment notes.
- scripts/handoff/GUI_PROFILES_PLAN.md — early editor plan.
- scripts/handoff/GUI_PROFILES_HANDOFF.md — previous v2 interface handoff.
- scripts/handoff/GUI_V1_REVIEW.md — GUI v1 review notes.

These plans and reviews document earlier development stages. Use the current specifications above and the implementation when differences arise. scripts/handoff/ is excluded from Git by scripts/.gitignore, so these local materials are not included in a normal clone.

Each stage has its own `trip_c` emergency cutoff of the selected channel in °C. It defaults to 300 and must exceed that stage target, with a maximum of 300. The GUI stage table exposes this value; uploads, readback and flash retain it. A watchdog restart displays `Watchdog reset`.
