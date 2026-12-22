"""Versioned settings exchange with the heating controller over its existing UART."""

import math
import re
from pathlib import Path
import secrets
import statistics
import struct
import time
import zlib

if __package__:
    from .profile_io import load_profile, save_profile
else:
    from profile_io import load_profile, save_profile


LIMITS = {"minutes": (0, 999), "target_c": (50, 250), "lead_s": (0, 120), "pwm_period_s": (1, 10)}
FIELDS = ("enabled", "minutes", "target_c", "lead_s")
POWER_FIELDS = (*FIELDS, "pwm_period_s")
CONFIG_CAPACITY = 1024
CONFIG_BASE_BYTES = 130
PROGRAM_BYTES = 26
STEP_BYTES = 10
PROGRAM_COUNT = (CONFIG_CAPACITY - CONFIG_BASE_BYTES) // (PROGRAM_BYTES + STEP_BYTES)
PROGRAM_STEPS = (CONFIG_CAPACITY - CONFIG_BASE_BYTES - PROGRAM_BYTES) // STEP_BYTES
PROGRAM_NAME = re.compile(r"[A-Za-z0-9_-]{1,12}\Z")
MODEL_FIELDS = (
    ("disk_capacity_j_k", 1e3, 1000, 50000000),
    ("heater_capacity_j_k", 1e3, 20000, 50000000),
    ("contact_w_k", 1e6, 1000, 500000000),
    ("heater_loss_w_k", 1e6, 0, 100000000),
    ("disk_convection_w_k", 1e6, 0, 100000000),
    ("disk_radiation_w_k4", 1e15, 0, 10000000),
    ("input_power_w", 1e3, 1000, 20000000),
    ("reference_ambient_c", 1e3, 233150, 373150),
    ("control_min_c", 4, 200, 1000),
    ("control_max_c", 4, 200, 1000),
)
CONTROL_PROTOCOL = 5
CONFIGURATION_SCHEMA = 5
TRIP_C = 300
FEATURE_STATE = 1
FEATURE_DIAG = 2
FEATURE_BUNDLE = 4
FEATURE_RAM = 8
FEATURE_CONTROL = 16
FEATURE_LINK = 32
FEATURE_TUNING = 64
FEATURE_PACKED = 128
TUNING_DEFAULTS = {
    "heater_response_s": 15, "integral_time_s": 300, "coast_allowance_c": 2.0,
}
RAMP_DEFAULTS = {"max_power_pct": 100, "ramp_cutoff_delta_c": 0, "approach_power_pct": 20}
TUNING_LIMITS = {
    "max_power_pct": (1, 100), "ramp_cutoff_delta_c": (0, 200),
    "approach_power_pct": (0, 100), "heater_response_s": (5, 120),
    "integral_time_s": (0, 3600), "coast_allowance_c": (0, 10),
}


def normalize_control(control=None):
    if control is None:
        control = {}
    if not isinstance(control, dict) or set(control) - TUNING_DEFAULTS.keys():
        raise ValueError("programs.control: неизвестные параметры регулирования")
    values = {**TUNING_DEFAULTS, **control}
    for key, value in values.items():
        low, high = TUNING_LIMITS[key]
        valid_type = type(value) in (int, float) if key == "coast_allowance_c" else type(value) is int
        if not valid_type or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"programs.control.{key}: допустимо {low}–{high}")
        if key == "coast_allowance_c" and value * 4 != int(value * 4):
            raise ValueError("coast_allowance_c: нужен шаг 0.25 °C")
    return values


def tuning_wire(program):
    values = normalize_control(program.get("control"))
    return [int(values[key] * (4 if key == "coast_allowance_c" else 1))
            for key in TUNING_DEFAULTS]

CAPS_FIELDS = (
    "protocol", "schema", "min_c", "max_c", "trip_c", "channels", "program_max",
    "steps_max", "name_len", "rx_limit", "tx_limit", "lease_min_ms", "lease_max_ms",
    "features", "config_capacity", "config_base_bytes", "program_bytes", "step_bytes",
)
CONFIG_STATE_FIELDS = (
    "revision", "active_hash", "saved_hash", "dirty", "ram", "token", "received_mask",
)
STATUS_FIELDS = (
    "running", "run_sequence", "run_session", "last_session", "mode", "lease_left_ms",
    "selected", "stage", "phase", "hold_ms", "remaining_ms", "fault", "fault_channel",
    "lcd_ok", "stop_reason",
)
DIAG_FIELDS = (
    "raw_q", "feedback_q", "heater_q", "coast_peak_q", "rate_q1000", "target_q",
    "power_permille", "output", "model_enabled", "model_ready", "model_tag",
)
class LinkResultUnknown(RuntimeError):
    """CAPPLY/CCOMMIT may have executed, so CSTATE must decide what happened."""


ERROR_REASONS = {
    "BUSY": "останови нагрев перед загрузкой настроек",
    "STATE": "подтверди ошибку контроллера и проверь LCD",
    "FLASH": "не удалось сохранить настройки во flash",
    "CRC": "контроллер отклонил контрольную сумму",
    "RANGE": "параметры вне разрешённого диапазона",
    "FORMAT": "контроллер отклонил формат команды",
    "TOKEN": "нет такой незавершённой загрузки либо она истекла",
    "INCOMPLETE": "переданы не все обязательные объекты набора",
    "STALE": "конфигурация изменилась, начни загрузку заново",
    "HASH": "CRC32 набора не совпал с переданным",
    "SESSION": "неверный сеанс или изменённые параметры повторного START",
    "MEMORY": "набор превышает доступную память контроллера",
    "RAM": "старая изменяющая команда запрещена при активном RAM-наборе",
}
PROGRAM_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")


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


