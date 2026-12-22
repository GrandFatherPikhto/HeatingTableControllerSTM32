# HT1 thermal model commands and historical flash formats

*Читать на русском: [MODEL_PROTOCOL_ru.md](MODEL_PROTOCOL_ru.md)*

This document describes the model and settings commands (`GET2`/`SET2`/`MGET`/`MSET`/`MSET2`), which remain available in the current firmware, together with the historical flash layouts they used. The current firmware uses [HT1 v5, schema 5 and flash v11](CONTROL_INTERFACE.md); the C* commands there replace the historical program-library protocol. Flash records v9 and v10 migrate automatically; earlier records require reloading.

ASCII commands, 115200 baud, 8N1. As for GET/SET, each line ends with a space, a decimal CRC16/Modbus calculated over the ASCII body before that space, and CRLF. Request IDs are 0–65535. Lines are shorter than 192 bytes. Values are unsigned decimal integers.

```text
HT1 GET2 id crc
HT1 CONFIG2 id en1 min1 temp1 lead1 pwm1 en2 min2 temp2 lead2 pwm2 sound data crc
HT1 SET2 id en1 min1 temp1 lead1 pwm1 en2 min2 temp2 lead2 pwm2 sound data crc
HT1 MGET id channel crc
HT1 MODEL id channel enabled tag p0 p1 p2 p3 p4 p5 p6 p7 p8 p9 crc
HT1 MSET id channel enabled tag p0 p1 p2 p3 p4 p5 p6 p7 p8 p9 en1 min1 temp1 lead1 en2 min2 temp2 lead2 sound data crc
HT1 MSET2 id channel enabled tag p0 p1 p2 p3 p4 p5 p6 p7 p8 p9 en1 min1 temp1 lead1 pwm1 en2 min2 temp2 lead2 pwm2 sound data crc
HT1 OK id crc
HT1 ERR id reason crc
```

`channel` is 1 or 2, `enabled` enables Profile, and `tag` identifies the coefficients (Python uses CRC32 of ten little-endian uint32 values). These commands do not start or stop a session. MGET for an empty channel returns zero for enabled, tag and all model parameters.

| Parameter | Quantity | Scale |
|---|---|---|
| p0 | Disk heat capacity, J/K | ×1000 |
| p1 | Heater heat capacity, J/K | ×1000 |
| p2 | Heater-to-disk thermal conductance, W/K | ×10⁶ |
| p3 | Linear heater heat losses, W/K | ×10⁶ |
| p4 | Linear disk heat losses, W/K | ×10⁶ |
| p5 | Radiative disk heat losses, W/K⁴ | ×10¹⁵ |
| p6 | Heater power when on, W | ×1000 |
| p7 | Ambient air temperature, K | ×1000 |
| p8 | Minimum operating setpoint, °C | ×4 |
| p9 | Maximum operating setpoint, °C | ×4 |

Numerical limits are checked by `model_valid()` on the controller and `encode_model()` in Python. The setpoint range lies within 50–250 °C and has a nonzero width. Air temperature is −40 to 100 °C. Invalid values, numeric overflow or a setpoint outside the range return RANGE. An active session returns BUSY. A fault or an unhealthy LCD returns STATE.

`pwm1`/`pwm2` specify the PWM window in whole seconds, 1–10. GET2/SET2 add this field after Lead for each channel. MSET2 uses the extended settings after the existing model fields. GET/SET/MGET/MSET continue to work with the existing periods retained when using the legacy write commands.

MSET/MSET2 perform a single atomic write of the selected channel's model and all standard settings. The other channel's model is preserved. Range and CRC checks precede flash erase. An acknowledgement follows successful writing and readback. An identical repeated MSET skips flash erase. An interrupted write leaves the previous page readable. Python first checks MGET support, uses MSET2 and GET2 when `pwm_period_s` is present, and then compares settings and MGET values to the transmitted integers. Legacy GET/SET preserve the model coefficients.

### Historical flash layout

Flash v6 used 62 halfwords on the same two pages at 0x0800F800/0x0800FC00. Words 0–11 retained the v4 fields, followed by 23 words per model: enabled, two tag words, then two words for each p0…p9 (low word first). Words 58/59 held the channel PWM periods, and 60/61 held CRC and the commit marker. At that time v5 (60 words, CRC/commit at 58/59) could be read with the models retained and 2-second periods. v1–v4 loaded with empty disabled models and 2-second periods.

Flash v7 added a library of up to eight programs with four stages each, preserving the v6 model and setting fields. The record occupied 208 halfwords. It used PGET/PBEGIN/PSET/PCOMMIT and saved model/settings and program library as separate atomic operations. Ordinary SET/MSET preserved the library and selected Manual. See [PROGRAMS.md](PROGRAMS.md) for the current replacement format.

This description applies to model-based mode (stages with a zero cutoff delta). With Profile On, the firmware executes the physical model coefficients. The `cutoff_reference` table in TOML is reference information. The measured disk temperature corrects the hidden heater-temperature estimate, and the predicted maximum after power cutoff is computed numerically. The average-power controller accounts for thermal losses, setpoint error and the estimated heater temperature. Slow, bounded integral correction operates near the target. A predicted overshoot above the target by the configurable `coast_allowance_c` (default 2 °C) forces power to zero. Each PWM window energizes the heater for the computed number of 250 ms intervals and carries fractional remainder into the next window. Empty windows are possible at low power. The PWM period is used in both model-based mode and nonzero-cutoff mode. There is a 30-second observation interval with the output off after initialization. Raw readings continue to determine faults independently of the estimator. The CSV retained its 16 fields, including fault code 4 (Profile error).

## Interface for the newer GUI

[CONTROL_INTERFACE.md](CONTROL_INTERFACE.md) describes CAPS, STATUS, DIAG, the complete CBEGIN/CSET/CMODEL/CPROG/CSTEP/CCHECK/CAPPLY/CCOMMIT transaction, explicit persistence of the RAM configuration, selection and Arm/Start/Stop. At the time of the v7 interface, the old Python uploader used separate model/library write commands. Current clients use the C* commands for complete configuration uploads.

Data output Off disables CSV while command reception remains active. The communication timeout operates only for an explicit mode=1 start. Ordinary local and autonomous heating continue independently of USB connectivity.
