"""Versioned settings exchange with the heating controller over its existing UART."""

import math
from pathlib import Path
import secrets
import statistics
import time

if __package__:
    from .profile_io import load_profile, save_profile
else:
    from profile_io import load_profile, save_profile


LIMITS = {"minutes": (0, 999), "target_c": (30, 250), "lead_s": (0, 120)}
FIELDS = ("enabled", "minutes", "target_c", "lead_s")


def crc16(payload: bytes) -> int:
    crc = 0xFFFF
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def frame(payload: str) -> bytes:
    data = payload.encode("ascii")
    return data + f" {crc16(data)}\r\n".encode("ascii")


def exchange(stream, operation: str, values=(), timeout: float = 5):
    request_id = secrets.randbelow(65535) + 1
    payload = " ".join(map(str, ("HT1", operation, request_id, *values)))
    stream.write(frame(payload))
    stream.flush()
    pending = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = stream.read(min(stream.in_waiting or 1, 4096))
        pending.extend(chunk)
        while b"\n" in pending:
            raw, _, remainder = pending.partition(b"\n")
            pending = bytearray(remainder)
            if len(raw) > 1024 or not raw.startswith(b"HT1 "):
                continue
            try:
                data, checksum = raw.rstrip(b"\r").rsplit(b" ", 1)
                if crc16(data) != int(checksum):
                    continue
                parts = data.decode("ascii").split(" ")
                if int(parts[2]) != request_id:
                    continue
                if parts[1] == "ERR":
                    reasons = {"BUSY": "останови нагрев перед загрузкой настроек",
                               "STATE": "подтверди ошибку контроллера и проверь LCD",
                               "FLASH": "не удалось сохранить настройки во flash",
                               "CRC": "контроллер отклонил контрольную сумму",
                               "RANGE": "параметры вне разрешённого диапазона",
                               "FORMAT": "контроллер отклонил формат команды"}
                    reason = parts[3] if len(parts) > 3 else "UNKNOWN"
                    raise RuntimeError(reasons.get(reason, reason))
                if operation == "GET" and parts[1] == "CONFIG" and len(parts) == 13:
                    return [int(value) for value in parts[3:]]
                if operation == "SET" and parts[1] == "OK" and len(parts) == 3:
                    return None
            except (ValueError, IndexError, UnicodeError):
                continue
        if len(pending) > 1024:
            pending.clear()
    raise TimeoutError("нет ответа HT1: проверь новую прошивку, TX адаптера → J3.4 (RX) "
                       "и отсутствие других программ на этом порту")


def validate_value(key, value):
    if key in ("enabled", "sound", "data_output"):
        if type(value) is not bool:
            raise ValueError(f"{key} должен быть true/false")
    elif key in LIMITS:
        lower, upper = LIMITS[key]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"{key} должен быть целым числом {lower}–{upper}")
    else:
        raise ValueError(f"неизвестный параметр {key}")


def get_config(stream) -> dict:
    values = exchange(stream, "GET")
    config = {"version": 1, "channels": []}
    for channel in (1, 2):
        item = {"channel": channel}
        for key, value in zip(FIELDS, values[(channel - 1) * 4:channel * 4]):
            if key == "enabled":
                if value not in (0, 1):
                    raise ValueError("некорректный флаг enabled в ответе контроллера")
                value = bool(value)
            validate_value(key, value)
            item[key] = value
        config["channels"].append(item)
    for key, value in zip(("sound", "data_output"), values[8:]):
        if value not in (0, 1):
            raise ValueError(f"некорректный флаг {key} в ответе контроллера")
        config[key] = bool(value)
    return config


def _metadata(table, text_keys, positive_keys=(), temperature_keys=()):
    allowed = set(text_keys) | set(positive_keys) | set(temperature_keys)
    if not isinstance(table, dict) or set(table) - allowed:
        raise ValueError("неизвестные поля паспорта печи/нагревателя")
    for key, value in table.items():
        if key in text_keys:
            if not isinstance(value, str):
                raise ValueError(f"{key} должен быть строкой")
        elif type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{key} должен быть конечным числом")
        elif key in positive_keys and value <= 0:
            raise ValueError(f"{key} должен быть больше нуля")
        elif key in temperature_keys and value <= -273.15:
            raise ValueError(f"{key}: температура должна быть выше абсолютного нуля")