def decode_reply(operation: str, parts: list[str]):
    """Parse one CRC-valid HT1 reply; ValueError means it belongs to someone else."""
    if parts[1] == "ERR":
        reason = parts[3] if len(parts) > 3 else "UNKNOWN"
        raise RuntimeError(ERROR_REASONS.get(reason, reason))
    if operation == "GET" and parts[1] == "CONFIG" and len(parts) == 13:
        return [int(value) for value in parts[3:]]
    if operation == "GET2" and parts[1] == "CONFIG2" and len(parts) == 15:
        return [int(value) for value in parts[3:]]
    if operation == "SGET" and parts[1] == "STEP" and len(parts) == 5 + len(STEP_FIELDS):
        return [int(value) for value in parts[3:]]
    if operation == "PGET" and parts[1] in ("PBANK", "PROGRAM"):
        return parts[3:]
    if operation == "MGET" and parts[1] == "MODEL" and len(parts) == 16:
        return [int(value) for value in parts[3:]]
    if operation == "INFO" and parts[1] == "CAPS" and len(parts) >= 17:
        return [int(value) for value in parts[3:]]
    if operation == "CSTATE" and parts[1] == "CONFIGSTATE" and len(parts) == 3 + len(CONFIG_STATE_FIELDS):
        return [int(value) for value in parts[3:]]
    if operation == "STATUS" and parts[1] == "STATE" and len(parts) == 3 + len(STATUS_FIELDS):
        return [int(value) for value in parts[3:]]
    if operation == "DIAG" and parts[1] == "DIAG" and len(parts) == 4 + len(DIAG_FIELDS):
        return [int(value) for value in parts[3:]]
    if operation == "CCHECK" and parts[1] == "DRAFT" and len(parts) == 6:
        return [int(value) for value in parts[3:]]
    if operation == "ARM" and parts[1] == "ARMED" and len(parts) == 7:
        return [int(value) for value in parts[3:]]
    if operation in ("SET", "MSET", "SET2", "MSET2", "PBEGIN", "PSET", "PCOMMIT",
                     "CBEGIN", "CSET", "CMODEL", "CPROG", "CSTEP", "CAPPLY", "CCOMMIT",
                     "CSAVE", "CRESTORE", "CABORT", "SELECT", "START", "STOP") \
            and parts[1] == "OK" and len(parts) == 3:
        return None
    raise ValueError("ответ не соответствует операции")


def exchange(stream, operation: str, values=(), timeout: float = 5, *, diagnostics=None):
    request_id = secrets.randbelow(65535) + 1
    payload = " ".join(map(str, ("HT1", operation, request_id, *values)))
    stream.write(frame(payload))
    stream.flush()
    pending = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = stream.read(min(stream.in_waiting or 1, 4096))
        if diagnostics is not None:
            diagnostics["received_bytes"] = diagnostics.get("received_bytes", 0) + len(chunk)
        pending.extend(chunk)
        while b"\n" in pending:
            raw, _, remainder = pending.partition(b"\n")
            pending = bytearray(remainder)
            if diagnostics is not None and raw[:1].isdigit() and len(raw.split(b",")) == 16:
                diagnostics["telemetry_rows"] = diagnostics.get("telemetry_rows", 0) + 1
            if len(raw) > 1024 or not raw.startswith(b"HT1 "):
                continue
            try:
                data, checksum = raw.rstrip(b"\r").rsplit(b" ", 1)
                if crc16(data) != int(checksum):
                    continue
                parts = data.decode("ascii").split(" ")
                if int(parts[2]) != request_id:
                    continue
                try:
                    return decode_reply(operation, parts)
                except ValueError:
                    continue
                except IndexError:
                    continue
            except (UnicodeError, ValueError, IndexError):
                continue
        if len(pending) > 1024:
            pending.clear()
    raise TimeoutError(f"нет ответа HT1 {operation}: проверь новую прошивку, TX адаптера → J3.4 (RX) "
                       "и отсутствие других программ на этом порту. "
                       "Проверка из scripts: .venv/bin/python read_telemetry.py --probe")


def probe_link(stream, channel=1, *, timeout=2) -> dict:
    """Read-only protocol diagnostics; never send SET/MSET or start heating."""
    result = {"received_bytes": 0, "telemetry_rows": 0, "get_ok": False, "mget_ok": False}
    for operation, values, key in (("GET", [], "get_ok"), ("MGET", [channel], "mget_ok")):
        try:
            exchange(stream, operation, values, timeout=timeout, diagnostics=result)
            result[key] = True
        except (TimeoutError, RuntimeError) as error:
            result[key.removesuffix("_ok") + "_error"] = str(error)
    if result["get_ok"] and result["mget_ok"]:
        result["message"] = "Обмен в обе стороны работает; прошивка поддерживает загрузку модели."
    elif result["get_ok"]:
        result["message"] = "GET отвечает, MGET не отвечает: проверь прошивку с пунктом Profile."
    elif result["mget_ok"]:
        result["message"] = "MGET отвечает; поддержку модели подтвердили, но ответ GET не получен. Повтори проверку."
    elif result["received_bytes"]:
        result["message"] = ("Данные от устройства поступают, но приём команд не подтверждён. "
                             "Проверь TX адаптера → J3.4 (PA10), GND и прошивку.")
    else:
        result["message"] = "Данные не получены: проверь порт, подключение и питание контроллера."
    return result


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


