# Reflow Oven & Heating Table Controller (STM32F103C8T6)

*Читать на русском: [README_ru.md](README_ru.md)*

A dual-channel temperature controller for reflow ovens, heating tables, infrared/convection soldering stations, and PCB drying chambers. The project includes KiCad schematics and PCB layout, embedded C firmware for STM32, and a Python desktop application for configuring, uploading, and running heating programs.

The controller is based on the **STM32F103C8T6** microcontroller and supports two independent heating zones (e.g., top and bottom heaters) along with two K-type thermocouples via **MAX6675** cold-junction compensated converters.

The companion [HeatingTablePower](https://github.com/GrandFatherPikhto/HeatingTablePower) project contains the dual-channel triac power board.

---

## Heating table example

An inexpensive single-burner electric hot plate rated at 1 kW can be used as the heating element. Place an aluminium plate up to 10 mm thick on the hot plate to spread heat more evenly across the working surface.

---

## Firmware and desktop application

### STM32 firmware

- Standalone operation with an LCD1602, rotary encoder, and audible feedback. The main menu provides `Start`, `Options`, and `Programs`.
- Independent manual control of H1 and H2 with temperature setpoints from 50 to 250 °C, finite or unlimited heating times, and adjustable lead compensation.
- Named multistage heating programs assigned to either channel. Each stage specifies a target temperature, hold time, and heating parameters. The hold timer counts time within ±2 °C of the target.
- Hysteresis control or model-based temperature regulation with adjustable time-proportional PWM and thermal overshoot compensation.
- Settings, thermal models, and the program library can be stored in flash. A stored program can be selected and started directly from the controller.
- Heater shutdown on sensor errors, overtemperature, or display communication failure. UART telemetry and remote control use the HT1 protocol.

### Thermal profiling and control of thermal inertia

A hot plate and a thick aluminium heat spreader store a substantial amount of energy. Heat continues to flow from the heater into the plate after power is switched off. Applying full power until the measured temperature reaches the setpoint can therefore cause significant overshoot.

The controller supports two ways to compensate for this:

- In manual mode with `Profile Off`, the `Lead` parameter anticipates heating cutoff using the measured temperature rise rate.
- With `Profile On`, the controller uses a physical model of the heater and aluminium plate. It estimates stored heat, thermal contact and heat losses, predicts the temperature peak after cutoff, and adjusts the requested power accordingly.

Each temperature stage has its own target, hold time, ramp and approach parameters:

1. **Ramp power** (`max_power_pct`) sets the requested power before the ramp cutoff is reached. At 100%, the heater stays continuously on while permitted by the protections; a lower value uses the same PWM window.
2. **Ramp cutoff delta** (`ramp_cutoff_delta_c`) specifies how far below the target the regulator switches to the approach phase; the threshold equals target minus delta. A zero delta enables model-based regulation throughout the stage. With a nonzero delta, the measured temperature determines the switch: ramp power below the threshold, approach power at and above it. Ramp resumes only after cooling below the threshold minus 2 °C.
3. **Approach power** (`approach_power_pct`) is the nominal PWM duty below the target after the cutoff. With the program's integral time set to zero it stays fixed. With a nonzero integral time, fresh readings within ±5 °C of the target gradually adjust it by up to ±10 percentage points, bounded between 0 and the ramp power. At the target heating switches off and resumes 2 °C below it. An approach power of 0 stays off until the return to ramp; the integrator does not switch it on. The PWM window is 1–10 seconds (2 seconds by default).
4. **Hold time** (`hold_min`) accumulates once the measured temperature is within ±2 °C of the target and pauses outside that band. `hold_min = 0` is allowed only in the final stage and means indefinite holding. A model-based stage additionally requires a ready estimator.
5. **Emergency threshold** (`trip_c`) is set per stage, must be strictly above the stage target and at most 300 °C (default 300). When the raw measured temperature reaches it, the session stops and both outputs switch off.

For example, the included `Photo_80` program for the aluminium-disk heater has a target of 80 °C and a ramp cutoff delta of 50 °C, so it ramps at 100% power up to 30 °C and then approaches with a nominal 30% PWM duty in a 2-second window. Its emergency threshold is 300 °C. These values are an experimental starting point, not a validated process.

### Profiles and heating programs

The project distinguishes several related concepts:

- A **TOML configuration file** is the complete oven set: channel settings, both physical thermal models and a library of programs.
- A **physical model** describes one channel's thermal response and is shared by all programs on that channel. On the LCD it is labelled `Profile`; it is opened with a separate editor in the GUI.
- A **program** is a named sequence of stages assigned to one selected channel. On the LCD it lives under `Programs`. It runs only on its own channel; it is not a schedule for driving H1 and H2 at the same time.
- A **stage** has its own `target_c`, `hold_min`, `max_power_pct`, `ramp_cutoff_delta_c`, `approach_power_pct` and `trip_c`. The program-level fields are the name, channel, `pwm_period_s` and three tuning parameters.

`Manual` keeps the ordinary per-channel settings (target, time, lead, PWM period) and does not use a program. A program's UUID exists only on the PC.

For example, the included `Metall_160` program holds 60 °C for 15 minutes and then 160 °C for 15 minutes. Separate programs can be defined for drying, soldering, metallization or test heating, with different targets, times and power limits. The controller stores the active library, both thermal models and settings within a shared 1024-byte budget: `130 + 26 × programs + 10 × stages`. The maximum 24 programs and 86 stages cannot be reached at the same time.

A complete library can be uploaded from the GUI, stored in flash and selected from the controller menu for subsequent standalone operation.

### Python GUI

The PyQt6/pyqtgraph desktop application communicates with the controller over USART1 using a 3.3 V USB–UART adapter (115200 baud, 8N1).

- Create, copy, edit, and reorder heating programs and their stages, and configure both heater channels and their physical thermal models.
- Open and save TOML configuration files, read configurations from the controller, apply a complete configuration in RAM, or upload it to flash for standalone use.
- Start or stop heating programs remotely, monitor actual temperatures, target temperatures, heater output states, and controller errors.
- Plot live temperature curves, record CSV telemetry and event logs, and use the Python calibration/model-analysis tools.

### Build and upload the firmware

Build and upload the firmware from the repository root using PlatformIO and a CMSIS-DAP debugger connected to J5. Disconnect mains power to the power board during flashing and initial testing.

```sh
pio run -d firmware
pio run -d firmware -t upload
```

### Install and start the GUI

Install and launch the Python application from the repository root using Python 3.10 or later. The dependencies are specified in `scripts/pyproject.toml`. The `gui` extra installs PyQt6 and pyqtgraph, while `model` installs the numerical and plotting tools for thermal calibration. The virtual environment is local to `scripts/.venv`, and the following commands run its interpreter directly.

**Windows (PowerShell)**

```powershell
cd scripts
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,model]"
.\.venv\Scripts\python.exe -m gui
```

**Linux / macOS**

```sh
cd scripts
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[gui,model]"
.venv/bin/python -m gui
```

An optional profile file can be supplied at startup, for example in Windows:

```powershell
.\.venv\Scripts\python.exe -m gui --profile profiles/aluminium-disk-447g-programs.toml
```

In Linux/macOS, use `.venv/bin/python` with the same arguments. Without `--profile`, the GUI opens `profiles/oven.toml` if available or initializes a default configuration.

### Command-line profile upload

For uploading a complete saved profile without the GUI, from `scripts/` run:

```powershell
.\.venv\Scripts\python.exe upload_profile.py profiles/aluminium-disk-447g-programs.toml --port COM3
```

On Linux/macOS, use `.venv/bin/python` and the appropriate serial port. The port is optional when it can be taken from the profile or detected automatically. The uploader uses the same HT1 v5 atomic configuration transaction as the GUI, writes the entire configuration to flash and verifies it by readback. It leaves heating stopped. A profile must describe both channels. If it has no program library, the upload stores an empty library.

### Upload a program or run a test from the GUI

1. Connect the 3.3 V USB–UART adapter to J3 (controller TX → adapter RX, controller RX ← adapter TX, common GND). Set the port and baud rate to 115200 and connect to the controller.
2. Open an existing TOML configuration or create one in the GUI. Select the heater channel and its thermal model, then create or edit a named program in the program tree on the left.
3. For a test run, create a separate program or copy an existing one. Set the stage temperature, hold time, ramp power, ramp cutoff delta, approach power and emergency temperature. The GUI can apply this experimental configuration in RAM.
4. Click **Start selected program** (`Запустить выбранную`). The GUI checks the configuration and uploads it to RAM when necessary, selects the program, and starts the session. Live plots show measured temperatures and target curves, and the status bar shows output states.
5. Stop the test using **Stop** (`Стоп`) or the controller button. Leave telemetry recording during the subsequent temperature rise and cooldown when evaluating thermal inertia. CSV records can be used by the calibration tools to estimate the thermal parameters and verify the model on a separate run.
6. When the configuration is ready, save the TOML file on the PC and use **Save all profiles to flash** (`Сохранить все профили во flash`) to store the complete configuration in the controller. The program can then run from the local menu.

Programs run autonomously in the STM32. Closing the GUI or disconnecting USB during a normal run leaves the heating session active. The GUI and firmware must use matching HT1 v5 / schema 5 / flash v11 versions.

An [example profile](scripts/profiles/oven-template.toml) and a [program library for the aluminium-disk heater (experimental model)](scripts/profiles/aluminium-disk-447g-programs.toml) are included.

**Documentation**

- [Firmware build and operation](docs/FIRMWARE.md)
- [Heating programs and TOML format](docs/PROGRAMS.md)
- [Python GUI, installation, and calibration tools](docs/PYTHON_GUI.md)
- [Thermal calibration and physical model](docs/THERMAL_CALIBRATION.md)
- [HT1 control interface](docs/CONTROL_INTERFACE.md)
- [Thermal model commands and historical flash formats](docs/MODEL_PROTOCOL.md)

---

## Key Features & Hardware Architecture

* **Microcontroller:** STM32F103C8T6 (LQFP-48) with an external 8 MHz HSE crystal and a 32.768 kHz LSE crystal for RTC.
* **Dual-Channel Temperature Sensing:** Supports two K-type thermocouple modules based on **MAX6675** sharing a common SPI bus (`PA5` SCK, `PA6` MISO) with dedicated chip-select lines (`PA3`, `PA4`).
* **Isolated Sensor Power Rails:** To minimize noise and cross-talk between thermocouple readings, the MCU and each MAX6675 module are powered by separate **AMS1117-3.3** linear voltage regulators (`U1`, `U2`, `U3`).
* **Dual-Channel Heater Control:** Control outputs (`PB8` and `PB9`) are buffered by **74HC14D** (`U6`): two Schmitt-trigger inverters in series per channel, so the output follows the MCU pin (active high). The 10 kΩ pull-downs `R20`/`R19` on the buffer **inputs** keep both heaters off while the MCU is in reset or being flashed; `R14`/`R15` on the buffer **outputs** hold the lines low while the controller is unpowered or disconnected. The outputs drive the triac power board or an SSR. A software off command only stops these control signals: it does not disconnect the mains circuit if a power switch fails, so mains operation requires an independent temperature limiter. See note 4.
* **User Interface:**
  * **LCD1602** character display interface over I2C (`PB6` SCL, `PB7` SDA) through an on-board bidirectional 3.3 V ↔ 5 V level shifter (**BSS138** `Q2`/`Q3`, 4.7 kΩ pull-ups on both sides).
  * Rotary encoder with push-button (`PA0`, `PA1`, `PA2`) through on-board 3.3 V ↔ 5 V level shifters (**BSS138** `Q4`–`Q6`, 4.7 kΩ pull-ups on both sides) for menu navigation and thermal profile configuration.
  * External status LED outputs for both heater channels and buzzer indication buffered via **74HC14D** (`U5`).
  * Piezo/magnetic buzzer driven by an `MMBT3904` NPN transistor (`PB12`).
* **Protection & Debugging:**
  * Resettable PTC fuse `MF-MSMF075-2` (0.75 A) and input bulk/bypass filtering on the +5 V power rail.
  * Dedicated **SWD** and **USART** (`PA9` TX, `PA10` RX) headers for flashing and debugging.

---

## Repository Structure

* `ControllerSTM32F103C8T6.kicad_pro` — KiCad project file.
* `ControllerSTM32F103C8T6.kicad_sch` — Root schematic sheet.
* `power.kicad_sch` — Power supply and 3.3 V LDO regulators sheet.
* `mcu.kicad_sch` — STM32F103C8T6, Schmitt-trigger buffers, I2C and encoder level shifters, and connectors sheet.
* `ControllerSTM32F103C8T6.kicad_pcb` — PCB layout (with 4× M3 mounting holes).
* `out/ControllerSTM32F103C8T6_bom.txt` — Bill of Materials (BOM).
* `out/ControllerSTM32F103C8T6_net.txt` — Simplified netlist.
* [`firmware/`](firmware/) — STM32Cube/PlatformIO firmware, heating programs, thermal controller, and HT1 interface.
* [`scripts/`](scripts/) — Python GUI, UART tools, profile library, and thermal calibration/model utilities.

---

## Connector Pinouts

### J1 — Power Input (`+5V In`, JST-XH 2-pin)

| Pin | Signal | Description |
| :---: | :--- | :--- |
| 1 | `+5P` | +5 V power input (before fuse F1) |
| 2 | `GND` | Ground |

### J10 — Heater Control Outputs (`Signal Out`, JST-XH 4-pin)

| Pin | Signal | MCU Pin (via U6) | Description |
| :---: | :--- | :--- | :--- |
| 1 | `GND` | — | Channel 1 ground |
| 2 | `HEATER_OUT_01` | `PB8` (pin 45) | Heater 1 control signal (3.3 V logic, active high) |
| 3 | `GND` | — | Channel 2 ground |
| 4 | `HEATER_OUT_02` | `PB9` (pin 46) | Heater 2 control signal (3.3 V logic, active high) |

### J7 / J8 — Thermocouple Sensors (`MAX6675_01` / `MAX6675_02`, JST-XH 5-pin)

| Pin | Signal | MCU Pin | Description |
| :---: | :--- | :--- | :--- |
| 1 | `+3V3_MAX6675_01 / 02` | — | Dedicated +3.3 V supply |
| 2 | `GND` | — | Ground |
| 3 | `MAX_SCK` | `PA5` (pin 15) | SPI clock (SCK) |
| 4 | `MAX_CS_01 / 02` | `PA3` (pin 13) / `PA4` (pin 14) | Chip Select |
| 5 | `MAX_MISO` | `PA6` (pin 16) | SPI data from MAX6675 (SO / MISO) |

### J4 — Display (`LCD1602`, JST-XH 4-pin)

| Pin | Signal | MCU Pin | Description |
| :---: | :--- | :--- | :--- |
| 1 | `GND` | — | Ground |
| 2 | `+5V` | — | +5 V display power |
| 3 | `LCD_SDA_5V` | `PB7` (pin 43) via `Q2` | I2C1 data line (SDA), 5 V side of the level shifter |
| 4 | `LCD_SCL_5V` | `PB6` (pin 42) via `Q3` | I2C1 clock line (SCL), 5 V side of the level shifter |

### J6 — Rotary Encoder (`Rotary Encoder`, JST-XH 5-pin)

| Pin | Signal | MCU Pin | Description |
| :---: | :--- | :--- | :--- |
| 1 | `+5V` | — | Encoder module power |
| 2 | `RENC_A_P5V` | `PA0` (pin 10) via `Q4` | Encoder phase A, 5 V side of the level shifter |
| 3 | `RENC_B_P5V` | `PA1` (pin 11) via `Q5` | Encoder phase B, 5 V side of the level shifter |
| 4 | `RENC_BUTTON_P5V` | `PA2` (pin 12) via `Q6` | Encoder push-button, 5 V side of the level shifter |
| 5 | `GND` | — | Ground |

### J9 — External Status LEDs (`Led Out`, JST-XH 5-pin)

| Pin | Signal | MCU Pin (via U5) | Description |
| :---: | :--- | :--- | :--- |
| 1 | `HEATER_LED_OUT_01` | `PB10` (pin 21) | Heater 1 LED anode (via 330 Ω resistor) |
| 2 | `GND` | — | Heater 1 LED cathode |
| 3 | `HEATER_LED_OUT_02` | `PB11` (pin 22) | Heater 2 LED anode (via 330 Ω resistor) |
| 4 | `GND` | — | Heater 2 LED cathode |
| 5 | `BUZZER_LED_OUT` | `PB13` (pin 26) | Buzzer indicator LED anode (via 330 Ω resistor) |

### J3 — UART Interface (`USART`, JST-XH 4-pin)

| Pin | Signal | MCU Pin | Description |
| :---: | :--- | :--- | :--- |
| 1 | `GND` | — | Ground |
| 2 | `TX` | `PA9` (pin 30) | USART1 transmit |
| 3 | `GND` | — | Ground |
| 4 | `RX` | `PA10` (pin 31) | USART1 receive |

### J5 — Debug Interface (`SWD`, PinHeader 1x5, 2.54 mm pitch)

| Pin | Signal | MCU Pin | Description |
| :---: | :--- | :--- | :--- |
| 1 | `+3V3_STM32` | — | +3.3 V reference voltage |
| 2 | `SWDIO` | `PA13` (pin 34) | SWD data I/O |
| 3 | `SWCLK` | `PA14` (pin 37) | SWD clock |
| 4 | `NRST` | `NRST` (pin 7) | Hardware reset |
| 5 | `GND` | — | Ground |

---

## Assembly & Hardware Notes

1. **I2C (`J4`) & Rotary Encoder (`J6`) Logic Levels:**
   * `J4` is on the 5 V side of the on-board level shifter (`Q2`/`Q3`), so a standard PCF8574 I2C backpack for LCD1602 can be connected as is. Its own pull-ups to `+5V` simply add in parallel to `R6`/`R16` (≈ 2.3 kΩ with 4.7 kΩ on the backpack — fine for 100 kHz).
   * Pins `PA0`–`PA2` are **not** 5V-tolerant, so `J6` is also on the 5 V side of on-board level shifters (`Q4`–`Q6`). A 5 V rotary encoder breakout with its own pull-ups can be connected as is; the board already pulls each line up on both sides (4.7 kΩ).
2. **32.768 kHz Crystal (`Y2`):** Load capacitors `C19` and `C31` are `6.8 pF`, suitable for crystals rated at `CL = 6–7 pF`. If using a standard `CL = 12.5 pF` crystal, replace `C19` and `C31` with `15–18 pF` C0G/NP0 capacitors.
3. **Flashing Firmware:** Close jumper `J2 (Boot)` to pull `BOOT0` high when flashing via the built-in UART bootloader (`J3`). Keep `J2` open during normal operation.
4. **Heater outputs during MCU reset:** while the STM32 is in reset, being flashed, or halted before its GPIO is configured, `PB8`/`PB9` are floating inputs. `R20` (`HEATER_01`, `U6` pin 3) and `R19` (`HEATER_02`, `U6` pin 1) pull the `U6` inputs to `GND`, so `J10` stays low and both heaters stay off. The pull-downs have to be on the inputs: `U6` drives its outputs actively, and `R14`/`R15` there cannot override it. In firmware, configure `PB8`/`PB9` as push-pull outputs (an open-drain pin could never pull the line high against `R19`/`R20`) and drive them low as early as possible.