def validate_heating_points(points) -> None:
    """Validate the PC-side plan; firmware has no multi-stage program."""
    if not isinstance(points, list):
        raise ValueError("heating_points должен быть списком таблиц")
    for index, point in enumerate(points, 1):
        if not isinstance(point, dict) or set(point) - {"temperature_c", "minutes", "label"}:
            raise ValueError(f"точка прогрева {index}: неизвестные поля")
        temperature = point.get("temperature_c")
        if type(temperature) not in (int, float) or not math.isfinite(temperature):
            raise ValueError(f"точка прогрева {index}: temperature_c должна быть числом")
        if not 0 < temperature <= 1023.75:
            raise ValueError(f"точка прогрева {index}: temperature_c вне диапазона датчика")
        minutes = point.get("minutes", 0)
        if type(minutes) is not int or not 0 <= minutes <= LIMITS["minutes"][1]:
            raise ValueError(f"точка прогрева {index}: minutes должно быть 0–{LIMITS['minutes'][1]}")
        label = point.get("label", "")
        if not isinstance(label, str):
            raise ValueError(f"точка прогрева {index}: label должен быть строкой")


def validate_gui(section) -> None:
    """Machine-specific settings that travel with the oven file, not with firmware."""
    if not isinstance(section, dict) or set(section) - {"port", "baud", "csv"}:
        raise ValueError("неизвестные поля таблицы gui")
    port = section.get("port")
    if port is not None and (not isinstance(port, str) or not port.strip()):
        raise ValueError("gui.port должен быть непустой строкой")
    baud = section.get("baud")
    if baud is not None and (type(baud) is not int or not 0 < baud <= 10_000_000):
        raise ValueError("gui.baud должен быть положительным целым числом")
    csv_template = section.get("csv")
    if csv_template is not None:
        if not isinstance(csv_template, str) or not csv_template.strip():
            raise ValueError("gui.csv должен быть непустой строкой")
        if not csv_template.lower().endswith(".csv"):
            raise ValueError("gui.csv должен указывать на файл с расширением .csv")
        try:
            csv_template.format(oven="oven", id="oven-01", timestamp="20260101-000000")
        except (KeyError, IndexError, ValueError) as error:
            raise ValueError(f"gui.csv: недопустимый шаблон ({error})") from error


def validate_profile(profile: dict, *, allow_incomplete: bool = False) -> None:
    if not isinstance(profile, dict) or type(profile.get("version")) is not int or profile["version"] != 1:
        raise ValueError("нужен TOML/JSON-профиль version=1")
    if "thermal_model" in profile and not allow_incomplete:
        raise ValueError("Тепловую модель нельзя загрузить в прошивку HT1 с одним Lead; "
                         "для неё требуется регулятор по модели")
    if set(profile) - {"version", "channels", "sound", "data_output", "analysis", "oven",
                       "calibration", "thermal_model", "heating_points", "gui"}:
        raise ValueError("неизвестные поля профиля")
    if "oven" in profile:
        _metadata(profile["oven"], ("id", "name", "notes"), temperature_keys=("max_temp_c",))
        ceiling = profile["oven"].get("max_temp_c")
        if ceiling is not None and not 0 < ceiling <= 1023.75:
            raise ValueError("oven.max_temp_c: потолочная температура должна быть "
                             "в диапазоне (0, 1023.75] °C")
    if "heating_points" in profile:
        validate_heating_points(profile["heating_points"])
    if "gui" in profile:
        validate_gui(profile["gui"])
    if "calibration" in profile:
        calibration = profile["calibration"]
        if not isinstance(calibration, dict):
            raise ValueError("calibration должен быть таблицей")
        logs = calibration.get("source_logs", [])
        if not isinstance(logs, list) or any(not isinstance(path, str) for path in logs):
            raise ValueError("source_logs должен быть списком путей к CSV")
        _metadata({key: value for key, value in calibration.items() if key != "source_logs"},
                  ("status", "load_description", "notes", "date"),
                  temperature_keys=("ambient_c", "requested_min_c", "requested_max_c",
                                    "validated_min_c", "validated_max_c"))
        for prefix in ("requested", "validated"):
            lower, upper = calibration.get(f"{prefix}_min_c"), calibration.get(f"{prefix}_max_c")
            if lower is not None and upper is not None and lower >= upper:
                raise ValueError(f"{prefix}_min_c должен быть меньше {prefix}_max_c")
    analysis = profile.get("analysis")
    if analysis is not None and (not isinstance(analysis, dict)
                                 or (not allow_incomplete and analysis.get("complete") is not True)):
        raise ValueError("расчёт неполный: нужна запись отключения, пика и последующего остывания")
    channels = profile.get("channels", [])
    if not isinstance(channels, list) or len(channels) > 2:
        raise ValueError("channels должен содержать не более двух каналов")
    seen = set()
    for item in channels:
        if (not isinstance(item, dict) or type(item.get("channel")) is not int
                or item["channel"] not in (1, 2) or item["channel"] in seen):
            raise ValueError("нужны уникальные channel=1 или channel=2")
        seen.add(item["channel"])
        if set(item) - {"channel", "hardware", *FIELDS}:
            raise ValueError("неизвестные поля канала")
        if "hardware" in item:
            _metadata(item["hardware"], ("material", "sensor_mount", "sensor_node", "notes"),
                      ("disk_mass_kg", "heater_mass_kg", "rated_power_w", "specific_heat_j_kg_k",
                       "reference_voltage_v", "heater_resistance_ohm", "disk_diameter_m",
                       "disk_thickness_m", "exposed_area_m2", "emissivity"),
                      ("resistance_reference_c", "specific_heat_reference_c"))
            if item["hardware"].get("emissivity", 1) > 1:
                raise ValueError("emissivity должна быть в диапазоне (0, 1]")
        for key, value in item.items():
            if key not in ("channel", "hardware"):
                validate_value(key, value)
    for key in ("sound", "data_output"):
        if key in profile:
            validate_value(key, profile[key])