def get_config(stream, *, extended=False, timeout=5) -> dict:
    fields = POWER_FIELDS if extended else FIELDS
    stride = len(fields)
    values = exchange(stream, "GET2" if extended else "GET", timeout=timeout)
    config = {"version": 1, "channels": []}
    for channel in (1, 2):
        item = {"channel": channel}
        for key, value in zip(fields, values[(channel - 1) * stride:channel * stride]):
            if key == "enabled":
                if value not in (0, 1):
                    raise ValueError("некорректный флаг enabled в ответе контроллера")
                value = bool(value)
            validate_value(key, value)
            item[key] = value
        config["channels"].append(item)
    for key, value in zip(("sound", "data_output"), values[2 * stride:]):
        if value not in (0, 1):
            raise ValueError(f"некорректный флаг {key} в ответе контроллера")
        config[key] = bool(value)
    return config


def info(stream, *, timeout=2) -> dict:
    """HT1 INFO: capabilities instead of guessing support from firmware version."""
    values = exchange(stream, "INFO", timeout=timeout)
    if len(values) not in (14, len(CAPS_FIELDS)):
        raise ValueError("Некорректный ответ CAPS")
    return dict(zip(CAPS_FIELDS, values))


def require_capabilities(caps: dict, features: int = 0) -> None:
    if caps.get("protocol") != CONTROL_PROTOCOL:
        raise RuntimeError(f"Прошивка не поддерживает CONTROL_INTERFACE v{CONTROL_PROTOCOL}: "
                           f"получен protocol={caps.get('protocol')}")
    if caps.get("schema") != CONFIGURATION_SCHEMA:
        raise RuntimeError(f"Неизвестная схема набора: {caps.get('schema')}")
    missing = features & ~int(caps.get("features", 0))
    if missing:
        raise RuntimeError(f"Прошивка не поддерживает возможности: {missing}")


def config_state(stream, *, timeout=2) -> dict:
    values = exchange(stream, "CSTATE", timeout=timeout)
    if len(values) != len(CONFIG_STATE_FIELDS):
        raise ValueError("Некорректный ответ CONFIGSTATE")
    return dict(zip(CONFIG_STATE_FIELDS, values))


def status(stream, *, timeout=2) -> dict:
    values = exchange(stream, "STATUS", timeout=timeout)
    if len(values) != len(STATUS_FIELDS):
        raise ValueError("Некорректный ответ STATE")
    return dict(zip(STATUS_FIELDS, values))


def require_stopped(state: dict) -> None:
    if state["running"]:
        raise RuntimeError(ERROR_REASONS["BUSY"])
    if state["fault"] or not state["lcd_ok"]:
        raise RuntimeError(ERROR_REASONS["STATE"])


def diag(stream, channel: int, *, timeout=2) -> dict:
    if channel not in (1, 2):
        raise ValueError("канал должен быть 1 или 2")
    values = exchange(stream, "DIAG", [channel], timeout=timeout)
    if len(values) != 1 + len(DIAG_FIELDS):
        raise ValueError("Некорректный ответ DIAG")
    reported = values[0]
    if reported != channel:
        raise ValueError(f"ответ DIAG относится к каналу {reported}, запрошен {channel}")
    result = dict(zip(DIAG_FIELDS, values[1:]))
    result["channel"] = reported
    for key in ("raw", "feedback", "heater", "coast_peak"):
        raw = result[f"{key}_q"]
        result[f"{key}_c"] = None if raw < 0 else raw / 4
    result["rate_c_s"] = result["rate_q1000"] / 4000
    result["target_c"] = result["target_q"] / 4
    result["model_enabled"] = bool(result["model_enabled"])
    result["model_ready"] = bool(result["model_ready"])
    return result


def read_bundle(stream, *, caps=None, timeout=2, retries=3) -> dict:
    """Consistent snapshot of settings, both models and the whole program bank."""
    caps = caps if caps is not None else info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_STATE | FEATURE_PACKED)
    for _ in range(retries):
        before = config_state(stream, timeout=timeout)
        config = get_config(stream, extended=True, timeout=timeout)
        models = {}
        for channel in (1, 2):
            wire = get_model(stream, channel, timeout=timeout)
            models[channel] = decode_model(channel, wire) if any(wire) else None
        bank = read_programs(stream, timeout=timeout, include_control=bool(caps["features"] & FEATURE_TUNING))
        after = config_state(stream, timeout=timeout)
        if (before["revision"], before["active_hash"]) == (after["revision"], after["active_hash"]):
            break
    else:
        raise RuntimeError("Конфигурация меняется во время чтения; повтори позже")
    result = dict(config)
    result.update(bank)
    result["models"] = models
    for channel in (1, 2):
        if models[channel] is not None:
            result["thermal_model"] = models[channel]
            break
    result["caps"] = caps
    result["state"] = after
    return result


