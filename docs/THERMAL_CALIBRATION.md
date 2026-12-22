# Equipment profiles and thermal model calibration

*Читать на русском: [THERMAL_CALIBRATION_ru.md](THERMAL_CALIBRATION_ru.md)*

The underlying model and calibration method apply to the current firmware. This document also preserves the original measurements and initial design notes for the first hot plate. For the current flash format and heating programs, see [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) and [PROGRAMS.md](PROGRAMS.md).

## Implemented tools

The telemetry reader records CSV, estimates preliminary Lead compensation, reads controller settings and uploads them with verification. Profiles support TOML and the earlier JSON format. TOML stores equipment specifications and comments. The --template option retains them when updating settings or recalculating a model.

The physical fields in channels.hardware supply initial data for --fit-profile, which fits a two-node model jointly against multiple CSV recordings. The older --analyze option estimates a single Lead value. The controller receives Enable/Time/Temp/Lead, Sound and Data output, with the physical Profile model available via MSET/MGET. It estimates hidden heater temperature and predicts overshoot. Average power uses packet PWM with a 1–10 s window (default 2 s) configured per channel by pwm_period_s. Practical notes for recording and fitting are kept locally in `scripts/handoff/CALIBRATION_RUNS.md`.

## Initial measurements for the first hot plate

The data is stored in [profiles/aluminium-disk-447g.toml](../scripts/profiles/aluminium-disk-447g.toml).

| Quantity | Value | Status |
|---|---:|---|
| Heater resistance | 50.8 Ω | Measured by the owner, measurement temperature unspecified |
| Mass of the disk on the heater | 0.447 kg | Measured by the owner |
| Disk diameter | 160 mm | Owner's description |
| Average thickness | About 8 mm | Machined recess for the heater |
| Disk material | Aluminium | Alloy unknown |
| Specific heat capacity | About 900 J/(kg·K) | Approximation near room temperature |
| Heat capacity of disk alone | About 402 J/K | 0.447 × 900 |
| Power at assumed 220 V | About 953 W | 220² / 50.8 |
| Power at assumed 230 V | About 1041 W | 230² / 50.8 |

