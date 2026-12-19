"""Upload a complete HT1 v3 controller profile without starting heating."""
import argparse
from pathlib import Path
import sys

import controller_link as link
from read_telemetry import select_port


def load_configuration(path: Path) -> dict:
    profile = link.load_profile(path)
    link.validate_profile(profile)
    if {item["channel"] for item in profile.get("channels", [])} != {1, 2}:
        raise ValueError("для полной загрузки в профиле нужны оба канала H1 и H2")
    link.validate_bundle_targets(profile)
    return profile


def upload_configuration(stream, profile: dict) -> dict:
    result = link.upload_bundle(stream, profile, mode="save")
    verified = link.read_bundle(stream, caps=result["caps"])
    expected = result["hash"]
    state = verified["state"]
    if (state["active_hash"] != expected or state["saved_hash"] != expected
            or link.bundle_crc(verified) != expected):
        raise RuntimeError("прочитанный или сохранённый набор не совпадает с отправленным")
    return verified


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Загрузка полного TOML/JSON-профиля в STM32 через HT1 v3.",
        epilog="Профиль заменяет настройки обоих каналов, модели и библиотеку программ. "
               "Если programs отсутствует, сохраняется пустая библиотека. Нагрев не запускается.")
    parser.add_argument("profile", type=Path, help="полный профиль контроллера")
    parser.add_argument("--port", help="порт USB–UART, например COM3 или /dev/ttyACM0")
    parser.add_argument("--baud", type=int, help="скорость USART; по умолчанию из профиля или 115200")
    args = parser.parse_args(argv)
    if args.baud is not None and args.baud <= 0:
        parser.error("скорость должна быть положительной")

    try:
        profile = load_configuration(args.profile)
        gui = profile.get("gui", {})
        baud = args.baud if args.baud is not None else gui.get("baud", 115200)
        import serial
        from serial.tools import list_ports

        port = args.port or gui.get("port") or select_port(list(list_ports.comports()))
        print(f"Профиль: {args.profile}")
        print(f"Порт: {port}, {baud} 8N1; программ: {len(profile.get('programs', []))}")
        with serial.Serial(port, baud, timeout=0.2, write_timeout=1,
                           exclusive=True, xonxoff=False, rtscts=False, dsrdtr=False) as stream:
            config = upload_configuration(stream, profile)

        names = ", ".join(program["name"] for program in config["programs"]) or "нет"
        print(f"Программы во flash: {names}")
        print(f"CRC32: {config['state']['saved_hash']:08X}")
        print("Профиль записан и проверен. Нагрев не запущен.")
        return 0
    except KeyboardInterrupt:
        return 130
    except ImportError as error:
        print(f"Не удалось загрузить зависимость: {error}. "
              "Установи пакет из scripts: python -m pip install -e .", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Ошибка загрузки: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
