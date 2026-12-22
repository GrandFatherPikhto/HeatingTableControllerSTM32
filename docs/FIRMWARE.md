# Heating table controller firmware

*Читать на русском: [FIRMWARE_ru.md](FIRMWARE_ru.md)*

## Build and upload

From `firmware/`, run `pio run`. The build output is `.pio/build/bluepill_f103c8/firmware.bin`. To upload via SWD on J5 using CMSIS-DAP, run `pio run -t upload`. Disconnect mains power to the power board before flashing, debugging and initial testing.

On earlier board revisions, the U6 inputs float during STM32 reset, which may activate J10 before the firmware starts. The current design contains input pull-downs R19/R20. Check that these resistors are fitted on the assembled board and use an independent temperature limiter for mains operation. See the [hardware reset note](../README.md#assembly--hardware-notes).

## Operation

The PA0/PA1 rotary encoder phases are sampled every millisecond in the SysTick interrupt. A complete contact cycle produces one menu step. Contact bounce and incomplete rotations are discarded. The queue holds up to 63 steps, retaining order and direction while the main loop reads MAX6675 sensors, computes the thermal model or updates the LCD. Only the encoder sampling runs in the interrupt. The main loop handles menu operations and control. New steps are dropped if the queue is full.

- Rotate on the home screen to select `Start`, `Options` or `Programs`. Short-press Start to begin heating on all enabled channels in manual mode or the channel assigned to the selected program. Press during a run to stop both channels.
- The top line shows the state and time since start. A filled rectangle at the upper right indicates an active heating session. The bottom line of all home menu items displays the temperature and state of the channel used by the current manual settings or selected program. With both channels enabled, H1 and H2 alternate every 10 seconds. With both disabled, valid sensor readings are displayed, using only one sensor if it is the only valid one. Heat means active output, Idle a temperature-control pause, and Done an expired channel timer. H1 corresponds to J7 and J10.2, H2 to J8 and J10.4.
- In Options, select a heater and parameter. Short-press to open a submenu or edit, rotate to change values, and hold for at least 0.8 s to save and return to the previous level. An asterisk indicates edit mode.
- Enable enables a channel, Time sets 1–999 minutes or Inf, and Temp sets 50–250 °C. Each manual channel timer begins with the session, including warm-up and thermostat pauses. At first power-up, both channels are disabled, with default setpoints of 100 °C and 10 minutes. Settings are stored in the last two flash pages. Starting after any reset requires an explicit button press or remote start.
- Lead sets an anticipatory cutoff of 0–120 seconds. The default 0 uses the ordinary thermostat. A nonzero value uses the prediction `temperature + max(0, rate of rise) × Lead`. The rate is smoothed with a 10-second time constant, and the output follows the prediction with the existing 2 °C hysteresis. Overtemperature and sensor fault checks use raw measured temperature. LCD and CSV report measured temperatures. The setting is stored in flash v11 with the other settings.
- Profile enables the physical model for a channel. None indicates that no model is loaded. Off retains the model and uses ordinary Lead. With On, the regulator estimates heater temperature from the model and disk measurements and predicts the peak after cutoff. It calculates average power from thermal state and losses, uses slow integral correction near the setpoint, and limits heating based on predicted overshoot. Power is applied with packet PWM. Lead is ignored in this mode. P0…P100 on the operating screen shows requested power in percent. The setpoint is restricted to the loaded model's range.
- PWM period in Options → Heater 01/02 sets the PWM window per channel from 1 to 10 seconds, default 2 s (0.5 Hz). It operates with Profile On, persists in flash, and is exchanged through USART/TOML as `pwm_period_s`. The switching interval is 250 ms. Fractional remainder carries over between windows at low power, so some windows may have no power pulses. Changing the period leaves the physical coefficients intact.
- The thermostat switches off at the setpoint and switches back on 2 °C below it. An open thermocouple, invalid readings on an enabled channel, or reaching 300 °C stops the session. This is the output cutoff threshold. Stored heat may continue to raise the temperature. Press to acknowledge a fault. The next start requires a working sensor and another press. An LCD communication failure stops the session. The controller attempts to recover the I2C bus and LCD every 500 ms. After recovery, LCD error appears. Acknowledge it and select Start again to begin a new session.
- The LCD uses the standard PCF8574 backpack mapping from LCD_Menu and the 7-bit address 0x27. To use another address, add for example `-DLCD_ADDRESS_7BIT=0x3F` to build_src_flags. The encoder button is active low, and the detent position has both phases high.

Options includes Sound to enable or disable all audible signals and the buzzer indicator LED. Short-press to edit, rotate to choose On or Off and long-press to save it to flash. Sound defaults to On.

The audio signals are intended for an active BZ1 buzzer. Menu navigation uses 35 ms beeps. Starting a session produces three 120 ms beeps separated by 80 ms. Advancing to another program stage produces a single 120 ms beep. Manual stop and timer expiry produce a long 650 ms beep. The buzzer LED on J9 illuminates with sound.

On a MAX6675 failure, the display reports TC open (D2 flag), Bad frame (D15/D1), Zero reading (zero temperature) or SPI error (transfer failure). If a frame was received, its hexadecimal value stays on the fault screen until acknowledgement.

## Data output: temperature recording over USART

In Options after Sound there is a Data output On/Off item. Short-press to edit, rotate to choose and hold for at least 0.8 s to save in flash. Data output defaults to Off. Compatible flash settings are retained after an update. If an older incompatible settings format is present, load the working configuration again.

Connect a **3.3 V logic** USB–UART adapter: J3.2 (TX, PA9) to adapter RX, and J3.1 or J3.3 (GND) to adapter GND. J3.4 is RX (PA10) and is needed for sending commands. Serial parameters are **115200 baud, 8N1, no flow control**. The port can be opened using `pio device monitor`.

With On, a comma-separated CSV row with a decimal point and CRLF is transmitted approximately every 250 ms after sensor reading and output update. The header is transmitted when output is enabled and after restart with On saved. Recording continues before start, after stop and during faults, so overshoot and cooling are visible. Interrupt-driven transmission skips a sample if USART is busy. With Off, transmission of new rows stops after the current row finishes.

```csv
uptime_ms,run_ms,running,lcd_ok,fault,fault_channel,h1_enabled,h1_target_c,h1_temp_c,h1_output,h1_done,h2_enabled,h2_target_c,h2_temp_c,h2_output,h2_done
10000,5000,1,1,0,0,1,100,99.75,1,0,0,100,24.25,0,0
10250,5250,1,1,0,0,1,100,100.00,0,0,0,100,24.25,0,0
```

- `uptime_ms` is the time since controller power-up in milliseconds. It keeps increasing after stop and serves as the graph's time axis. `run_ms` is session time, reset on a new start and frozen on stop.
- `running` indicates an active session, `lcd_ok` the display communication state. Boolean values are transmitted as 0/1.
- `fault` is 0 no fault, 1 sensor, 2 overtemperature, 3 flash save, 4 invalid model/setpoint, 5 LCD failure, or 6 watchdog restart. `fault_channel` is 1/2 for a channel fault or 0 for a general fault or no fault. lcd_ok remains 0 while LCD communication is lost. The fault code stays latched until acknowledgement. The firmware emits fault codes 5 and 6, but the Python CSV parser ([`read_telemetry.py`](../scripts/read_telemetry.py)) currently accepts only 0–4: rows with fault 5 or 6 are dropped by CSV recording, including in the GUI. This is a known limitation of the host tools, not of the firmware.
- For each channel, `enabled` is permission in settings, `target_c` the setpoint, `temp_c` temperature in 0.25 °C increments (empty for a failed sensor), `output` the heater output command, and `done` the expired channel timer. H1 corresponds to J7 and J10.2, H2 to J8 and J10.4. Output is a command rather than a measurement of current or power.

To estimate inertia, record warm-up and a period after cutoff. Use the change of hN_output from 1 to 0 and the following peak in hN_temp_c to determine overshoot and delay to peak. For initial calibration experiments, select Programs → Manual and set Profile Off, Lead 0.

To record CSV, go to scripts/ and run `.venv/bin/python read_telemetry.py`. The script automatically chooses a DAPLink port and saves data in a new file in scripts/logs/. Stop with Ctrl+C. Installation and run parameters are documented in [PYTHON_GUI.md](PYTHON_GUI.md).

Channel settings can also be read and saved over USART1. To send commands, connect adapter TX to J3.4 (PA10). Reception works regardless of Data output. Python supports --analyze, --save-profile, --read-profile and --upload-profile. See [Reading and uploading settings](PYTHON_GUI.md#reading-and-uploading-settings). The controller checks CRC16 and value ranges and permits writes while stopped with a working LCD and no active fault. The HT1 control interface provides explicit Arm/Start/Stop, RAM configurations, complete uploads and diagnostics. See [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md). Legacy write commands leave heating stopped.

## Testing logic without hardware

From scripts/, run `.venv/bin/python check_firmware.py` (Linux with the cc compiler). The tests cover the compact flash v11 format and boundary sizes, interrupted flash writes, menu, CSV, both regulators, cold and warm starts using an independent RK4 heater model, sensor faults, 64-bit timestamps, command CRC and write rejection during an active session. Tests simulate flash and peripherals. Electrical levels and USART communication are verified on the hardware.

## Uploading the thermal model

From scripts/, after upgrading the firmware, stopping heating, and releasing the UART port:

```sh
.venv/bin/python upload_profile.py profiles/aluminium-disk-447g-test-100.toml
.venv/bin/python read_telemetry.py --read-profile profiles/controller-readback.toml
```

Add --channel 2 to read the H2 model. The dedicated uploader atomically saves the complete settings, PWM periods, models and program library, verifies by readback and leaves heating off. This Manual test profile has an empty program library. Coefficients and programs are saved in flash v11. Incompatible older formats require uploading the working configuration from GUI after flashing.

After updating the firmware, a stored nonzero `integral_time_s` also begins to adjust the approach power in cutoff mode. This update does not change the protocol or flash format, so no extra configuration step is required. See [PROGRAMS.md](PROGRAMS.md).

For 30 seconds after enabling/replacing a model or restarting, the estimator observes; model-based output waits for reliable estimates, while explicit fixed-power ramp is allowed. This enables estimation of residual heat on a warm start. Observation begins before pressing Start. In model mode, brief gross spikes keep the output off until four consecutive usable samples; stages with a nonzero cutoff delta bypass this estimator check. Raw temperatures always determine fault shutdowns: an open sensor or reaching the active stage's trip_c (300 °C for Manual) stops the run immediately. fault=4 means an invalid model/setpoint and the LCD displays Profile error.

The model is computed every 250 ms. The coast prediction is limited to 1200 one-second steps. An incomplete or non-numeric prediction prohibits model-based heating. Explicit stages with nonzero ramp delta use the programmed PWM and measured temperature. The integer coefficient scales and model commands are described in [MODEL_PROTOCOL.md](MODEL_PROTOCOL.md), and the current full protocol in [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md). Agreement with a simulated model does not establish the accuracy of the physical heater. A trial equipment profile requires experimental validation.

## Multistage programs

Programs on the home screen provides a compact library within the shared 1024-byte budget. Holding time counts in the ±2 °C band, excluding the approach. Outputs switch off after the final finite hold. Names and stages are defined in TOML, uploaded via USART and saved in flash. See [PROGRAMS.md](PROGRAMS.md) for details and an example.

## Bench verification

With mains power to the power board disconnected, compare slow and fast encoder rotation in the menu with both MAX6675 modules disconnected, with one and with two sensors, including a loaded enabled model. The number of steps and direction should match. Check direction reversal and editing numeric and boolean settings.

1. With the power board disconnected, check low levels at J10 after startup, both thermocouple readings and menu operation. Warm each thermocouple individually to identify the channels.
2. Enable both channels and set different times. Check at J10 or LEDs on J9 that outputs switch off on reaching setpoints, timer expiry and manual stop.
3. On a low-voltage bench with mains disconnected, start a session and disconnect an enabled thermocouple. Verify both outputs switch off and H1 TC open or H2 TC open appears. Reconnecting the sensor should only allow heating after another explicit start.
4. Save settings, restart and verify that values are restored and heating awaits a command.
5. Connect USB–UART, enable Data output and verify the header and approximately four lines per second. After stop, uptime_ms and temperatures should keep updating, run_ms stay constant and both output values be 0. Check an empty temperature field for a disconnected thermocouple, On persistence after reset and the end of new rows when Off.
6. With the session stopped, read settings in JSON and upload a partial profile with lead_s. Check Lead on the menu and after reset. Upload while running must return BUSY. With Lead=0, verify the ordinary thermostat behavior. With a nonzero setting and rising temperature, output should switch off earlier than the setpoint.

The GUI supports stage-specific ramp settings and a capacity counter. Use matching HT1 v5 / schema 5 (CPROG+CSTEP) versions. See [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md).

Each stage has its own `trip_c` emergency cutoff of the selected channel in °C. It defaults to 300 and must exceed that stage target, with a maximum of 300. The GUI stage table exposes this value; uploads, readback and flash retain it. A watchdog restart displays `Watchdog reset`.
