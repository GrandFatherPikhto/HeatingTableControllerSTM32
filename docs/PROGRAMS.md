# Heating programs and TOML configuration

*Читать на русском: [PROGRAMS_ru.md](PROGRAMS_ru.md)*

The program library shares a 1024-byte budget with the thermal models and controller settings. The total size determines the number of programs and their lengths, replacing the former fixed limits of eight programs with four stages each. The three ramp parameters belong to individual stages.

## Selecting a program on the controller

Use the rotary encoder to select **Programs** on the home screen and press briefly to open the list. Rotate to choose `Manual` or a named program. A short press saves the selection and returns to the home screen. A long press exits the list without changing the selection. Heating starts with a separate press on **Start**. During operation, pressing the button stops heating, just as in manual mode.

`Manual` uses the normal `Heater 01/02` settings, including the timers that start at Start. A program temporarily overrides the target temperature and PWM period of its selected channel while preserving the manual settings. The working display alternates the program name and stage number with `Ramp ...C` / `Hold ...`. Hold shows the remaining holding time, and Inf means indefinite temperature maintenance. The lower row shows the sensor and controller state. The display shows `Done` and switches off the outputs after the final finite hold. Pressing Start again begins the program from its first stage.

## Hold timing

Each stage specifies an integer temperature from 50 to 250 °C and `hold_min` from 0 to 999 minutes. Heating up or cooling down to the target is excluded from the holding time. Time accumulates only between two fresh valid measurements within **target ±2 °C**. Outside that band, the timer pauses. When a stage uses model-based control (zero ramp delta), an enabled estimator must also be ready. Timing resumes on return to the band. Measurement gaps longer than one second do not count.

`hold_min = 0` is allowed only in the final stage and means indefinite holding until manual stop. A program with finite holds advances automatically to the next target and switches off after the final hold. The selected program persists after reset, and **starting it requires a new command**. Interrupted holds are discarded and Start begins from the first stage.

Raw measurements determine fault shutdowns. Sensor failure, reaching the active stage trip_c or an LCD error stops the session. Programs leave the controller's physical coefficients intact. Correction of the initial 80 °C overshoot is a separate calibration task.

## TOML

With a nonzero cutoff delta, `programs.control.integral_time_s` enables slow
approach-power adjustment using fresh measurements within ±5 °C of target.
A 1 °C error sustained for this time changes power by one percentage point.
Correction is limited to ±10 percentage points, and total power to 0 through
ramp power, without integrator windup beyond these limits. Zero approach power
keeps output off. A zero integral time disables and clears correction. Stopping
or changing stages also clears it. Ramp behavior, PWM period, target shutoff,
reheating 2 °C below target, and the emergency threshold remain in effect.
Integral duty adjustments preserve the PWM window phase.

```toml
[[programs]]
name = "Metall160"
channel = 1
pwm_period_s = 2

[programs.control]
heater_response_s = 15
integral_time_s = 300
coast_allowance_c = 2.0

[[programs.steps]]
target_c = 60
hold_min = 15
trip_c = 90
max_power_pct = 100
ramp_cutoff_delta_c = 20
approach_power_pct = 10

[[programs.steps]]
target_c = 160
hold_min = 15
trip_c = 200
max_power_pct = 80
ramp_cutoff_delta_c = 40
approach_power_pct = 20
```

This example describes the fields. It has not been validated as a manufacturing process. The program UUID remains on the computer. Comments are preserved. The current format replaces the old program.control schema containing ramp parameters, without migration.

The GUI displays the actual size of the binary configuration set, including all overhead:

`130 + 26 × programs + 10 × steps`

On connection, the GUI obtains the available capacity from the controller's CAPS response. Upload uses a complete configuration transaction CBEGIN/CSET/CMODEL/CPROG/CSTEP/CCHECK followed by CAPPLY or CCOMMIT. Each stage is sent in a separate frame, so long programs are independent of the USART line-length limit.

Flash v11 reads v9 records with the default trip_c = 300 °C and v10 records with the former program trip_c copied to every stage. After updating from an incompatible format, upload the working TOML configuration from the GUI. Heating still requires an explicit start command. The fields, CRC32, incomplete-upload protection and runtime state are documented in [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md).

Each stage has its own `trip_c` emergency cutoff of the selected channel in °C. It defaults to 300 and must exceed that stage target, with a maximum of 300. The GUI stage table exposes this value; uploads, readback and flash retain it. A watchdog restart displays `Watchdog reset`.