def upload_profile(stream, profile: dict) -> dict:
    validate_profile(profile)
    config = get_config(stream)
    for item in profile.get("channels", []):
        config["channels"][item["channel"] - 1].update({key: item[key] for key in FIELDS if key in item})
    for key in ("sound", "data_output"):
        if key in profile:
            config[key] = profile[key]
    values = [int(item[key]) for item in config["channels"] for key in FIELDS]
    values.extend((int(config["sound"]), int(config["data_output"])))
    exchange(stream, "SET", values)
    verified = get_config(stream)
    if verified != config:
        raise RuntimeError("прочитанные после записи настройки отличаются от отправленных")
    return verified


def describe_profile(profile: dict) -> None:
    validate_profile(profile, allow_incomplete=True)
    oven = profile.get("oven", {})
    print(f"Печь: {oven.get('name', 'без названия')}; ID: {oven.get('id', 'не задан')}")
    for item in profile.get("channels", []):
        hardware = item.get("hardware", {})
        print(f"H{item['channel']}: Lead={item.get('lead_s', 'не указан')} s")
        mass, cp = hardware.get("disk_mass_kg"), hardware.get("specific_heat_j_kg_k")
        if mass is not None and cp is not None:
            print(f"  Диск: {mass:g} kg, {hardware.get('material', 'материал не указан')}; "
                  f"C≈{mass * cp:.1f} J/K при cp≈{cp:g} J/(kg K).")
        resistance = hardware.get("heater_resistance_ohm")
        if resistance is not None:
            voltage = hardware.get("reference_voltage_v")
            if voltage is not None:
                print(f"  Оценка мощности: {voltage**2 / resistance:.1f} W при {voltage:g} V, "
                      f"R={resistance:g} Ohm.")
            else:
                print(f"  R={resistance:g} Ohm. Если U=220 V: {220**2 / resistance:.1f} W; "
                      f"если U=230 V: {230**2 / resistance:.1f} W. Напряжение не задано.")
    print("Масса, мощность и паспорт сохраняются на ПК. Текущая прошивка получает "
          "Enable/Time/Temp/Lead; тепловую модель эти поля пока не задают.")
    if "thermal_model" in profile:
        model = profile["thermal_model"]
        print(f"Тепловая модель: {model['kind']}; "
              f"независимая проверка пройдена: {model['independent_validation_passed']}")
        print(f"Точек расчётной поверхности упреждения: {len(model['cutoff_reference'])}")


def profile_from_analysis(events: list[dict], source: Path) -> dict:
    channels = []
    complete = True
    for channel in (1, 2):
        relevant = [event for event in events if event["channel"] == channel]
        estimates = []
        for event in relevant:
            rate = event["rate_at_cutoff_c_per_s"]
            if (not event["peak_confirmed"] or not event["thermostat_cutoff"]
                    or rate is None or rate <= 0.02):
                complete = False
                continue
            estimates.append(event["rise_after_cutoff_c"] / rate)
        if estimates:
            lead = math.ceil(statistics.median(estimates))
            if not 0 <= lead <= 120:
                complete = False
            else:
                channels.append({"channel": channel, "lead_s": lead})
    return {"version": 1, "channels": channels,
            "analysis": {"complete": complete and bool(channels), "source_csv": str(source),
                         "method": "observed rise after cutoff / rate at cutoff",
                         "note": "Начальная оценка для повторного опыта при той же нагрузке. "
                                 "Предполагается, что выход OFF действительно снимает питание.",
                         "events": events}}


