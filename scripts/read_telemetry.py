#!/usr/bin/env python3
"""Read heating-table UART telemetry into a CSV file (Python 3.10+)."""

import argparse
import csv
from datetime import datetime, timezone
import math
from pathlib import Path
import statistics
import sys

if __package__:
    from . import controller_link as link
else:
    import controller_link as link


COLUMNS = (
    "uptime_ms", "run_ms", "running", "lcd_ok", "fault", "fault_channel",
    "h1_enabled", "h1_target_c", "h1_temp_c", "h1_output", "h1_done",
    "h2_enabled", "h2_target_c", "h2_temp_c", "h2_output", "h2_done",
)
BOOL_COLUMNS = {
    "running", "lcd_ok", "h1_enabled", "h1_output", "h1_done",
    "h2_enabled", "h2_output", "h2_done",
}
MAX_LINE = 1024


def parse_row(raw: bytes) -> list[str] | None:
    """Ignore headers; reject damaged rows without replacing missing temperatures."""
    values = next(csv.reader([raw.decode("ascii")], strict=True))
    if tuple(values) == COLUMNS:
        return None
    if len(values) != len(COLUMNS):
        raise ValueError("неверное число столбцов")
    for column, value in zip(COLUMNS, values):
        if column.endswith("_temp_c"):
            if value:
                temperature = float(value)
                if not math.isfinite(temperature) or not 0 <= temperature <= 1023.75:
                    raise ValueError(f"некорректная температура {column}")
        elif not value.isascii() or not value.isdecimal() or int(value) > 2**64 - 1:
            raise ValueError(f"некорректное число {column}")
        elif column in BOOL_COLUMNS and value not in ("0", "1"):
            raise ValueError(f"некорректный флаг {column}")
        elif column == "fault" and int(value) > 4:
            raise ValueError("неизвестный код ошибки")
        elif column == "fault_channel" and int(value) > 2:
            raise ValueError("неизвестный канал ошибки")
    return values


def read_lines(stream, should_stop=None):
    """Keep partial lines across serial timeouts and bound memory used by noise.

    ``should_stop`` lets the GUI leave the blocking read loop after a serial timeout
    instead of waiting for the next byte.
    """
    pending = bytearray()
    overlong = False
    while should_stop is None or not should_stop():
        chunk = stream.read(min(stream.in_waiting or 1, 4096))
        for byte in chunk:
            if byte == 10:
                if overlong:
                    yield b""  # Count a malformed row without keeping unbounded input.
                elif pending:
                    yield bytes(pending).rstrip(b"\r")
                pending.clear()
                overlong = False
            elif not overlong:
                pending.append(byte)
                if len(pending) > MAX_LINE:
                    pending.clear()
                    overlong = True


def select_port(ports) -> str:
    dap = [p for p in ports if "daplink" in str(p.description).lower()
           or (p.vid, p.pid) == (0x0D28, 0x0204)]
    usb = [p for p in ports if p.vid is not None]
    candidates = dap or usb or ports
    if len(candidates) == 1:
        return candidates[0].device
    raise ValueError("не удалось однозначно выбрать порт; используй --list-ports и --port")


