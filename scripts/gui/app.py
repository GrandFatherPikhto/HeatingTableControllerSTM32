"""Qt application bootstrap: parse arguments, load the oven file, show the window."""

import argparse
from pathlib import Path
import sys

import pyqtgraph as pg
from PyQt6.QtWidgets import QApplication, QMessageBox

try:
    from .config import OvenConfig
    from .main_window import MainWindow
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    from gui.config import OvenConfig
    from gui.main_window import MainWindow


PROFILES_DIR = Path(__file__).resolve().parents[1] / "profiles"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gui",
        description="GUI для записи телеметрии нагревательного стола по UART.")
    parser.add_argument("--profile", type=Path,
                        help="TOML-файл печи (по умолчанию scripts/profiles/oven.toml, если он есть)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    pg.setConfigOptions(antialias=True, background="#ffffff", foreground="#202020")
    pg.setConfigOption("leftButtonPan", False)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("Heating table telemetry")
    app.setOrganizationName("HeatingTable")

    config = OvenConfig.default()
    path = args.profile or (PROFILES_DIR / "oven.toml")
    if path.exists():
        try:
            config = OvenConfig.load(path)
        except (OSError, ValueError) as error:
            QMessageBox.warning(None, "Файл печи",
                                f"{path}: {error}\nОткрываю настройки по умолчанию.")
    window = MainWindow(config)
    window.show()
    return app.exec()