Aluminium heat capacity depends on temperature. The value around 900 J/(kg·K) is an initial estimate for an unidentified alloy. References are [NIST](https://webbook.nist.gov/cgi/cbook.cgi?ID=C7429905&Mask=2&Type=JANAFS) and [OpenStax](https://openstax.org/books/college-physics/pages/14-2-temperature-change-and-heat-capacity).

The measured mass of 0.447 kg excludes the heater. Part of the energy accumulates in the heater, part is lost and heat reaches the disk through the thermal contact. The resistance of a cold element provides an estimate rather than a measurement of operating power.

## Proposed model

For an exposed disk on a separate heater, the initial approximation uses two thermal nodes.

```mermaid
flowchart LR
    P[Power] --> H[Heater: stored heat]
    H -->|Thermal contact| D[Aluminium disk]
    H --> LH[Heater losses]
    D --> LD[Convection and radiation]
    D --> W[Working load]
    D --> S[Sensor: mounting and delay]
```

Example equations to refine after determining the sensor position:

```text
C_h · dT_h/dt = P · u − G_hd · (T_h − T_d) − L_h
C_d · dT_d/dt = G_hd · (T_h − T_d)
               − K_conv · (T_d − T_air)
               − K_rad · [(T_d + 273.15)^4 − (T_air + 273.15)^4]
               − Q_load
```

u is the power fraction, C_h and C_d the effective heat capacities of heater and disk, and G_hd the thermal contact conductance. The loss coefficients include surface areas. Temperatures are converted to kelvin in the radiation term. A separate sensor-delay term may be necessary.

After switching off, the heater can remain hotter than the disk and continue heating it. The two-node model reflects this behavior. See [Jeffrey Kantor, Second Order Model](https://jckantor.github.io/cbe30338-book/notebooks/02.05-Second-Order.html) for a derivation and fitting example, and [TCLab Radiative Heat Transfer](https://apmonitor.com/pdc/index.php/Main/TCLabRadiative) for convection and radiation.

Mass, material and power constrain the starting estimates. Thermal contact, losses and heater heat capacity are fitted from transient measurements. One sensor may be insufficient to identify all physical coefficients independently, in which case use effective parameters and verify them with a separate experiment.

## What to measure

Record the thermocouple location and attachment method, working temperature range, disk diameter, surface condition, line voltage and typical load. The heater's mass is useful as a separate measurement. Its unknown effective heat capacity can be fitted from the data.

If both thermocouples are available, record the heater and disk temperatures simultaneously. H2 can be left Enable=Off so its output is disabled while its temperature is still recorded in CSV. This helps distinguish thermal contact delay and stored heat.

## Calibration procedure

1. Assemble the oven in its operating configuration, attach the sensor and record initial temperature. The equipment profile applies to this arrangement of sensor, disk, insulation and load.
2. In one session, apply several limited power pulses or steps, recording heating, switch-off, overshoot and cooling. Set duration and limits after characterizing the operating range and response. Given the observed overshoot, avoid going straight to prolonged full-power heating at a high setpoint.
3. Start by recording data in two or three parts of the working range, then fit the parameters jointly. Separate recordings at every degree are unnecessary.
4. Verify the model with a separate recording excluded from the fit. Compare temperature, peak time and overshoot. The verification error determines whether the data is sufficient.
5. Save the parameters, tested range, prediction errors, raw CSV and load description. Accuracy outside the verified range remains unconfirmed.

Different ovens share the algorithm and file format, with individual physical parameters. Significant changes in the load, sensor, contact with the disk or insulation require checking or updating the equipment profile.

## Control and storage

With Profile On, the controller estimates stored heat and reduces average power in advance. The [MOC3063 power board](https://github.com/GrandFatherPikhto/HeatingTablePower) supports burst control, changing the on-time fraction with switching around the mains zero crossings. A dedicated calibration mode with a directly prescribed average power was not yet implemented at the time of these notes. The current GUI supports experimental heating programs with ramp/approach power limits and live telemetry.

The controller's heater outputs are logic-level control signals to the triac board. A software off command does not break the mains circuit if a power switch fails, so mains operation requires an independent temperature limiter.

Equipment models and process programs are stored separately. The first describes the oven's dynamic response, and the second defines warm-up, hold and cooldown stages. The same recipe can be used on different ovens with their respective models, provided the equipment can physically reach the required temperatures and rates.

## The 100–250 °C range and curve shape

This was the desired range of the first hot plate in the initial equipment profile, before validation. The firmware permits setpoints up to 250 °C and trips the outputs at 300 °C. Stored thermal energy can continue to raise temperature after the outputs switch off. The output cutoff does not remove that energy or establish a physical maximum temperature.

Two complete recordings from different operating modes contain temperature and switching time series. Use them jointly to fit a common dynamic model and then check it on an independent intermediate operating point. Two final temperatures alone cannot determine a nonlinear relationship. Linear interpolation of two Lead values remains an empirical approximation that has not been established for this setup and was not implemented.

For a single uniformly heated body, constant power P and linear losses k·(T−T_air), the model is:

```text
tau = C / k
T_inf = T_air + P / k
T(t) = T_inf + (T_start − T_inf) · exp(−t / tau)
t(T) = tau · ln[(T_inf − T_start) / (T_inf − T)]
```

The last equation describes heating from T_start to T below the equilibrium T_inf. The temperature curve itself is exponential, and the logarithm arises when solving for the time to reach a given temperature. Derivation: [First Order Model for a Single Heater](https://jckantor.github.io/cbe30338-book/notebooks/02.03-First-Order-Model-for-a-Single-Heater.html).

This is an approximation for our hot plate. Heater temperature differs from disk temperature, radiation losses depend on the fourth power of absolute temperature, and contact and convection parameters must be determined. --fit-profile fits these parameters and predicts warm-up, overshoot, and reheating numerically. One initial experiment does not determine universal coefficients. Fit new recordings jointly and validate independently.

The complete TOML including comments, measurements and reports stays on the PC. The STM32 needs the active coefficients, model identifier/version and validated range for standalone operation. MSET/MGET exchange physical coefficients, the enable flag, range and model identifier. Historically flash v7 stored the models, settings, PWM periods and up to eight programs with four stages each. At that time v6 could be read with an empty library, v5 retained models with a 2 s period, and v1–v4 loaded with Profile Off. Current firmware instead uses HT1 v5, schema 5 and flash v11 with a shared program-library budget. See [CONTROL_INTERFACE.md](CONTROL_INTERFACE.md). When reading the configuration, an appropriate TOML template on the PC preserves the equipment specifications and comments.
