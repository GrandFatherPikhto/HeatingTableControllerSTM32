"""Main window: live heating curve, plan reference and recording controls."""

from pathlib import Path

import pyqtgraph as pg
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (
    QDialog, QFileDialog, QLabel, QMainWindow, QMessageBox,
    QToolBar, QVBoxLayout, QWidget,
)

try:
    from .. import controller_link as link
    from ..read_telemetry import select_port
    from .config import OvenConfig
    from .serial_worker import ConfigWorker, SerialWorker
    from .session import CsvRecorder, SessionBuffer, plan_series
    from .settings_dialog import SettingsDialog
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from read_telemetry import select_port
    from gui.config import OvenConfig
    from gui.serial_worker import ConfigWorker, SerialWorker
    from gui.session import CsvRecorder, SessionBuffer, plan_series
    from gui.settings_dialog import SettingsDialog


H1_COLOR = "#c0392b"
H2_COLOR = "#1f618d"
PLAN_COLOR = "#7f8c8d"
FAULT_TEXT = {0: "норма", 1: "ошибка датчика", 2: "перегрев", 3: "ошибка flash", 4: "ошибка профиля"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROFILES_DIR = PROJECT_ROOT / "scripts" / "profiles"
REFRESH_MS = 250


class MainWindow(QMainWindow):
    def __init__(self, config: OvenConfig | None = None, parent=None):
        super().__init__(parent)
        self.config = config or OvenConfig.default()
        self.session = SessionBuffer()
        self.worker: SerialWorker | None = None
        self.config_worker: ConfigWorker | None = None
        self.recorder: CsvRecorder | None = None
        self._drawn_revision = -1
        self._exported_rows = 0
        self._saved_rows = 0
        self._restart_items: list[pg.InfiniteLine] = []

        self.setMinimumSize(900, 600)
        self._build_plot()
        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_status()
        self._update_title()
        self._update_plan()
        self._update_ceiling()

        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    # ------------------------------------------------------------------ UI

    def _build_plot(self) -> None:
        self.plot = pg.PlotWidget()
        self.plot.setLabel("bottom", "Время, с")
        self.plot.setLabel("left", "Температура, °C")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self.plot.addLegend(offset=(10, 10))
        self.plot.setMouseEnabled(x=True, y=True)
        self.curve_h1 = self.plot.plot(pen=pg.mkPen(H1_COLOR, width=2), name="H1")
        self.curve_h2 = self.plot.plot(pen=pg.mkPen(H2_COLOR, width=2), name="H2")
        self.target_h1 = self.plot.plot(
            pen=pg.mkPen(H1_COLOR, width=1, style=Qt.PenStyle.DashLine), name="Цель H1")
        self.target_h2 = self.plot.plot(
            pen=pg.mkPen(H2_COLOR, width=1, style=Qt.PenStyle.DashLine), name="Цель H2")
        self.plan_curve = self.plot.plot(
            pen=pg.mkPen(PLAN_COLOR, width=1, style=Qt.PenStyle.DashLine), name="План")
        self.ceiling_line = pg.InfiniteLine(
            angle=0, movable=False,
            pen=pg.mkPen(PLAN_COLOR, style=Qt.PenStyle.DotLine),
            label="Потолок: {value:.0f} °C",
            labelOpts={"position": 0.05, "color": PLAN_COLOR},
        )
        self.plot.addItem(self.ceiling_line)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.plot)
        self.setCentralWidget(container)

    def _build_actions(self) -> None:
        self.capture_action = QAction("Подключиться", self)
        self.capture_action.setToolTip(
            "Начать запись телеметрии. Нагрев запускается и останавливается кнопками панели контроллера.")
        self.capture_action.triggered.connect(self.toggle_capture)

        self.open_action = QAction("Открыть файл печи…", self)
        self.open_action.setShortcut(QKeySequence.StandardKey.Open)
        self.open_action.triggered.connect(self.open_config)

        self.save_action = QAction("Сохранить настройки", self)
        self.save_action.setShortcut(QKeySequence.StandardKey.Save)
        self.save_action.triggered.connect(self.save_config)

        self.save_as_action = QAction("Сохранить как…", self)
        self.save_as_action.setShortcut(QKeySequence.StandardKey.SaveAs)
        self.save_as_action.triggered.connect(self.save_config_as)

        self.export_action = QAction("Экспорт CSV…", self)
        self.export_action.setShortcut(QKeySequence("Ctrl+E"))
        self.export_action.triggered.connect(self.export_csv)

        self.quit_action = QAction("Выход", self)
        self.quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.quit_action.triggered.connect(self.close)

        self.settings_action = QAction("Параметры печи…", self)
        self.settings_action.setShortcut(QKeySequence("Ctrl+,"))
        self.settings_action.triggered.connect(self.open_settings)

        self.read_action = QAction("Прочитать настройки из контроллера", self)
        self.read_action.setToolTip("HT1 GET: нагрев должен быть остановлен на панели.")
        self.read_action.triggered.connect(self.read_controller)

        self.write_action = QAction("Записать настройки в контроллер", self)
        self.write_action.setToolTip(
            "HT1 SET: нагрев должен быть остановлен, LCD исправен. Запись не запускает нагрев.")
        self.write_action.triggered.connect(self.write_controller)

        self.follow_action = QAction("Следовать за временем", self)
        self.follow_action.setCheckable(True)
        self.follow_action.setChecked(True)
        self.auto_y_action = QAction("Y авто", self)
        self.auto_y_action.setCheckable(True)
        self.auto_y_action.setChecked(True)
        self.auto_y_action.toggled.connect(lambda _: self._apply_y_range())
        self.reset_view_action = QAction("Сбросить масштаб", self)
        self.reset_view_action.setShortcut(QKeySequence("Ctrl+0"))
        self.reset_view_action.triggered.connect(self.reset_view)

        self.about_action = QAction("О программе", self)
        self.about_action.triggered.connect(self.show_about)

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("Файл")
        file_menu.addAction(self.open_action)
        file_menu.addAction(self.save_action)
        file_menu.addAction(self.save_as_action)
        file_menu.addSeparator()
        file_menu.addAction(self.export_action)
        file_menu.addSeparator()
        file_menu.addAction(self.quit_action)

        oven_menu = self.menuBar().addMenu("Печь")
        oven_menu.addAction(self.settings_action)
        oven_menu.addSeparator()
        oven_menu.addAction(self.read_action)
        oven_menu.addAction(self.write_action)

        view_menu = self.menuBar().addMenu("Вид")
        view_menu.addAction(self.follow_action)
        view_menu.addAction(self.auto_y_action)
        view_menu.addAction(self.reset_view_action)

        help_menu = self.menuBar().addMenu("Справка")
        help_menu.addAction(self.about_action)

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Запись", self)
        toolbar.setMovable(False)
        toolbar.addAction(self.capture_action)
        toolbar.addAction(self.settings_action)
        toolbar.addSeparator()
        toolbar.addAction(self.follow_action)
        toolbar.addAction(self.auto_y_action)
        toolbar.addAction(self.reset_view_action)
        self.addToolBar(toolbar)

    def _build_status(self) -> None:
        self.status_mode = QLabel("Остановлено")
        self.status_port = QLabel("Порт: не выбран")
        self.status_file = QLabel("Файл: —")
        self.status_count = QLabel("Отсчётов: 0")
        self.status_h1 = QLabel("H1: —")
        self.status_h2 = QLabel("H2: —")
        bar = self.statusBar()
        bar.addWidget(self.status_mode, 1)
        bar.addPermanentWidget(self.status_port)
        bar.addPermanentWidget(self.status_file)
        bar.addPermanentWidget(self.status_count)
        bar.addPermanentWidget(self.status_h1)
        bar.addPermanentWidget(self.status_h2)

    # ------------------------------------------------------------- state

    def _update_title(self) -> None:
        source = str(self.config.path) if self.config.path else "файл не выбран"
        self.setWindowTitle(f"Печь: {self.config.name} — {source}")

    def _update_ceiling(self) -> None:
        self.ceiling_line.setValue(float(self.config.max_temp_c))
        if self.auto_y_action.isChecked():
            self._apply_y_range()

    def _apply_y_range(self) -> None:
        top = float(self.config.max_temp_c)
        for channel in (1, 2):
            values = [value for value in self.session.temperatures[channel]
                      if value == value]  # NaN-safe.
            if values:
                top = max(top, max(values) * 1.03)
        self.plot.setYRange(0, max(top, 1.0), padding=0)

    def _update_plan(self) -> None:
        times, values = plan_series(self.config.points, self.config.max_temp_c)
        self.plan_curve.setData(times, values)

    def _clear_restart_marks(self) -> None:
        for item in self._restart_items:
            self.plot.removeItem(item)
        self._restart_items.clear()

    def _add_restart_marks(self) -> None:
        while len(self._restart_items) < len(self.session.restarts):
            moment = self.session.restarts[len(self._restart_items)]
            line = pg.InfiniteLine(pos=moment, angle=90,
                                   pen=pg.mkPen("#e67e22", style=Qt.PenStyle.DotLine),
                                   label="сброс", labelOpts={"position": 0.92, "color": "#e67e22"})
            self.plot.addItem(line)
            self._restart_items.append(line)

    def _update_target_lines(self) -> None:
        """Show setpoints from telemetry: h1_target_c/h2_target_c as flat dashed lines."""
        if not self.session.time:
            self.target_h1.setData([], [])
            self.target_h2.setData([], [])
            return
        end = self.session.time[-1]
        for channel, curve in ((1, self.target_h1), (2, self.target_h2)):
            values = [value for value in self.session.targets[channel] if value == value]
            if values:
                curve.setData([0, end], [values[-1], values[-1]])
            else:
                curve.setData([], [])

    def reset_view(self) -> None:
        plan_end = sum(point.minutes * 60 for point in self.config.points)
        end = max(self.session.duration, float(plan_end), 60.0)
        self.plot.setXRange(0, end, padding=0.02)
        self.auto_y_action.setChecked(True)
        self._apply_y_range()

    # ------------------------------------------------------------ refresh

    def refresh(self) -> None:
        if self.session.revision != self._drawn_revision:
            for channel, curve in ((1, self.curve_h1), (2, self.curve_h2)):
                times, values = self.session.series(channel)
                curve.setData(times, values, connect="finite")
            self._update_target_lines()
            self._add_restart_marks()
            self._drawn_revision = self.session.revision
            if self.follow_action.isChecked() and self.session.time:
                self.plot.setXRange(0, max(self.session.time[-1], 1.0), padding=0.02)
            self._apply_y_range()
        self._update_status()

    def _update_status(self) -> None:
        stats = self.session.stats()
        duration = stats["duration"]
        rate = stats["count"] / duration if duration > 0.5 else 0.0
        self.status_count.setText(
            f"Отсчётов: {stats['count']}"
            + (f" (пропущено {stats['skipped']})" if stats["skipped"] else "")
            + f", {duration:.0f} с" + (f", {rate:.1f}/с" if rate else ""))
        for channel, label in ((1, self.status_h1), (2, self.status_h2)):
            info = stats[f"h{channel}"]
            output = "ON" if info["output"] else "OFF"
            target = info["target"]
            goal = f" → {target:.0f} °C" if target is not None else ""
            current = info["current"]
            if current is None:
                label.setText(f"H{channel}: нет данных{goal}")
            elif current != current:  # Sensor error is stored as NaN.
                label.setText(f"H{channel}: ошибка датчика{goal}, выход {output}")
            else:
                label.setText(f"H{channel}: {current:.2f} °C{goal}, выход {output}")
        row = self.session.last_row()
        if self.worker is None:
            if not self.session.time:
                self.status_mode.setText("Остановлено")
            elif self._saved_rows:
                self.status_mode.setText("Запись остановлена — CSV на диске, экспорт сделает копию")
            else:
                self.status_mode.setText("Запись остановлена — данные только в памяти")
            return
        if row is None:
            self.status_mode.setText("Ожидаю данные. Включи Options → Data output → On.")
            return
        fault = int(row.get("fault", "0") or 0)
        channel = int(row.get("fault_channel", "0") or 0)
        if fault:
            detail = FAULT_TEXT.get(fault, f"код {fault}")
            where = f", H{channel}" if channel else ""
            self.status_mode.setText(f"Ошибка контроллера: {detail}{where}")
            return
        state = "идёт нагрев" if row.get("running") == "1" else "нагрев остановлен"
        self.status_mode.setText(f"Подключено: {state}; Start/Stop — кнопками панели")

    # ------------------------------------------------------------ capture

    def _resolve_port(self) -> str | None:
        if self.config.port:
            return self.config.port
        try:
            from serial.tools import list_ports
            return select_port(list(list_ports.comports()))
        except ImportError:
            self._error("Нужен pyserial",
                        "Из каталога scripts выполни: "
                        ".venv/bin/python -m pip install -e \".[gui]\".")
        except ValueError as error:
            self._error("Порт не выбран",
                        f"{error}\nОткрой «Печь → Параметры печи…» и выбери порт вручную.")
        return None

    def toggle_capture(self) -> None:
        if self.worker is None:
            self.start_capture()
        else:
            self.stop_capture()

    def _open_recorder(self) -> CsvRecorder:
        return CsvRecorder(self.config.resolve_csv_path(unique=True))

    def start_capture(self) -> None:
        try:
            self.config.validate()
        except ValueError as error:
            self._error("Проверь настройки печи", str(error))
            return
        port = self._resolve_port()
        if not port:
            return
        try:
            self.recorder = self._open_recorder()
        except (OSError, ValueError) as error:
            self._error("Не удалось создать CSV",
                        f"{error}\nПроверь gui.csv в файле печи. Запись не начата.")
            return
        self.session.clear()
        self._clear_restart_marks()
        self._drawn_revision = -1
        self._exported_rows = 0
        self._saved_rows = 0
        worker = SerialWorker(port, self.config.baud, self)
        worker.sample.connect(self._on_sample)
        worker.skipped.connect(self._on_skipped)
        worker.failed.connect(self._on_capture_failed)
        worker.finished.connect(self._on_capture_finished)
        self.worker = worker
        self.capture_action.setText("Остановить запись")
        self.read_action.setEnabled(False)
        self.write_action.setEnabled(False)
        self.status_port.setText(f"Порт: {port}, {self.config.baud}")
        self.status_file.setText(f"Файл: {self.recorder.path.name}")
        self.statusBar().showMessage(f"Пишу в {self.recorder.path}", 8000)
        self.status_mode.setText("Подключение…")
        worker.start()

    def stop_capture(self) -> None:
        if self.worker is None:
            return
        self.capture_action.setEnabled(False)
        self.status_mode.setText("Остановка записи…")
        self.worker.request_stop()

    def _on_sample(self, event) -> None:
        try:
            self.session.add(event)
        except ValueError:
            self.session.skipped += 1
            return
        if self.recorder is None:
            return
        try:
            self.recorder.write(event.received_at, event.values)
        except OSError as error:
            path = self.recorder.path
            self._close_recorder()
            self._error("Запись CSV прервана",
                        f"{error}\nФайл: {path}\nЗапись остановлена, чтобы не терять данные молча.")
            self.stop_capture()
            return
        self._saved_rows = self.recorder.rows

    def _on_skipped(self, count: int) -> None:
        self.session.skipped = count

    def _on_capture_failed(self, text: str) -> None:
        self.status_mode.setText("Ошибка порта")
        self._error("Запись остановлена",
                    text + "\n\nПринятые отсчёты уже записаны в CSV на диске.")

    def _close_recorder(self) -> None:
        recorder, self.recorder = self.recorder, None
        if recorder is None:
            return
        try:
            recorder.close()
        except OSError:
            pass
        self._saved_rows = recorder.rows
        self.status_file.setText(f"Файл: {recorder.path.name} ({recorder.rows})")

    def _on_capture_finished(self) -> None:
        accepted = self.worker.accepted if self.worker is not None else 0
        self._close_recorder()
        self.worker = None
        self.capture_action.setText("Подключиться")
        self.capture_action.setEnabled(True)
        self.read_action.setEnabled(True)
        self.write_action.setEnabled(True)
        if accepted:
            self.status_mode.setText("Запись остановлена — CSV на диске, экспорт сделает копию")
        else:
            self.status_mode.setText("Остановлено: данные не приняты")
        self.refresh()

    # ----------------------------------------------------------- settings

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.apply_config(dialog.result_config())

    def apply_config(self, config: OvenConfig) -> None:
        self.config = config
        self._update_title()
        self._update_plan()
        self._update_ceiling()
        if self.config.path is not None:
            try:
                self.config.save()
            except (OSError, ValueError, FileExistsError) as error:
                self._error("Не удалось сохранить настройки", str(error))
            else:
                self.statusBar().showMessage(f"Настройки сохранены: {self.config.path}", 5000)
        else:
            self.statusBar().showMessage("Настройки применены; файл печи ещё не создан", 5000)

    def open_config(self) -> None:
        start = str(self.config.path.parent if self.config.path else PROFILES_DIR)
        name, _ = QFileDialog.getOpenFileName(
            self, "Открыть файл печи", start, "Файлы печи (*.toml *.json)")
        if not name:
            return
        try:
            config = OvenConfig.load(Path(name))
        except (OSError, ValueError) as error:
            self._error("Не удалось открыть файл печи", str(error))
            return
        self.apply_config(config)
        self.statusBar().showMessage(f"Открыт файл: {name}", 5000)

    def save_config(self) -> None:
        if self.config.path is None:
            self.save_config_as()
            return
        try:
            self.config.save()
        except (OSError, ValueError, FileExistsError) as error:
            self._error("Не удалось сохранить настройки", str(error))
            return
        self.statusBar().showMessage(f"Настройки сохранены: {self.config.path}", 5000)

    def save_config_as(self) -> None:
        start = str(self.config.path or PROFILES_DIR / f"{self.config.oven_id}.toml")
        name, _ = QFileDialog.getSaveFileName(
            self, "Сохранить файл печи", start, "TOML (*.toml)")
        if not name:
            return
        path = Path(name)
        if path.suffix.lower() != ".toml":
            path = path.with_suffix(".toml")
        self.config.path = path
        self.save_config()
        self._update_title()

    # ------------------------------------------------------------ export

    def export_csv(self) -> None:
        if not len(self.session):
            self._info("Экспорт CSV", "Нет принятых отсчётов.")
            return
        try:
            start = str(self.config.export_copy_path())
        except ValueError as error:
            self._error("Проверь gui.csv", str(error))
            return
        name, _ = QFileDialog.getSaveFileName(
            self, "Экспорт телеметрии в CSV", start, "CSV (*.csv)")
        if not name:
            return
        path = Path(name)
        if path.suffix.lower() != ".csv":
            path = path.with_suffix(".csv")
        try:
            self.session.export_csv(path)
        except FileExistsError:
            self._error("Файл уже существует",
                        f"{path}\nСуществующие записи не перезаписываются; выбери другое имя.")
            return
        except OSError as error:
            self._error("Не удалось записать CSV", str(error))
            return
        self._exported_rows = len(self.session)
        self.statusBar().showMessage(f"Экспортировано {len(self.session)} строк: {path}", 8000)

    # -------------------------------------------------------- controller

    def _exchange(self, operation: str, profile: dict | None = None) -> None:
        if self.worker is not None:
            self._info("Идёт запись",
                       "Останови запись: обмен настройками требует монопольного доступа к порту.")
            return
        if self.config_worker is not None:
            return
        port = self._resolve_port()
        if not port:
            return
        worker = ConfigWorker(port, self.config.baud, operation, profile, self)
        worker.succeeded.connect(self._on_config_result)
        worker.failed.connect(self._on_config_failed)
        worker.finished.connect(self._on_config_finished)
        self.config_worker = worker
        self.read_action.setEnabled(False)
        self.write_action.setEnabled(False)
        self.capture_action.setEnabled(False)
        self.status_mode.setText("Обмен настройками с контроллером…")
        worker.start()

    def read_controller(self) -> None:
        self._exchange("get", self.config.upload_profile())

    def write_controller(self) -> None:
        profile = self.config.upload_profile()
        try:
            link.validate_profile(profile)
        except ValueError as error:
            self._error("Настройки не готовы", str(error))
            return
        self._exchange("set", profile)

    def _on_config_result(self, operation: str, result: dict) -> None:
        if operation == "get":
            if "thermal_model" in result:
                self.config.extra["thermal_model"] = result["thermal_model"]
            for item in result.get("channels", []):
                try:
                    channel = self.config.channel(item["channel"])
                except ValueError:
                    continue
                for key in link.POWER_FIELDS:
                    if key in item:
                        setattr(channel, key, item[key])
            for key in ("sound", "data_output"):
                if key in result:
                    self.config.extra[key] = result[key]
            if self.config.path is not None:
                try:
                    self.config.save()
                except (OSError, ValueError, FileExistsError) as error:
                    self._error("Настройки прочитаны, но файл не сохранён", str(error))
            self._info("Настройки прочитаны", self._describe(result)
                       + "\n\nНагрев не запускается. Start/Stop — кнопками панели контроллера.")
        else:
            self._info("Настройки записаны",
                       "Контроллер сохранил настройки во flash, обратное чтение совпало.\n"
                       + self._describe(result) + "\n"
                       "Нагрев не запущен. Start/Stop — кнопками панели контроллера.")
        self._update_plan()

    def _on_config_failed(self, text: str) -> None:
        self._error("Обмен с контроллером не удался", text)

    def _on_config_finished(self) -> None:
        self.config_worker = None
        self.read_action.setEnabled(True)
        self.write_action.setEnabled(True)
        self.capture_action.setEnabled(True)
        self.status_mode.setText("Обмен настройками завершён")

    @staticmethod
    def _describe(config: dict) -> str:
        lines = []
        for item in config.get("channels", []):
            lines.append(f"H{item['channel']}: Enable={item['enabled']}, "
                         f"Temp={item['target_c']} °C, Time={item['minutes']} мин "
                         f"(0=Inf), Lead={item['lead_s']} с")
            if "pwm_period_s" in item:
                lines[-1] += f", PWM={item['pwm_period_s']} с"
        for key, title in (("sound", "Sound"), ("data_output", "Data output")):
            if key in config:
                lines.append(f"{title}: {'on' if config[key] else 'off'}")
        if "thermal_model" in config:
            model = config["thermal_model"]
            lines.append(f"H{model['channel']}: Profile "
                         f"{'On' if model['control_enabled'] else 'Off'}, "
                         f"{model['control_min_c']:g}–{model['control_max_c']:g} °C, "
                         f"ID {model['controller_tag']:08x}")
        return "\n".join(lines)

    # -------------------------------------------------------------- misc

    def _error(self, title: str, text: str) -> None:
        QMessageBox.critical(self, title, text)

    def _info(self, title: str, text: str) -> None:
        QMessageBox.information(self, title, text)

    def show_about(self) -> None:
        self._info(
            "О программе",
            "Запись телеметрии нагревательного стола по UART.\n\n"
            "График H1/H2 строится в реальном времени, пунктир — план точек прогрева.\n"
            "Потолочная температура ограничивает только шкалу: защита от перегрева "
            "выполняется прошивкой (300 °C, датчик, LCD).\n"
            "Пуск и остановка нагрева — только кнопками панели контроллера.\n\n"
            "Экспорт CSV совместим с --analyze и --fit-profile.",
        )

    def closeEvent(self, event) -> None:
        if self.worker is not None:
            self.worker.request_stop()
            self.worker.wait(2000)
        if self.config_worker is not None:
            self.config_worker.wait(6000)
        self._close_recorder()
        if len(self.session) > max(self._exported_rows, self._saved_rows):
            answer = QMessageBox.question(
                self, "Несохранённые данные",
                "В записи есть отсчёты, не экспортированные в CSV. Сохранить их?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.StandardButton.Yes:
                self.export_csv()
                if len(self.session) > self._exported_rows:
                    event.ignore()
                    return
        event.accept()