def analyze_file(path: Path) -> list[dict]:
    """Measure observed post-cutoff rise without treating a truncated trace as a peak."""
    with path.open(newline="", encoding="utf-8-sig") as source:
        rows = list(csv.DictReader(source))
    if not rows or not set(COLUMNS).issubset(rows[0]):
        raise ValueError("CSV не содержит столбцы телеметрии контроллера")
    for row in rows:
        parse_row(",".join(row[column] for column in COLUMNS).encode("ascii"))
    events = []
    for channel in (1, 2):
        temp_key, out_key = f"h{channel}_temp_c", f"h{channel}_output"
        for index in range(1, len(rows)):
            row, previous = rows[index], rows[index - 1]
            cutoff = int(row["uptime_ms"])
            if (previous[out_key] != "1" or row[out_key] != "0"
                    or cutoff <= int(previous["uptime_ms"]) or not row[temp_key]):
                continue
            after = [row]
            last_time = cutoff
            for following in rows[index + 1:]:
                now = int(following["uptime_ms"])
                if (now <= last_time or following[out_key] != "0" or not following[temp_key]
                        or following[f"h{channel}_target_c"] != row[f"h{channel}_target_c"]):
                    break
                if now - last_time > 1000:  # Do not infer a peak across a recording gap.
                    break
                after.append(following)
                last_time = now
            peak = max(after, key=lambda item: float(item[temp_key]))
            peak_c = float(peak[temp_key])
            peak_time = int(peak["uptime_ms"])
            tail = [float(item[temp_key]) for item in after
                    if int(item["uptime_ms"]) >= last_time - 10000]
            confirmed = last_time - peak_time >= 30000 and statistics.median(tail) <= peak_c - 1
            before = []
            last_before = cutoff
            for item in reversed(rows[:index + 1]):
                timestamp = int(item["uptime_ms"])
                if (timestamp < cutoff - 10000 or timestamp > last_before
                        or last_before - timestamp > 1000 or not item[temp_key]):
                    break
                before.append(((timestamp - cutoff) / 1000, float(item[temp_key])))
                last_before = timestamp
            rate = None
            if len(before) >= 5 and before[0][0] - before[-1][0] >= 2:
                mean_x = statistics.mean(x for x, _ in before)
                mean_y = statistics.mean(y for _, y in before)
                rate = sum((x - mean_x) * (y - mean_y) for x, y in before) / sum(
                    (x - mean_x)**2 for x, _ in before)
            events.append({
                "channel": channel, "csv_line": index + 2,
                "cutoff_uptime_ms": cutoff, "cutoff_c": float(row[temp_key]),
                "target_c": float(row[f"h{channel}_target_c"]),
                "observed_peak_c": peak_c, "rise_after_cutoff_c": peak_c - float(row[temp_key]),
                "seconds_to_observed_peak": (peak_time - cutoff) / 1000,
                "observed_after_cutoff_s": (last_time - cutoff) / 1000,
                "peak_confirmed": confirmed, "rate_at_cutoff_c_per_s": rate,
                "thermostat_cutoff": row["running"] == "1" and row["fault"] == "0"
                    and row[f"h{channel}_done"] == "0"
                    and abs(float(row[temp_key]) - float(row[f"h{channel}_target_c"])) <= 2,
            })
    return events


def print_analysis(events: list[dict]) -> None:
    if not events:
        print("Переходов выхода ON → OFF в записи не найдено.")
    for event in events:
        print(f"H{event['channel']}, строка {event['csv_line']}: выход OFF при "
              f"{event['cutoff_c']:.2f} °C; уставка {event['target_c']:.2f} °C.\n"
              f"  Максимум в записи: {event['observed_peak_c']:.2f} °C "
              f"через {event['seconds_to_observed_peak']:.2f} с; "
              f"выбег {event['rise_after_cutoff_c']:+.2f} °C.")
        if not event["peak_confirmed"]:
            print("  Пик не подтверждён последующим остыванием; расчёт компенсации пока неполный.")
        elif event["rate_at_cutoff_c_per_s"] and event["rate_at_cutoff_c_per_s"] > 0:
            estimate = event["rise_after_cutoff_c"] / event["rate_at_cutoff_c_per_s"]
            print(f"  Начальная оценка Lead: {estimate:.1f} с; требуется повторный опыт.")