def upload_bundle(stream, profile: dict, *, mode: str = "save", caps=None, timeout=5) -> dict:
    """CBEGIN..CCOMMIT: one atomic set of settings, both models and all programs."""
    if mode not in ("apply", "save"):
        raise ValueError("режим должен быть apply или save")
    validate_profile(profile)
    validate_bundle_targets(profile)
    caps = caps if caps is not None else info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_BUNDLE | FEATURE_PACKED | FEATURE_TUNING | (FEATURE_RAM if mode == "apply" else 0))
    require_stopped(status(stream, timeout=timeout))
    state = config_state(stream, timeout=timeout)
    channels, sound, data_output = configuration_values(profile)
    models = wire_models(profile)
    programs = wire_programs(profile.get("programs", []))
    schema = CONFIGURATION_SCHEMA
    if program_memory(programs) > caps.get("config_capacity", CONFIG_CAPACITY):
        raise ValueError(ERROR_REASONS["MEMORY"])
    expected = bundle_crc(profile)
    token = secrets.randbelow(0xFFFFFFFF) + 1
    commit_started = False
    reconciled = False
    try:
        exchange(stream, "CBEGIN", [token, schema, len(programs),
                                    state["revision"]], timeout=timeout)
        settings = [item[key] for item in channels for key in POWER_FIELDS]
        exchange(stream, "CSET", [token, *settings, int(sound), int(data_output)], timeout=timeout)
        for channel in (1, 2):
            exchange(stream, "CMODEL", [token, channel, *models[channel]], timeout=timeout)
        for slot, program in enumerate(programs, 1):
            values = [token, slot, program["name"], program["channel"],
                      program["pwm_period_s"], len(program["steps"]), *tuning_wire(program)]
            exchange(stream, "CPROG", values, timeout=timeout)
            for index, step in enumerate(program["steps"], 1):
                exchange(stream, "CSTEP", [token, slot, index, *[step[key] for key in STEP_FIELDS]], timeout=timeout)
        draft_token, draft_hash, mask = exchange(stream, "CCHECK", [token], timeout=timeout)
        if draft_token != token or draft_hash != expected:
            raise RuntimeError(ERROR_REASONS["HASH"] + f": устройство {draft_hash}, ПК {expected}")
        required_mask = (1 << (3 + len(programs))) - 1
        if mask != required_mask:
            raise RuntimeError(ERROR_REASONS["INCOMPLETE"] + f": маска {mask}")
        commit_started = True
        try:
            exchange(stream, "CAPPLY" if mode == "apply" else "CCOMMIT",
                     [token, expected], timeout=timeout)
        except (TimeoutError, OSError) as error:
            if getattr(stream, "interrupted", False):
                raise
            try:
                final = config_state(stream, timeout=1)
            except (TimeoutError, RuntimeError, ValueError, OSError) as read_error:
                raise LinkResultUnknown(
                    "финальная команда набора отправлена, подтверждение и CSTATE недоступны; "
                    f"состояние неизвестно: {read_error}") from error
            if final["active_hash"] != expected or (
                    mode == "save" and final["saved_hash"] != expected):
                raise LinkResultUnknown(
                    "финальная команда набора отправлена, подтверждение потеряно, "
                    "CSTATE не подтверждает набор; состояние неизвестно") from error
            reconciled = True
        except RuntimeError:
            if getattr(stream, "interrupted", False):
                raise
            # An explicit ERR means the controller rejected the final command.
            commit_started = False
            raise
        try:
            final = config_state(stream, timeout=timeout)
            if final["active_hash"] != expected:
                raise RuntimeError("Активный набор не совпал с отправленным")
            if mode == "save" and final["saved_hash"] != expected:
                raise RuntimeError("Сохранённый набор не совпал с отправленным")
            saved = read_programs(stream, timeout=timeout, include_control=bool(caps["features"] & FEATURE_TUNING))
            if saved["programs"] != programs:
                raise RuntimeError("Прочитанные программы отличаются от отправленных")
        except (TimeoutError, RuntimeError, ValueError, OSError) as error:
            if getattr(stream, "interrupted", False):
                raise
            raise LinkResultUnknown(
                "финальная команда набора отправлена, но состояние не удалось доказать; "
                f"проверь CSTATE и фактический набор: {error}") from error
        result = {"hash": expected, "state": final, "programs": programs,
                  "selected_program": saved["selected_program"], "caps": caps}
        if reconciled:
            result["ack"] = False
            result["reconciled"] = True
        return result
    finally:
        if not commit_started and not getattr(stream, "interrupted", False):
            try:
                exchange(stream, "CABORT", [token], timeout=1)
            except (TimeoutError, RuntimeError, ValueError, OSError):
                pass


def stop_session(stream, *, timeout=2, caps=None) -> dict:
    """Send STOP first; ACK and the following STATUS are verified separately."""
    if caps is not None:
        require_capabilities(caps, FEATURE_CONTROL)
    acked = False
    ack_error = None
    try:
        exchange(stream, "STOP", timeout=timeout)
        acked = True
    except (TimeoutError, RuntimeError, ValueError, OSError) as error:
        if getattr(stream, "interrupted", False):
            raise
        ack_error = str(error)
    status_error = None
    state = None
    try:
        state = status(stream, timeout=timeout)
    except (TimeoutError, RuntimeError, ValueError, OSError) as error:
        if getattr(stream, "interrupted", False):
            raise
        status_error = str(error)
    if state is None:
        return {"ack": acked, "verified": False, "running": None,
                "status": None, "error": status_error or ack_error}
    result = dict(state)
    result.update({"ack": acked, "verified": True, "status": state})
    if ack_error:
        result["ack_error"] = ack_error
    return result


