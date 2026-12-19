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

### Python GUI

The PyQt6/pyqtgraph desktop application communicates with the controller over USART1 using a 3.3 V USB–UART adapter (115200 baud, 8N1).

- Create, copy, edit, and reorder heating programs and their stages, and configure both heater channels and their physical thermal models.
- Open and save TOML configuration files, read configurations from the controller, apply a complete configuration in RAM, or upload it to flash for standalone use.
- Start or stop heating programs remotely, monitor actual temperatures, target temperatures, heater output states, and controller errors.
- Plot live temperature curves, record CSV telemetry and event logs, and use the Python calibration/model-analysis tools.

### Quick start

Build and upload the firmware from the repository root using PlatformIO and a CMSIS-DAP debugger connected to J5. Disconnect mains power to the power board during flashing and initial testing.

```sh
pio run -d firmware
pio run -d firmware -t upload
```

Install and launch the Python application from the repository root (Python 3.10+).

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

Connect the USB–UART adapter to J3 (TX ↔ RX, RX ↔ TX, and GND). Open or create a TOML profile in the GUI, connect to the controller, then apply the configuration in RAM or save all profiles to flash. Select a program and start it from either the GUI or the controller menu.

An [example profile](scripts/profiles/oven-template.toml) and a [program library for the calibrated aluminium-disk heater](scripts/profiles/aluminium-disk-447g-programs.toml) are included.

**Documentation**

- [Firmware build and operation](firmware/README.md)
- [Heating programs and TOML format](firmware/PROGRAMS.md)
- [Python GUI, installation, and calibration tools](scripts/README.md)
- [HT1 control interface](firmware/CONTROL_INTERFACE.md)

---

## Key Features & Hardware Architecture

* **Microcontroller:** STM32F103C8T6 (LQFP-48) with an external 8 MHz HSE crystal and a 32.768 kHz LSE crystal for RTC.
* **Dual-Channel Temperature Sensing:** Supports two K-type thermocouple modules based on **MAX6675** sharing a common SPI bus (`PA5` SCK, `PA6` MISO) with dedicated chip-select lines (`PA3`, `PA4`).
* **Isolated Sensor Power Rails:** To minimize noise and cross-talk between thermocouple readings, the MCU and each MAX6675 module are powered by separate **AMS1117-3.3** linear voltage regulators (`U1`, `U2`, `U3`).
* **Dual-Channel Heater Control:** Control outputs (`PB8` and `PB9`) are buffered by **74HC14D** (`U6`): two Schmitt-trigger inverters in series per channel, so the output follows the MCU pin (active high). The 10 kΩ pull-downs `R20`/`R19` on the buffer **inputs** keep both heaters off while the MCU is in reset or being flashed; `R14`/`R15` on the buffer **outputs** hold the lines low while the controller is unpowered or disconnected. The outputs drive the triac power board or an SSR. See note 4.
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