def capture(stream, output) -> int:
    writer = csv.writer(output)
    writer.writerow(("received_at_utc", *COLUMNS))
    output.flush()
    count = skipped = 0
    previous_outputs = None
    try:
        for raw in read_lines(stream):
            try:
                values = parse_row(raw)
            except (ValueError, csv.Error) as error:
                skipped += 1
                if skipped <= 3 or skipped % 100 == 0:
                    print(f"Пропущена строка UART ({skipped}): {error}", file=sys.stderr)
                continue
            if values is None:
                continue
            received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            writer.writerow((received_at, *values))
            output.flush()
            count += 1
            row = dict(zip(COLUMNS, values))
            outputs = row["h1_output"], row["h2_output"]
            if outputs != previous_outputs or count % 40 == 0:
                states = []
                for channel in (1, 2):
                    prefix = f"h{channel}_"
                    value = row[prefix + "temp_c"]
                    temperature = f"{value} C" if value else "ошибка датчика"
                    states.append(f"H{channel}: {temperature}, "
                                  f"выход {'ON' if row[prefix + 'output'] == '1' else 'OFF'}, "
                                  f"разрешён {'ON' if row[prefix + 'enabled'] == '1' else 'OFF'}")
                print(f"[{row['uptime_ms']} ms] " + " | ".join(states), file=sys.stderr)
            previous_outputs = outputs
    except KeyboardInterrupt:
        pass
    finally:
        print(f"Записано отсчётов: {count}; пропущено строк: {skipped}.", file=sys.stderr)
    return count


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Запись температуры стола из UART в CSV.")
    parser.add_argument("--port", help="порт: /dev/ttyACM0, /dev/serial/by-id/… или COM3")
    parser.add_argument("--baud", type=int, default=115200, help="скорость порта (115200)")
    parser.add_argument("-o", "--output", type=Path, help="новый CSV-файл (по умолчанию logs/heating-ДАТА-ВРЕМЯ.csv)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list-ports", action="store_true", help="показать последовательные порты")
    action.add_argument("--probe", action="store_true", help="проверить USART, GET и MGET без изменения настроек")
    action.add_argument("--analyze", type=Path, help="разобрать CSV: отключение выхода и температурный выбег")
    action.add_argument("--read-profile", type=Path, help="прочитать настройки контроллера в новый TOML/JSON-файл")
    action.add_argument("--upload-profile", type=Path, help="совместимая загрузка настроек; для полного профиля используй heating-upload")
    action.add_argument("--convert-profile", type=Path, help="преобразовать TOML/JSON, результат задать через --save-profile")
    action.add_argument("--describe-profile", type=Path, help="показать паспорт и физические оценки из TOML/JSON")
    action.add_argument("--fit-profile", type=Path, nargs="+", help="совместно подобрать тепловую модель по 2+ CSV")
    action.add_argument("--check-run", type=Path, help="проверить CSV: фон, тёплый старт, догревы и остывание")
    parser.add_argument("--save-profile", type=Path, help="с --analyze/--convert-profile/--fit-profile: сохранить TOML/JSON")
    parser.add_argument("--template", type=Path, help="TOML-шаблон: сохранить паспорт печи и комментарии при записи")
    parser.add_argument("--validation-run", type=Path, action="append", default=[], help="независимая проверочная CSV; можно несколько")
    parser.add_argument("--channel", type=int, choices=(1, 2), default=1, help="канал для подбора модели (1)")
    parser.add_argument("--voltage", type=float, help="напряжение для оценки мощности по сопротивлению")
    parser.add_argument("--power-w", type=float, help="известная мощность вместо оценки по напряжению")
    parser.add_argument("--ambient-c", type=float, help="температура окружающего воздуха при опытах")
    parser.add_argument("--report-dir", type=Path, help="новый каталог графиков и предсказаний модели")
    parser.add_argument("--despike", action="store_true",
                        help="с --fit-profile/--check-run: исключить короткие температурные выбросы из расчёта")
    args = parser.parse_args(argv)
    if args.baud <= 0:
        parser.error("скорость должна быть положительной")
    if args.save_profile and not (args.analyze or args.convert_profile or args.fit_profile):
        parser.error("--save-profile используется с --analyze, --convert-profile или --fit-profile")
    if args.convert_profile and not args.save_profile:
        parser.error("для --convert-profile нужен --save-profile")
    if args.template and not (args.save_profile or args.read_profile):
        parser.error("--template используется при сохранении профиля")
    if args.despike and not (args.fit_profile or args.check_run):
        parser.error("--despike используется с --fit-profile или --check-run")
    if args.check_run:
        try:
            if __package__:
                from .heater_model import read_experiment
            else:
                from heater_model import read_experiment
            run = read_experiment(args.check_run, args.channel, args.ambient_c, despike=args.despike)
            cycles = sum(run.output[index] == 1 and run.output[index - 1] == 0
                         for index in range(1, len(run.output)))
            print(f"CSV: {run.path}; записано {run.time[-1]/60:.1f} min\n"
                  f"Температура: {min(run.temperature):.2f}..{max(run.temperature):.2f} C\n"
                  f"Холодный старт: {run.cold_start}; включений после OFF: {cycles}\n"
                  f"Максимум выбега и дальнейшее снижение записаны: {run.has_coast}\n"
                  f"Полное окончательное остывание: {run.has_cooldown}")
            if args.despike:
                print(f"Фильтр: исключено {int(run.outliers.sum())}/{len(run.time)} температур; CSV не изменён.")
            if not run.has_cooldown:
                print("Для оценки потерь продолжи хотя бы одну запись до воздуха +5 C после последнего нагрева.")
        except ImportError:
            print("Из scripts установи зависимости: .venv/bin/python -m pip install -r requirements-model.txt", file=sys.stderr)
            return 1
        except (OSError, ValueError) as error:
            print(f"Ошибка записи: {error}", file=sys.stderr)
            return 1
        return 0
    if args.fit_profile:
        if len(args.fit_profile) < 2:
            parser.error("для --fit-profile нужны минимум два CSV")
        if not args.template or not args.save_profile:
            parser.error("для --fit-profile нужны --template и --save-profile")
        try:
            if __package__:
                from .heater_model import build_profile
            else:
                from heater_model import build_profile
            if args.save_profile.exists():
                raise FileExistsError(f"Файл уже существует: {args.save_profile}")
            source = link.load_profile(args.template)
            link.validate_profile(source, allow_incomplete=True)
            report = args.report_dir or args.save_profile.parent / (args.save_profile.stem + "-report")
            profile = build_profile(source, args.fit_profile, args.validation_run, args.channel,
                                    args.voltage, args.power_w, args.ambient_c, report,
                                    lambda message: print(message, file=sys.stderr, flush=True),
                                    despike=args.despike)
            link.save_profile(args.save_profile, profile, args.template)
            model = profile["thermal_model"]
            print(f"Модель: {args.save_profile}\nОтчёт: {report}")
            for role in ("training_runs", "validation_runs"):
                for run in model[role]:
                    print(f"{role}: {run['source_csv']}; RMSE={run['rmse_c']:.2f} C, "
                          f"max error={run['max_error_c']:.2f} C; "
                          f"исключено {run['excluded_temperature_samples']} температур")
                    if args.despike:
                        print(f"  Без исключения выбросов: RMSE={run['raw_rmse_c']:.2f} C, "
                              f"max error={run['raw_max_error_c']:.2f} C")
            for warning in model["identification"]["warnings"]:
                print(f"Примечание: {warning}")
            print("Таблица учитывает уставку и скорость роста температуры. "
                  "Для загрузки нужна прошивка с Profile и командами HT1 MSET/MGET.")
        except ImportError:
            print("Нужны зависимости модели (из scripts): .venv/bin/python -m pip install "
                  "-r requirements-model.txt", file=sys.stderr)
            return 1
        except (OSError, ValueError, TypeError, KeyError) as error:
            print(f"Ошибка подбора: {error}", file=sys.stderr)
            return 1
        return 0
    if args.describe_profile:
        try:
            link.describe_profile(link.load_profile(args.describe_profile))
        except (OSError, ValueError) as error:
            print(f"Ошибка профиля: {error}", file=sys.stderr)
            return 1
        return 0
    if args.convert_profile:
        try:
            link.save_profile(args.save_profile, link.load_profile(args.convert_profile), args.template)
            print(f"Профиль сохранён: {args.save_profile}")
        except (OSError, ValueError, TypeError) as error:
            print(f"Ошибка преобразования: {error}", file=sys.stderr)
            return 1
        return 0
    if args.analyze:
        try:
            events = analyze_file(args.analyze)
            print_analysis(events)
            if args.save_profile:
                profile = link.profile_from_analysis(events, args.analyze)
                link.save_profile(args.save_profile, profile, args.template)
                state = "начальная оценка" if profile["analysis"]["complete"] else "неполный расчёт, загрузка запрещена"
                print(f"Профиль: {args.save_profile} ({state}).")
        except (OSError, ValueError, csv.Error, TypeError) as error:
            print(f"Ошибка анализа: {error}", file=sys.stderr)
            return 1
        return 0

    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        print("Нужен pyserial (из scripts): .venv/bin/python -m pip install "
              "-r requirements.txt", file=sys.stderr)
        return 1

    try:
        if args.list_ports:
            ports = sorted(list_ports.comports(), key=lambda p: p.device)
            for port in ports:
                print(f"{port.device}\t{port.description}")
            if not ports:
                print("Последовательные порты не найдены.")
            return 0
        port = args.port or select_port(list(list_ports.comports()))
        if args.probe:
            print(f"Порт: {port}, {args.baud} 8N1. Проверка без изменения настроек.")
            with serial.Serial(port, args.baud, timeout=0.2, write_timeout=1, exclusive=True,
                               xonxoff=False, rtscts=False, dsrdtr=False) as stream:
                result = link.probe_link(stream, args.channel)
            print(f"Принято байт: {result['received_bytes']}; строк телеметрии: {result['telemetry_rows']}")
            print(f"GET: {'OK' if result['get_ok'] else 'нет ответа'}; "
                  f"MGET: {'OK' if result['mget_ok'] else 'нет ответа'}")
            print(result["message"])
            return 0 if result["get_ok"] and result["mget_ok"] else 1
        if args.read_profile or args.upload_profile:
            profile = None
            if args.upload_profile:
                profile = link.load_profile(args.upload_profile)
                link.validate_profile(profile)
            with serial.Serial(port, args.baud, timeout=0.2, write_timeout=1,
                               xonxoff=False, rtscts=False, dsrdtr=False) as stream:
                config = (link.upload_profile(stream, profile) if profile is not None
                          else link.read_profile(stream, args.channel, include_programs=True))
            if args.read_profile:
                link.save_profile(args.read_profile, config, args.template)
                print(f"Настройки сохранены: {args.read_profile}")
            else:
                print("Настройки записаны во flash и проверены чтением обратно. Нагрев не запущен.")
            for item in config["channels"]:
                print(f"H{item['channel']}: Enable={item['enabled']}, "
                      f"Temp={item['target_c']} C, Time={item['minutes']} min (0=Inf), "
                      f"Lead={item['lead_s']} s")
                if "pwm_period_s" in item:
                    print(f"  PWM period={item['pwm_period_s']} s")
            if "thermal_model" in config:
                model = config["thermal_model"]
                print(f"H{model['channel']}: Profile={'On' if model['control_enabled'] else 'Off'}, "
                      f"tag={model['controller_tag']:08x}, "
                      f"диапазон {model['control_min_c']:g}–{model['control_max_c']:g} C")
            if "programs" in config:
                print(f"Программы: {', '.join(p['name'] for p in config['programs']) or 'нет'}; "
                      f"выбор={config['selected_program']} (0=Manual)")
            return 0
        output_path = args.output or (
            Path(__file__).resolve().parent / "logs"
            / f"heating-{datetime.now():%Y%m%d-%H%M%S-%f}.csv"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive file creation protects earlier measurements from being overwritten.
        with (
            serial.Serial(port, args.baud, timeout=1, xonxoff=False,
                          rtscts=False, dsrdtr=False) as stream,
            output_path.open("x", encoding="utf-8", newline="") as output,
        ):
            print(f"Порт: {port}, {args.baud} 8N1\nCSV: {output_path.resolve()}\n"
                  "Ожидаю данные. Включи Options → Data output → On. Остановка: Ctrl+C.",
                  file=sys.stderr, flush=True)
            capture(stream, output)
    except KeyboardInterrupt:
        return 130
    except (serial.SerialException, OSError, ValueError, RuntimeError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