def select_program(stream, slot: int, *, timeout=5, expected_hash=None, caps=None) -> dict:
    if type(slot) is not int or not 0 <= slot <= PROGRAM_COUNT:
        raise ValueError("slot: 0 или номер программы 1–8")
    caps = caps if caps is not None else info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_CONTROL)
    require_stopped(status(stream, timeout=timeout))
    state = config_state(stream, timeout=timeout)
    if expected_hash is not None and state["active_hash"] != expected_hash:
        raise RuntimeError("STALE: активный набор изменился; повтори выбор после синхронизации")
    exchange(stream, "SELECT", [slot, state["revision"], state["active_hash"]], timeout=timeout)
    return {"state": config_state(stream, timeout=timeout),
            "status": status(stream, timeout=timeout)}


def start_program(stream, profile: dict, name: str, *, timeout=5, caps=None) -> dict:
    """One explicit user action: prepare a frozen bundle in RAM, select and start.

    Never saves flash, stops a running session, or repeats ARM/START on reconnect.
    The existing controller executes the program autonomously (mode=0).
    """
    validate_profile(profile)
    validate_bundle_targets(profile)
    programs = wire_programs(profile.get("programs", []))
    slot = next((i for i, p in enumerate(programs, 1) if p["name"] == name), None)
    if slot is None:
        raise ValueError("Для запуска выбери программу из текущего набора")
    expected = bundle_crc(profile)
    caps = caps if caps is not None else info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_STATE | FEATURE_CONTROL)
    require_stopped(status(stream, timeout=timeout))
    initial = config_state(stream, timeout=timeout)
    uploaded = initial["active_hash"] != expected

    def check_interrupted():
        if getattr(stream, "interrupted", False):
            raise RuntimeError("Запуск отменён командой STOP")

    check_interrupted()
    if uploaded:
        upload_bundle(stream, profile, mode="apply", caps=caps, timeout=timeout)
    check_interrupted()
    selected = select_program(stream, slot, expected_hash=expected, caps=caps, timeout=timeout)
    require_stopped(selected["status"])
    if selected["status"]["selected"] != slot or selected["state"]["active_hash"] != expected:
        raise RuntimeError("STALE: выбранная программа изменилась перед запуском")
    bundle = read_bundle(stream, caps=caps, timeout=timeout)
    if bundle["state"]["active_hash"] != expected or bundle["selected_program"] != slot:
        raise RuntimeError("STALE: активный набор изменился перед запуском")
    check_interrupted()
    state = bundle["state"]
    token, revision, active_hash, last_session = exchange(
        stream, "ARM", [state["revision"], expected], timeout=timeout)
    if (not 0 < token <= 0xFFFFFFFF or revision != state["revision"]
            or active_hash != expected or not 0 <= last_session < 0xFFFFFFFF):
        raise RuntimeError("Некорректный или устаревший ответ ARMED; запуск отменён")
    session = last_session + 1
    check_interrupted()
    acked = True
    try:
        # Exactly one transmission. A lost ACK is reconciled by reading state,
        # never by silently issuing another ARM/START.
        exchange(stream, "START", [token, session, 0, 0], timeout=timeout)
    except (TimeoutError, OSError):
        check_interrupted()
        acked = False
    try:
        current = status(stream, timeout=timeout)
        final = config_state(stream, timeout=timeout)
        if (current["run_session"] != session or current["selected"] != slot
                or final["active_hash"] != expected):
            raise RuntimeError("Состояние не подтверждает запуск выбранной программы")
    except (TimeoutError, RuntimeError, ValueError, OSError) as error:
        check_interrupted()
        raise LinkResultUnknown(
            "START отправлена, но результат запуска не подтверждён; "
            "не повторяй запуск до чтения состояния контроллера") from error
    bundle["state"] = final
    bundle["selected_program"] = current["selected"]
    return {"hash": expected, "state": final, "status": current, "bundle": bundle,
            "program_name": name, "session": session, "uploaded": uploaded,
            "ack": acked, "reconciled": not acked, "caps": caps}


def save_active(stream, *, timeout=5) -> dict:
    caps = info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_RAM)
    require_stopped(status(stream, timeout=timeout))
    state = config_state(stream, timeout=timeout)
    exchange(stream, "CSAVE", [state["revision"], state["active_hash"]], timeout=timeout)
    return config_state(stream, timeout=timeout)


def restore_saved(stream, *, timeout=5) -> dict:
    caps = info(stream, timeout=timeout)
    require_capabilities(caps, FEATURE_RAM)
    require_stopped(status(stream, timeout=timeout))
    state = config_state(stream, timeout=timeout)
    exchange(stream, "CRESTORE", [state["revision"], state["active_hash"]], timeout=timeout)
    return config_state(stream, timeout=timeout)


def abort_upload(stream, token: int, *, timeout=2) -> None:
    exchange(stream, "CABORT", [token], timeout=timeout)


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
            csv_template.format(oven="oven", id="oven-01", target_c="100",
                                timestamp="20260101-000000")
        except (KeyError, IndexError, ValueError) as error:
            raise ValueError(f"gui.csv: недопустимый шаблон ({error})") from error


def normalize_programs(programs, *, keep_id: bool = True) -> list[dict]:
    if not isinstance(programs, list):
        raise ValueError("programs: нужен список программ")
    result, names, ids = [], set(), set()
    for program in programs:
        if not isinstance(program, dict) or set(program) - {"name", "channel", "pwm_period_s", "steps", "id", "control", "trip_c"}:
            raise ValueError("programs: неизвестные поля программы")
        name = program.get("name")
        if not isinstance(name, str) or not PROGRAM_NAME.fullmatch(name) or name in names:
            raise ValueError("programs.name: уникальное имя из 1–12 латинских букв, цифр, _ или -")
        names.add(name)
        program_id = program.get("id")
        if program_id is not None:
            if not isinstance(program_id, str) or not PROGRAM_ID.fullmatch(program_id):
                raise ValueError("programs.id: нужен UUID v4 в нижнем регистре")
            if program_id in ids:
                raise ValueError("programs.id: повторяющийся UUID")
            ids.add(program_id)
        channel, period = program.get("channel", 1), program.get("pwm_period_s", 2)
        if type(channel) is not int or channel not in (1, 2):
            raise ValueError("programs.channel: нужен канал 1 или 2")
        validate_value("pwm_period_s", period)
        steps = program.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("programs.steps: нужна хотя бы одна ступень")
        legacy_trip = program.get("trip_c", TRIP_C)
        if type(legacy_trip) is not int or not LIMITS["target_c"][0] < legacy_trip <= TRIP_C:
            raise ValueError(f"{name}: недопустимая аварийная температура")
        clean_steps = []
        for i, step in enumerate(steps):
            step = normalize_step(step, default_trip=legacy_trip)
            if step["hold_min"] == 0 and i + 1 < len(steps):
                raise ValueError("Бесконечная выдержка hold_min=0 допустима только последней")
            clean_steps.append(step)
        clean = {"name": name, "channel": channel, "pwm_period_s": period, "steps": clean_steps}
        control = normalize_control(program.get("control"))
        if control != TUNING_DEFAULTS:
            clean["control"] = control
        if keep_id and program_id is not None:
            clean = {"id": program_id, **clean}
        result.append(clean)
    if program_memory(result) > CONFIG_CAPACITY:
        raise ValueError(ERROR_REASONS["MEMORY"] + f": {program_memory(result)} / {CONFIG_CAPACITY} байт")
    return result


def wire_programs(programs) -> list[dict]:
    """Firmware representation: PC-only id and future notes never reach the wire."""
    return [{key: value for key, value in program.items() if key != "id"}
            for program in normalize_programs(programs)]


def configuration_values(profile: dict) -> tuple[list[dict], bool, bool]:
    """Both channels plus sound/data, with firmware defaults for omitted fields."""
    by_channel = {item["channel"]: item for item in profile.get("channels", [])}
    channels = []
    for number in (1, 2):
        item = by_channel.get(number, {})
        base = {"enabled": False, "minutes": 0, "target_c": 100, "lead_s": 0, "pwm_period_s": 2}
        base.update({key: item[key] for key in POWER_FIELDS if key in item})
        for key in POWER_FIELDS:
            validate_value(key, base[key])
        channels.append({key: int(base[key]) for key in POWER_FIELDS})
    sound = profile.get("sound", True)
    data_output = profile.get("data_output", False)
    validate_value("sound", sound)
    validate_value("data_output", data_output)
    return channels, int(sound), int(data_output)


def wire_models(profile: dict) -> dict[int, list[int]]:
    """Two CMODEL payloads; a channel without a fitted model is sent as zeros."""
    result = {1: [0] * 12, 2: [0] * 12}
    if "thermal_model" in profile:
        channel, values = encode_model(profile)
        result[channel] = values
    models = profile.get("models", {})
    if not isinstance(models, dict):
        raise ValueError("models: нужны модели по ключам 1 и 2")
    seen = set()
    for key, model in models.items():
        if str(key) not in ("1", "2") or int(key) in seen:
            raise ValueError("models: нужны уникальные ключи 1 и 2")
        channel = int(key)
        seen.add(channel)
        if model is None:
            result[channel] = [0] * 12
        else:
            encoded_channel, values = encode_model({"thermal_model": model})
            if encoded_channel != channel:
                raise ValueError("models: ключ не совпадает с каналом модели")
            result[channel] = values
    return result


STEP_FIELDS = ("target_c", "hold_min", *RAMP_DEFAULTS, "trip_c")


def normalize_step(step, *, default_trip=TRIP_C):
    if not isinstance(step, dict) or set(step) - set(STEP_FIELDS) or not {"target_c", "hold_min"} <= step.keys():
        raise ValueError("Ступени нужны температура, выдержка и параметры разгона")
    values = {**RAMP_DEFAULTS, "trip_c": default_trip, **step}
    validate_value("target_c", values["target_c"])
    validate_value("minutes", values["hold_min"])
    trip = values["trip_c"]
    if type(trip) is not int or not values["target_c"] < trip <= TRIP_C:
        raise ValueError(f"Аварийная температура ступени должна быть выше цели и не выше {TRIP_C} °C")
    for key in RAMP_DEFAULTS:
        low, high = TUNING_LIMITS[key]
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(f"steps.{key}: допустимо {low}–{high}")
    if values["approach_power_pct"] > values["max_power_pct"]:
        raise ValueError("Мощность подхода не должна превышать мощность разгона")
    return {key: values[key] for key in STEP_FIELDS}


def program_memory(programs):
    return CONFIG_BASE_BYTES + PROGRAM_BYTES * len(programs) + STEP_BYTES * sum(len(p["steps"]) for p in programs)


def bundle_words(profile):
    channels, sound, data = configuration_values(profile)
    programs = wire_programs(profile.get("programs", []))
    words = [11, 0, program_memory(programs)//2, int(sound), int(data), len(programs), 0]
    words.extend(item[key] for item in channels for key in POWER_FIELDS)
    for values in wire_models(profile).values():
        words.append(values[0])
        for value in values[1:]:
            words.extend((value & 65535, value >> 16))
    for p in programs:
        words.extend(struct.unpack("<7H", p["name"].encode("ascii").ljust(14, b"\0")))
        words.extend((p["channel"], p["pwm_period_s"], len(p["steps"]), *tuning_wire(p)))
        for step in p["steps"]:
            words.append(step["target_c"] | ((TRIP_C - step["trip_c"]) << 8))
            words.extend(step[key] for key in STEP_FIELDS[1:-1])
    return words


def bundle_crc(profile):
    words = bundle_words(profile)
    return zlib.crc32(struct.pack(f"<{len(words)-2}H", *words[2:]))


def validate_bundle_targets(profile: dict) -> None:
    """Every channel target and program step must fit the loaded model range."""
    channels, _, _ = configuration_values(profile)
    models = wire_models(profile)
    ranges = {}
    for channel, values in models.items():
        if any(values):
            model = decode_model(channel, values)
            ranges[channel] = (model["control_min_c"], model["control_max_c"])
        else:
            ranges[channel] = LIMITS["target_c"]
    for number, item in enumerate(channels, 1):
        if item["enabled"]:
            low, high = ranges[number]
            if not low <= item["target_c"] <= high:
                raise ValueError(f"H{number}: цель {item['target_c']} вне диапазона модели {low:g}–{high:g} °C")
    for program in wire_programs(profile.get("programs", [])):
        if not models[program["channel"]][0]:
            raise ValueError(f"{program['name']}: для настроек регулирования включи тепловую модель канала")
        low, high = ranges[program["channel"]]
        for step in program["steps"]:
            if not low <= step["target_c"] <= high:
                raise ValueError(f"{program['name']}: цель {step['target_c']} вне диапазона "
                                 f"модели {low:g}–{high:g} °C")


def read_programs(stream, *, timeout=5, include_control=True):
    count, selected = map(int, exchange(stream, "PGET", [0], timeout=timeout))
    if not 0 <= selected <= count <= PROGRAM_COUNT:
        raise ValueError("Некорректное число программ")
    programs = []
    for slot in range(1, count+1):
        values = exchange(stream, "PGET", [slot], timeout=timeout)
        if len(values) != 8 or int(values[0]) != slot:
            raise ValueError("Некорректный заголовок PROGRAM")
        n = int(values[4])
        if not 1 <= n <= PROGRAM_STEPS:
            raise ValueError("Некорректное число ступеней")
        steps = []
        for index in range(1, n+1):
            step = exchange(stream, "SGET", [slot, index], timeout=timeout)
            if len(step) != 8 or step[:2] != [slot, index]:
                raise ValueError("Некорректный ответ STEP")
            steps.append(dict(zip(STEP_FIELDS, step[2:])))
        control = dict(zip(TUNING_DEFAULTS, map(int, values[5:8])))
        control["coast_allowance_c"] /= 4
        programs.append({"name": values[1], "channel": int(values[2]), "pwm_period_s": int(values[3]),
                         "steps": steps, "control": control})
    return {"programs": normalize_programs(programs), "selected_program": selected}


def upload_programs(stream, programs):
    raise ValueError("Библиотека передаётся целым набором через upload_bundle / Apply RAM")


def validate_profile(profile: dict, *, allow_incomplete: bool = False) -> None:
    if not isinstance(profile, dict) or type(profile.get("version")) is not int or profile["version"] != 1:
        raise ValueError("нужен TOML/JSON-профиль version=1")
    if "models" in profile:
        wire_models(profile)
    if "thermal_model" in profile and not allow_incomplete:
        encode_model(profile)
    if set(profile) - {"version", "channels", "sound", "data_output", "analysis", "oven",
                       "calibration", "thermal_model", "models", "device", "heating_points",
                       "gui", "programs", "selected_program"}:
        raise ValueError("неизвестные поля профиля")
    if "programs" in profile:
        normalize_programs(profile["programs"])
    if "selected_program" in profile:
        selected = profile["selected_program"]
        if type(selected) is not int or not 0 <= selected <= len(profile.get("programs", [])):
            raise ValueError("selected_program: некорректный номер программы")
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
        if set(item) - {"channel", "hardware", *POWER_FIELDS}:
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
    if "programs" in profile:
        result = upload_bundle(stream, profile)
        return read_bundle(stream, caps=result["caps"])
    if "thermal_model" in profile:
        return upload_model_profile(stream, profile)
    extended = any("pwm_period_s" in item for item in profile.get("channels", []))
    fields = POWER_FIELDS if extended else FIELDS
    config = get_config(stream, extended=extended)
    for item in profile.get("channels", []):
        config["channels"][item["channel"] - 1].update({key: item[key] for key in fields if key in item})
    for key in ("sound", "data_output"):
        if key in profile:
            config[key] = profile[key]
    values = [int(item[key]) for item in config["channels"] for key in fields]
    values.extend((int(config["sound"]), int(config["data_output"])))
    exchange(stream, "SET2" if extended else "SET", values)
    verified = get_config(stream, extended=extended)
    if verified != config:
        raise RuntimeError("прочитанные после записи настройки отличаются от отправленных")
    return verified


def encode_model(profile: dict) -> tuple[int, list[int]]:
    """Quantize the fitted physical model, never substitute a scalar Lead."""
    model = profile.get("thermal_model")
    if not isinstance(model, dict) or model.get("kind") != "heater_disk_convection_radiation_v1":
        raise ValueError("Тепловую модель этого типа прошивка не поддерживает")
    channel = model.get("channel")
    enabled = model.get("control_enabled", True)
    if type(channel) is not int or channel not in (1, 2) or type(enabled) is not bool:
        raise ValueError("В модели нужны channel=1/2 и логический control_enabled")
    parameters = model.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ValueError("Нужны физические parameters модели")
    calibration = profile.get("calibration", {})
    if not isinstance(calibration, dict):
        raise ValueError("calibration должен быть таблицей")
    values = []
    for key, scale, lower, upper in MODEL_FIELDS:
        if key == "control_min_c":
            value = model.get(key, calibration.get("requested_min_c"))
        elif key == "control_max_c":
            value = model.get(key, calibration.get("requested_max_c"))
        else:
            value = model.get(key, parameters.get(key))
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"В модели нужен конечный {key}")
        encoded = round((value + (273.15 if key == "reference_ambient_c" else 0)) * scale)
        if not lower <= encoded <= upper:
            raise ValueError(f"{key}: значение модели вне диапазона прошивки")
        values.append(encoded)
    if values[-2] >= values[-1]:
        raise ValueError("Нижняя граница модели должна быть меньше верхней")
    tag = zlib.crc32(struct.pack("<10I", *values))
    return channel, [int(enabled), tag, *values]


def get_model(stream, channel: int, *, timeout=5) -> list[int]:
    values = exchange(stream, "MGET", [channel], timeout=timeout)
    if values[0] != channel or values[1] not in (0, 1) or any(not 0 <= v <= 0xFFFFFFFF for v in values):
        raise ValueError("Некорректный ответ модели контроллера")
    return values[1:]


def decode_model(channel: int, values: list[int]) -> dict:
    model = {"kind": "heater_disk_convection_radiation_v1", "channel": channel,
             "control_enabled": bool(values[0]), "controller_tag": values[1],
             "firmware_compatible": True, "parameters": {}}
    for (key, scale, _, _), value in zip(MODEL_FIELDS, values[2:]):
        decoded = value / scale - (273.15 if key == "reference_ambient_c" else 0)
        if key in ("heater_capacity_j_k", "contact_w_k", "heater_loss_w_k",
                   "disk_convection_w_k", "disk_radiation_w_k4"):
            model["parameters"][key] = decoded
        else:
            model[key] = decoded
    _, encoded = encode_model({"thermal_model": model})
    if encoded != values:
        raise ValueError("Некорректные параметры или идентификатор модели в контроллере")
    return model


def read_profile(stream, channel=1, *, require_model=False, include_programs=False) -> dict:
    if include_programs:
        return read_bundle(stream)
    try:
        config = get_config(stream, extended=True, timeout=1)
    except TimeoutError:
        config = get_config(stream)
    try:
        wire = get_model(stream, channel, timeout=5 if require_model else 1)
    except TimeoutError:
        if require_model:
            raise
        return config  # Legacy firmware has no MGET operation.
    if any(wire):
        config["thermal_model"] = decode_model(channel, wire)
    return config


def upload_model_profile(stream, profile: dict) -> dict:
    validate_profile(profile)
    channel, wire = encode_model(profile)
    extended = any("pwm_period_s" in item for item in profile.get("channels", []))
    fields = POWER_FIELDS if extended else FIELDS
    config = get_config(stream, extended=extended)
    try:
        get_model(stream, channel)  # Preflight capability before any flash mutation.
    except TimeoutError as error:
        raise TimeoutError("GET ответил, но MGET не ответил. Связь в обе стороны была подтверждена; "
                           "проверь, что загружена прошивка с пунктом Profile. "
                           "Повторная проверка: .venv/bin/python read_telemetry.py --probe") from error
    for item in profile.get("channels", []):
        config["channels"][item["channel"] - 1].update({key: item[key] for key in fields if key in item})
    for key in ("sound", "data_output"):
        if key in profile:
            config[key] = profile[key]
    target = config["channels"][channel - 1]["target_c"]
    if wire[0] and not wire[-2] <= target * 4 <= wire[-1]:
        raise ValueError("Уставка канала вне диапазона загружаемой модели")
    settings = [int(item[key]) for item in config["channels"] for key in fields]
    settings.extend((int(config["sound"]), int(config["data_output"])))
    values = [channel, *wire, *settings]
    operation = "MSET2" if extended else "MSET"
    if len(frame(" ".join(map(str, ("HT1", operation, 65535, *values))))) >= 192:
        raise ValueError("Команда модели превышает буфер контроллера")
    # Settings + model are one atomic, CRC-protected flash commit in the MCU.
    exchange(stream, operation, values)
    verified = get_config(stream, extended=extended)
    actual_model = get_model(stream, channel)
    if verified != config or actual_model != wire:
        raise RuntimeError("Прочитанные настройки или модель отличаются от отправленных")
    verified["thermal_model"] = decode_model(channel, actual_model)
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
          "Enable/Time/Temp/Lead и, при наличии thermal_model, физические коэффициенты Profile.")
    if "thermal_model" in profile:
        model = profile["thermal_model"]
        print(f"Тепловая модель: {model['kind']}; "
              f"независимая проверка пройдена: {model.get('independent_validation_passed', False)}")
        print(f"Точек расчётной поверхности упреждения: {len(model.get('cutoff_reference', []))}")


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


