"""Main window: live heating curve, plan reference and recording controls."""

import copy
from pathlib import Path

import pyqtgraph as pg
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (
    QDialog, QFileDialog, QLabel, QMainWindow, QMessageBox, QSplitter,
    QToolBar, QVBoxLayout, QWidget,
)

try:
    from .. import controller_link as link
    from ..profile_io import save_profile
    from ..read_telemetry import select_port
    from .config import OvenConfig
    from .link_worker import LinkWorker
    from .program_editor import ProgramEditor
    from .session import CsvRecorder, EventLog, SessionBuffer, plan_series
    from .settings_dialog import SettingsDialog
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from profile_io import save_profile
    from read_telemetry import select_port
    from gui.config import OvenConfig
    from gui.link_worker import LinkWorker
    from gui.program_editor import ProgramEditor
    from gui.session import CsvRecorder, EventLog, SessionBuffer, plan_series
    from gui.settings_dialog import SettingsDialog


H1_COLOR = "#c0392b"
H2_COLOR = "#1f618d"
PLAN_COLOR = "#7f8c8d"
FAULT_TEXT = {0: "норма", 1: "ошибка датчика", 2: "перегрев", 3: "ошибка flash", 4: "ошибка профиля", 5: "ошибка LCD", 6: "перезапуск watchdog"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROFILES_DIR = PROJECT_ROOT / "scripts" / "profiles"
REFRESH_MS = 250


class MainWindow(QMainWindow):
    def __init__(self, config: OvenConfig | None = None, parent=None):
        super().__init__(parent)
        self.config = config or OvenConfig.default()
        self.session = SessionBuffer()
        self.link: LinkWorker | None = None
        self.recorder: CsvRecorder | None = None
        self.device_caps: dict = {}
        self.device_state: dict = {}
        self.device_status: dict = {}
        self.device_diag: dict = {}
        self._diag_result_context: dict | None = None
        self._diag_alt = 0
        self.device_models: dict = {}
        self.event_log: EventLog | None = None
        self._active_bundle: dict | None = None
        self._snapshot_paths: dict[int, Path] = {}
        self._device_ready = False
        self._draft_dirty = False
        self._start_pending = False
        self._closing = False
        self._close_ready = False
        self._disconnecting = False
        self._save_tokens: set[int] = set()
        self._flash_problem: str | None = None
        self._close_save_errors: list[str] = []
        self._close_discarded_rows = 0
        self._drawn_revision = -1
        self._exported_rows = 0
        self._saved_rows = 0
        self._restart_items: list[pg.InfiniteLine] = []

        self.setMinimumSize(1100, 650)
        self._build_plot()
        self._build_central()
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
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(500)
        self.poll_timer.timeout.connect(self._poll_device)
        self.poll_timer.start()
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
    def _build_central(self) -> None:
        self.editor = ProgramEditor(self.config)
        self.editor.changed.connect(self._draft_changed)
        self.editor.selection_changed.connect(self._program_selected)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.editor)
        splitter.addWidget(self.plot)
        splitter.setSizes([420, 900])
        self.setCentralWidget(splitter)

    def _build_actions(self) -> None:
        self.capture_action = QAction("Подключиться", self)
        self.capture_action.setToolTip(
            "Подключиться к контроллеру и записывать телеметрию. Подключение не запускает нагрев.")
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

        self.read_action = QAction("Прочитать набор из контроллера", self)
        self.read_action.setToolTip("INFO, CSTATE, GET2, MGET, PGET и SGET; чтение разрешено при нагреве.")
        self.read_action.triggered.connect(self.read_controller)

        self.import_action = QAction("Заменить редактор набором из контроллера…", self)
        self.import_action.setToolTip(
            "Заменить черновик последним прочитанным набором. Файл TOML не сохраняется автоматически.")
        self.import_action.triggered.connect(self.import_controller)

        self.apply_action = QAction("Применить в RAM", self)
        self.apply_action.setToolTip("CBEGIN…CAPPLY: без записи flash и без запуска нагрева.")
        self.apply_action.triggered.connect(self.apply_controller)

        self.write_action = QAction("Сохранить все профили во flash", self)
        self.write_action.setToolTip(
            "Записать весь набор редактора: все программы и ступени, обе модели и общие настройки. "
            "Нагрев должен быть остановлен; сохранение не запускает печь.")
        self.write_action.triggered.connect(self.write_controller)

        self.csave_action = QAction("Сохранить активное (CSAVE)", self)
        self.csave_action.triggered.connect(self.csave_controller)

        self.restore_action = QAction("Восстановить сохранённое", self)
        self.restore_action.triggered.connect(self.restore_controller)

        self.select_action = QAction("Выбрать в контроллере", self)
        self.select_action.setToolTip("SELECT: выбор без запуска и без записи во flash.")
        self.select_action.triggered.connect(self.select_controller)

        self.start_action = QAction("Запустить выбранную", self)
        self.start_action.setToolTip(
            "При необходимости загрузить текущий набор в RAM, выбрать программу и запустить нагрев автономно.")
        self.start_action.triggered.connect(self.start_controller)

        self.stop_action = QAction("Стоп", self)
        self.stop_action.setToolTip("STOP: выключает оба выхода и не снимает аварию.")
        self.stop_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        self.stop_action.triggered.connect(self.stop_controller)
        for action in (self.read_action, self.apply_action, self.write_action,
                       self.csave_action, self.restore_action, self.select_action,
                       self.start_action, self.stop_action):
            action.setEnabled(False)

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
        oven_menu.addAction(self.import_action)
        oven_menu.addAction(self.apply_action)
        oven_menu.addAction(self.write_action)
        oven_menu.addSeparator()
        oven_menu.addAction(self.csave_action)
        oven_menu.addAction(self.restore_action)
        oven_menu.addAction(self.select_action)
        oven_menu.addSeparator()
        oven_menu.addAction(self.start_action)
        oven_menu.addAction(self.stop_action)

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
        toolbar.addAction(self.start_action)
        toolbar.addAction(self.stop_action)
        toolbar.addAction(self.settings_action)
        toolbar.addSeparator()
        toolbar.addAction(self.apply_action)
        toolbar.addAction(self.select_action)
        toolbar.addSeparator()
        toolbar.addAction(self.follow_action)
        toolbar.addAction(self.auto_y_action)
        toolbar.addAction(self.reset_view_action)
        self.addToolBar(toolbar)
        # A separate row keeps the full-library write button visible instead of
        # hiding it in the overflow menu on narrower screens.
        self.addToolBarBreak()
        self.flash_toolbar = QToolBar("Сохранение профилей", self)
        self.flash_toolbar.setMovable(False)
        self.flash_toolbar.addAction(self.write_action)
        self.addToolBar(self.flash_toolbar)

    def _build_status(self) -> None:
        self.status_mode = QLabel("Остановлено")
        self.status_port = QLabel("Порт: не выбран")
        self.status_file = QLabel("Файл: —")
        self.status_count = QLabel("Отсчётов: 0")
        self.status_program = QLabel("Программа: —")
        self.status_write = QLabel("Flash: —")
        self.status_write.setMargin(4)
        self.status_h1 = QLabel("H1: —")
        self.status_h2 = QLabel("H2: —")
        bar = self.statusBar()
        bar.addWidget(self.status_mode, 1)
        bar.addPermanentWidget(self.status_write)
        bar.addPermanentWidget(self.status_port)
        bar.addPermanentWidget(self.status_file)
        bar.addPermanentWidget(self.status_count)
        bar.addPermanentWidget(self.status_program)
        bar.addPermanentWidget(self.status_h1)
        bar.addPermanentWidget(self.status_h2)

    # ------------------------------------------------------------- state

    def _update_title(self) -> None:
        source = str(self.config.path) if self.config.path else "файл не выбран"
        self.setWindowTitle(f"Печь: {self.config.name} — {source}")

    def _active_state(self) -> dict:
        return dict(self._active_bundle.get("state", {})) if self._active_bundle else {}

    def _active_ready(self) -> bool:
        """The snapshot describes the device only while its hash still matches."""
        if not self._active_bundle or not self.device_state:
            return False
        active = self._active_state().get("active_hash")
        return active is not None and active == self.device_state.get("active_hash")

    def _active_programs(self) -> tuple[dict, ...]:
        if not self._active_ready():
            return ()
        return tuple(self._active_bundle.get("programs", []))

    def _active_program(self, slot: int) -> dict | None:
        programs = self._active_programs()
        return programs[slot - 1] if 1 <= slot <= len(programs) else None

    def _diag_channel(self) -> int | None:
        """The channel DIAG should describe right now, or None while unknown."""
        if not self._active_ready():
            return None
        selected = int(self.device_status.get("selected", 0))
        if selected:
            program = self._active_program(selected)
            return program.get("channel") if program else None
        channels = self._active_bundle.get("channels") or []
        enabled = [item["channel"] for item in channels if item.get("enabled")]
        if len(enabled) == 1:
            return enabled[0]
        candidates = enabled or [1, 2]
        return candidates[getattr(self, "_diag_alt", 0) % len(candidates)]

    def _diag_current(self) -> dict | None:
        """DIAG result only while it still matches its own context."""
        diag = self.device_diag
        context = getattr(self, "_diag_result_context", None)
        if not diag or not context:
            return None
        if self.link is not context.get("link"):
            return None
        if context.get("slot") != int(self.device_status.get("selected", 0)):
            return None
        if context.get("hash") != self.device_state.get("active_hash"):
            return None
        if diag.get("channel") != context.get("channel"):
            return None
        return diag

    def _slot_for_program(self, program) -> int | None:
        """Map the draft program to the device slot only by exact wire content."""
        if program is None:
            return 0
        wire = link.wire_programs([program.to_dict()])[0]
        for slot, active in enumerate(self._active_programs(), 1):
            if active == wire:
                return slot
        return None

    def _set_active_bundle(self, bundle: dict) -> None:
        snapshot = copy.deepcopy(bundle)
        snapshot["programs"] = link.wire_programs(bundle.get("programs", []))
        snapshot["state"] = dict(bundle.get("state", {}))
        snapshot["models"] = dict(bundle.get("models", {}))
        self._active_bundle = snapshot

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
        program = self.editor.current_program() if hasattr(self, "editor") else None
        if program is None:
            times, values = plan_series(self.config.points, self.config.max_temp_c)
        else:
            times, values = [], []
            moment = self.session.duration if self.session.time else 0.0
            for step in program.steps:
                duration = step.hold_min * 60 if step.hold_min else 15 * 60
                times.extend((moment, moment + duration))
                values.extend((step.target_c, step.target_c))
                moment += duration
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
        """Actual setpoint history from telemetry, not the selected draft program."""
        for channel, curve in ((1, self.target_h1), (2, self.target_h2)):
            times, values = [], []
            for moment, value in zip(self.session.time, self.session.targets[channel]):
                if value == value:
                    times.append(moment)
                    values.append(value)
            curve.setData(times, values, connect="finite")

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
        row = self.session.last_row()
        active_channels = None
        if self.link is not None:
            selected = int(self.device_status.get("selected", (self._active_bundle or {}).get("selected_program", 0)))
            program = self._active_program(selected)
            if program is not None:
                active_channels = {program["channel"]}
            elif not selected and self._active_ready() and "channels" in self._active_bundle:
                active_channels = {item["channel"] for item in self._active_bundle["channels"]
                                   if item["enabled"]}
            elif row and all(f"h{i}_enabled" in row for i in (1, 2)):
                active_channels = {i for i in (1, 2) if str(row[f"h{i}_enabled"]) == "1"}
        for channel, label, curve, target_curve in (
                (1, self.status_h1, self.curve_h1, self.target_h1),
                (2, self.status_h2, self.curve_h2, self.target_h2)):
            visible = active_channels is None or channel in active_channels
            label.setVisible(visible)
            curve.setVisible(visible)
            target_curve.setVisible(visible)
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
        if self.link is None:
            if not self.session.time:
                self.status_mode.setText("Остановлено")
            elif self._saved_rows:
                self.status_mode.setText("Запись остановлена — CSV на диске, экспорт сделает копию")
            else:
                self.status_mode.setText("Запись остановлена — данные только в памяти")
            return
        if row is None and not self.device_status:
            self.status_mode.setText("Ожидаю данные. Включи Options → Data output → On.")
            return
        fault = int(self.device_status.get("fault", (row or {}).get("fault", 0)) or 0)
        channel = int(self.device_status.get("fault_channel", (row or {}).get("fault_channel", 0)) or 0)
        if fault:
            detail = FAULT_TEXT.get(fault, f"код {fault}")
            where = f", H{channel}" if channel else ""
            self.status_mode.setText(f"Ошибка контроллера: {detail}{where}")
            return
        running = self.device_status.get("running", (row or {}).get("running") == "1")
        state = "идёт нагрев" if running else "нагрев остановлен"
        self.status_mode.setText(f"Подключено: {state}")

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
        if self.link is None:
            self.start_capture()
        else:
            self.stop_capture()

    def _actual_target(self) -> int | None:
        selected = int(self.device_status.get("selected", 0))
        program = self._active_program(selected)
        if program is not None:
            steps = program["steps"]
            stage = max(1, min(int(self.device_status.get("stage", 1)), len(steps)))
            return steps[stage - 1]["target_c"]
        row = self.session.last_row()
        if row:
            for channel in (1, 2):
                if row.get(f"h{channel}_enabled") == "1" and row.get(f"h{channel}_target_c"):
                    return int(row[f"h{channel}_target_c"])
        return None

    def _open_recorder(self) -> CsvRecorder:
        return CsvRecorder(self.config.resolve_csv_path(
            unique=True, target_c=self._actual_target()))

    def _log_event(self, event: str, **data) -> None:
        if self.event_log is not None:
            self.event_log.write(event, **data)

    def _start_event_log(self) -> None:
        if self.recorder is None:
            return
        path = self.recorder.path.with_name(self.recorder.path.stem + ".events.jsonl")
        try:
            self.event_log = EventLog(path)
        except OSError:
            self.event_log = None
            return
        state = self._active_state()
        snapshot = None
        if state.get("active_hash") is not None:
            try:
                snapshot = self._snapshot_paths.get(int(state["active_hash"]))
            except (TypeError, ValueError):
                snapshot = None
        self._log_event("segment_start", hash=state.get("active_hash"),
                        state=state, status=self.device_status, caps=self.device_caps,
                        snapshot=snapshot.name if snapshot else None,
                        programs=[program["name"] for program in self._active_programs()])

    def _write_snapshot(self) -> Path | None:
        """Immutable sidecar for the device set, one file per active hash."""
        if self.recorder is None or not self._active_bundle or not self._active_ready():
            return None
        state = self._active_state()
        try:
            value = int(state.get("active_hash"))
        except (TypeError, ValueError):
            return None
        existing = self._snapshot_paths.get(value)
        if existing is not None and existing.exists():
            return existing
        path = self.recorder.path.with_name(
            f"{self.recorder.path.stem}-applied-{value:08x}.toml")
        if path.exists():
            self._snapshot_paths[value] = path
            return path
        bundle = self._active_bundle
        profile = {"version": 1,
                   "channels": [copy.deepcopy(item) for item in bundle.get("channels", [])],
                   "programs": [copy.deepcopy(item) for item in bundle.get("programs", [])]}
        for key in ("sound", "data_output", "selected_program"):
            if key in bundle:
                profile[key] = copy.deepcopy(bundle[key])
        models = {str(channel): copy.deepcopy(model)
                  for channel, model in bundle.get("models", {}).items() if model}
        if models:
            profile["models"] = models
            profile["thermal_model"] = copy.deepcopy(next(iter(models.values())))
        device = {key: state.get(key) for key in
                  ("revision", "active_hash", "saved_hash", "dirty", "ram") if key in state}
        if device:
            profile["device"] = device
        try:
            save_profile(path, profile)
        except (OSError, ValueError):
            return None
        self._snapshot_paths[value] = path
        return path

    def start_capture(self) -> None:
        if self._closing or self._disconnecting:
            return
        try:
            self.config.validate()
        except ValueError as error:
            self._error("Проверь настройки печи", str(error))
            return
        port = self._resolve_port()
        if not port:
            return
        self.session.clear()
        self._clear_restart_marks()
        self._drawn_revision = -1
        self._exported_rows = 0
        self._saved_rows = 0
        self._device_ready = False
        self.device_status = {}
        self._active_bundle = None
        self._snapshot_paths.clear()
        self._recording = True
        self._disconnecting = False
        link_worker = LinkWorker(port, self.config.baud, self)
        link_worker.sample.connect(self._on_sample)
        link_worker.skipped.connect(self._on_skipped)
        link_worker.connected.connect(self._link_connected)
        link_worker.disconnected.connect(self._link_disconnected)
        link_worker.job_done.connect(self._on_job_done)
        link_worker.job_failed.connect(self._on_job_failed)
        link_worker.job_unknown.connect(self._on_job_unknown)
        link_worker.job_cancelled.connect(self._on_job_cancelled)
        link_worker.finished.connect(self._on_capture_finished)
        self.link = link_worker
        self.capture_action.setText("Отключиться")
        self.capture_action.setEnabled(True)
        self.status_port.setText(f"Порт: {port}, {self.config.baud}")
        self.status_file.setText("Файл: —")
        self.status_mode.setText("Подключение…")
        link_worker.start()

    def stop_capture(self) -> None:
        if self.link is None or self._closing:
            return
        self._disconnecting = True
        self._recording = False
        self.capture_action.setEnabled(False)
        self.status_mode.setText("Отключение…")
        self.link.request_stop()

    def _ensure_recorder(self) -> None:
        if self.recorder is not None or not getattr(self, "_recording", False):
            return
        try:
            self.recorder = self._open_recorder()
        except (OSError, ValueError) as error:
            self._recording = False
            self._error("Не удалось создать CSV", str(error))
            return
        self.status_file.setText(f"Файл: {self.recorder.path.name}")
        self._write_snapshot()
        self._start_event_log()
        self.statusBar().showMessage(f"Пишу в {self.recorder.path}", 8000)

    def _on_sample(self, event) -> None:
        try:
            self.session.add(event)
        except ValueError:
            self.session.skipped += 1
            return
        self._ensure_recorder()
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

    def _link_connected(self) -> None:
        if self._closing or self._disconnecting:
            return
        self.status_mode.setText("Связь установлена; читаю состояние контроллера…")
        self._device_ready = False
        self._update_start_action()
        for action in (self.read_action, self.import_action, self.apply_action,
                       self.write_action, self.csave_action, self.restore_action,
                       self.select_action, self.stop_action):
            action.setEnabled(True)
        # A fresh connection always starts with a new snapshot; never replay a queue.
        self._submit("sync", lambda stream: link.read_bundle(
            stream, caps=getattr(stream.worker, "caps", None)))

    def _link_disconnected(self, text: str) -> None:
        self.status_mode.setText(text)
        self._device_ready = False
        self._start_pending = False
        self._update_start_action()
        self._active_bundle = None
        self.device_state = {}
        self.device_status = {}
        self.device_diag = {}
        self.status_program.setText("Программа: —")
        self._close_recorder()
        for action in (self.read_action, self.import_action, self.apply_action,
                       self.write_action, self.csave_action, self.restore_action,
                       self.select_action, self.stop_action):
            action.setEnabled(False)

    def _submit(self, name: str, function, *, priority: bool = False) -> int | None:
        if self._closing or self._disconnecting:
            return None
        if self.link is None:
            self._info("Нет связи", "Сначала подключись к контроллеру.")
            return
        try:
            token = self.link.submit(name, function, priority=priority)
            if name in ("save", "csave"):
                if not self._save_tokens:
                    self._flash_problem = None
                self._save_tokens.add(token)
                self._set_flash_badge("Запись профилей…", "busy",
                                      "Ожидается запись и проверка чтением обратно.")
                self._update_write_actions()
            return token
        except RuntimeError as error:
            self._error("Очередь команд", str(error))

    def _set_flash_badge(self, text: str, state: str, detail: str = "") -> None:
        colors = {"busy": ("#fff3cd", "#664d03"), "done": ("#d1e7dd", "#0f5132"),
                  "error": ("#f8d7da", "#842029")}
        background, foreground = colors[state]
        self.status_write.setText(text)
        self.status_write.setStyleSheet(
            f"background: {background}; color: {foreground}; border-radius: 3px;")
        self.status_write.setToolTip(detail)

    def _finish_flash_job(self, token: int, name: str, *, problem: str | None = None,
                          detail: str = "") -> None:
        if name not in ("save", "csave"):
            return
        self._save_tokens.discard(token)
        if problem:
            self._flash_problem = problem
            if self._closing:
                self._close_save_errors.append(detail or problem)
        if self._save_tokens:
            self._set_flash_badge("Запись профилей…", "busy", detail)
        elif self._flash_problem:
            self._set_flash_badge(self._flash_problem, "error", detail)
        else:
            self._set_flash_badge("Запись окончена", "done",
                                  "Сохранение во flash подтверждено контроллером и проверено чтением.")
        self._update_write_actions()

    def _update_write_actions(self) -> None:
        enabled = (self.link is not None and self._device_ready and not self._closing
                   and not self._disconnecting and not self._save_tokens)
        self.write_action.setEnabled(bool(enabled))
        self.csave_action.setEnabled(bool(enabled))

    def _on_job_done(self, token: int, name: str, result) -> None:
        self._finish_flash_job(token, name)
        if self._closing:
            if name in ("save", "csave"):
                self.device_state = result.get("state", {}) if name == "save" else result
                self._log_event(name, hash=result.get("hash"), state=self.device_state,
                                ack=result.get("ack", True), reconciled=result.get("reconciled", False))
            return
        if name == "start":
            self._start_pending = False
            self.device_caps = result.get("caps", {})
            self.device_state = result["state"]
            self.device_status = result["status"]
            self.device_models = result["bundle"].get("models", {})
            self._set_active_bundle(result["bundle"])
            self._device_ready = True
            snapshot = self._write_snapshot()
            self._log_event("start", program=result["program_name"], session=result["session"],
                            hash=result["hash"], uploaded=result["uploaded"], ack=result["ack"],
                            snapshot=snapshot.name if snapshot else None)
            try:
                self._draft_dirty = link.bundle_crc(self.config.upload_profile()) != result["hash"]
            except (ValueError, TypeError):
                self._draft_dirty = True
            if self.device_status["running"]:
                message = f"Запущена {result['program_name']}"
                if result["uploaded"]:
                    message += "; набор загружен в RAM"
                if result.get("reconciled"):
                    message += "; ACK потерян, запуск подтверждён состоянием"
            else:
                message = "Запуск принят, но сеанс уже остановлен; проверь состояние контроллера"
            self.status_mode.setText(message)
            self.statusBar().showMessage(message, 15000)
            self._update_program_status()
        elif name in ("read", "sync"):
            self.device_caps = result.get("caps", {})
            self.device_state = result.get("state", {})
            self.device_models = result.get("models", {})
            self._set_active_bundle(result)
            snapshot = self._write_snapshot()
            self._log_event("bundle", hash=self.device_state.get("active_hash"),
                            saved_hash=self.device_state.get("saved_hash"),
                            snapshot=snapshot.name if snapshot else None,
                            programs=[program["name"]
                                      for program in self._active_bundle.get("programs", [])])
            self._device_ready = True
            self._update_program_status()
            if self._draft_dirty:
                message = ("Набор прочитан; черновик не изменён. "
                           "Для замены используй «Печь → Заменить редактор…»")
            else:
                message = "Набор прочитан; черновик не изменён"
            self.statusBar().showMessage(message, 10000)
            self._submit("status", lambda stream: link.status(stream))
        elif name in ("apply", "save"):
            self.device_state = result.get("state", {})
            self._draft_dirty = False
            reconciled = bool(result.get("reconciled"))
            self._log_event(name, hash=result.get("hash"), state=self.device_state,
                            ack=result.get("ack", True), reconciled=reconciled)
            if reconciled:
                message = (f"Набор применён, CRC32 {result.get('hash', 0):08x}; "
                           "ACK потерян, состояние сверено по CSTATE")
            else:
                message = f"Набор применён, CRC32 {result.get('hash', 0):08x}"
            self.statusBar().showMessage(message, 10000)
            self._submit("sync", lambda stream: link.read_bundle(
                stream, caps=getattr(stream.worker, "caps", None)))
        elif name == "status":
            self.device_status = result
            self._update_program_status()
        elif name == "diag":
            context, diag = result
            self.device_diag = diag
            self._diag_result_context = context
            self._update_program_status()
        elif name in ("csave", "crestore"):
            self.device_state = result
            if name == "crestore":
                self._active_bundle = None
                self._device_ready = False
                self.device_models = {}
                self.device_diag = {}
                self._submit("sync", lambda stream: link.read_bundle(
                    stream, caps=getattr(stream.worker, "caps", None)))
            elif self._active_ready():
                self._active_bundle["state"] = dict(result)
            self._log_event(name, state=result)
            self.statusBar().showMessage(
                "Активный набор сохранён во flash" if name == "csave"
                else "Восстановлен сохранённый набор", 8000)
        elif name == "select":
            self.device_state = result.get("state", {})
            self.device_status = result.get("status", {})
            if self._active_ready():
                self._active_bundle["state"] = dict(self.device_state)
            self._log_event("select", state=self.device_state, status=self.device_status)
            self.statusBar().showMessage("Выбор программы изменён без запуска", 8000)
            self._update_program_status()
        elif name == "stop":
            state = result.get("status") if isinstance(result, dict) else None
            if state:
                self.device_status = state
                self._update_program_status()
            self._log_event("stop", status=result)
            acked = bool(result.get("ack", True)) if isinstance(result, dict) else True
            verified = bool(result.get("verified", False)) if isinstance(result, dict) else False
            running = result.get("running") if isinstance(result, dict) else None
            if not acked and verified and running == 0:
                message = "STOP: ACK потерян, но STATUS подтверждает остановку"
            elif not acked:
                message = "STOP: подтверждение не получено, состояние выходов не доказано"
            elif not verified:
                message = "STOP: команда принята, но STATUS не подтвердил остановку"
            elif running:
                message = "STOP: контроллер сообщает, что нагрев продолжается"
            else:
                message = "STOP: оба выхода выключены"
            self.statusBar().showMessage(message, 10000)
        self._update_start_action()

    def _on_job_failed(self, token: int, name: str, text: str) -> None:
        self._finish_flash_job(token, name, problem="Ошибка записи", detail=text)
        if self._closing or self._disconnecting:
            self._log_event("job_failed", name=name, error=text)
            return
        if name == "start":
            self._start_pending = False
            self._update_start_action()
        self._log_event("job_failed", name=name, error=text)
        self.status_mode.setText(text)
        if "STOP" in text and name != "stop":
            self.statusBar().showMessage(text, 8000)
            return
        if name == "stop":
            self._info("STOP", f"{text}\n\nСостояние выходов не подтверждено.")
            return
        if name in ("select", "start") and ("STALE" in text or "изменил" in text or "актив" in text.lower()):
            self._device_ready = False
            self._update_start_action()
            self._info("Запуск отменён" if name == "start" else "SELECT",
                       "Активный набор изменился. Читаю его заново; "
                       "повтори выбор после завершения синхронизации.")
            self._submit("sync", lambda stream: link.read_bundle(
                stream, caps=getattr(stream.worker, "caps", None)))
            return
        if name in ("sync", "status", "diag"):
            return
        self._error("Команда не выполнена", text)

    def _on_job_unknown(self, token: int, name: str, text: str) -> None:
        self._finish_flash_job(token, name, problem="Запись не подтверждена", detail=text)
        self._log_event("job_unknown", name=name, error=text)
        if self._closing or self._disconnecting:
            return
        self.status_mode.setText(text)
        if name == "start":
            self._start_pending = False
            self._device_ready = False
            self._active_bundle = None
            self._update_start_action()
            self.statusBar().showMessage(
                "Результат запуска неизвестен. Читаю состояние; автоматического повтора Start нет.", 20000)
            self._submit("sync", lambda stream: link.read_bundle(
                stream, caps=getattr(stream.worker, "caps", None)))
            return
        if name in ("apply", "save"):
            self._info("Результат применения неизвестен",
                       f"{text}\n\nCABORT не откатывает уже применённый набор. "
                       "Перечитываю CSTATE и фактический набор.")
            self._submit("sync", lambda stream: link.read_bundle(
                stream, caps=getattr(stream.worker, "caps", None)))
            return
        self._error("Результат команды неизвестен", text)

    def _on_job_cancelled(self, token: int, name: str, text: str) -> None:
        self._log_event("job_cancelled", name=name, reason=text)
        self._finish_flash_job(token, name, problem="Запись не подтверждена", detail=text)
        if name == "start":
            self._start_pending = False
            self._update_start_action()
        if not self._closing:
            self.statusBar().showMessage(text, 8000)

    def _update_program_status(self) -> None:
        self.editor.set_capacity(self.device_caps)
        state = self.device_status
        if not state:
            return
        phases = {0: "остановлен", 1: "подход", 2: "выдержка", 3: "пауза",
                  4: "завершено", 5: "ошибка"}
        selected = int(state.get("selected", 0))
        program = self._active_program(selected)
        if program is not None:
            text = (f"Программа: {program['name']}, "
                    f"ступень {state['stage']}/{len(program['steps'])}")
        elif selected:
            text = f"Программа: слот {selected} — прочитай набор"
        else:
            text = "Программа: Manual"
        text += f", {phases.get(int(state.get('phase', 0)), '—')}"
        remaining = int(state.get("remaining_ms", 0))
        if remaining != 0xFFFFFFFF and selected:
            text += f", осталось {remaining // 60000}:{remaining // 1000 % 60:02d}"
        stage = int(state.get("stage", 0))
        explicit_pwm = (program is not None and 1 <= stage <= len(program["steps"])
                        and program["steps"][stage - 1].get("ramp_cutoff_delta_c", 0) > 0)
        diag = self._diag_current()
        if diag:
            text += f", H{diag.get('channel')}: P={diag.get('power_permille', 0) / 10:.0f}%"
            peak = diag.get("coast_peak_c")
            if peak is not None and not explicit_pwm:
                text += f", пик {peak:.1f} °C"
            if not explicit_pwm and diag.get("model_enabled") and not diag.get("model_ready"):
                text += ", модель не готова"
        self.status_program.setText(text)
        if self.device_state:
            state = self.device_state
            self.status_program.setToolTip(
                f"revision {state.get('revision')}, "
                f"active {state.get('active_hash', 0):08x}, "
                f"saved {state.get('saved_hash', 0):08x}, "
                f"dirty {state.get('dirty')}, RAM {state.get('ram')}")

    def _poll_device(self) -> None:
        if self._closing or self._disconnecting or self.link is None or not self._device_ready or not self.link.idle:
            return
        if getattr(self, "_poll_diag", False):
            channel = self._diag_channel()
            if channel is None:
                self._submit("status", lambda stream: link.status(stream))
            else:
                context = {
                    "channel": channel,
                    "slot": int(self.device_status.get("selected", 0)),
                    "hash": self.device_state.get("active_hash"),
                    "link": self.link,
                }

                def request(stream, ch=channel, ctx=context):
                    return ctx, link.diag(stream, ch)

                self._submit("diag", request)
                if not int(self.device_status.get("selected", 0)):
                    self._diag_alt = getattr(self, "_diag_alt", 0) + 1
        else:
            self._submit("status", lambda stream: link.status(stream))
        self._poll_diag = not getattr(self, "_poll_diag", False)

    def _close_recorder(self) -> None:
        recorder, self.recorder = self.recorder, None
        if recorder is None:
            return
        self._log_event("segment_end", rows=recorder.rows)
        if self.event_log is not None:
            self.event_log.close()
            self.event_log = None
        try:
            recorder.close()
        except OSError:
            pass
        self._saved_rows = recorder.rows
        self._snapshot_paths.clear()
        self.status_file.setText(f"Файл: {recorder.path.name} ({recorder.rows})")

    def _on_capture_finished(self) -> None:
        accepted = self.link.accepted if self.link is not None else 0
        self._close_recorder()
        self.link = None
        self._disconnecting = False
        self._device_ready = False
        self._start_pending = False
        self._recording = False
        self.capture_action.setText("Подключиться")
        self.capture_action.setEnabled(True)
        self.status_mode.setText("Отключено" if not accepted
                                 else "Отключено — CSV на диске, экспорт сделает копию")
        self.refresh()
        self._update_start_action()
        if self._closing:
            if self._close_save_errors:
                detail = "\n".join(dict.fromkeys(self._close_save_errors))
                self._cancel_close()
                self._error("Сохранение во flash не подтверждено",
                            f"{detail}\n\nОкно оставлено открытым. Переподключись и прочитай набор "
                            "из контроллера перед повторной записью.")
            else:
                self._close_ready = True
                QTimer.singleShot(0, self.close)

    # ----------------------------------------------------------- settings

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.config, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.apply_config(dialog.result_config())

    def apply_config(self, config: OvenConfig) -> None:
        self.config = config
        self._draft_dirty = False
        self.editor.set_config(config)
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

    def _draft_changed(self) -> None:
        self._draft_dirty = True
        self.statusBar().showMessage(
            "Черновик изменён на ПК; на контроллер пока не отправлен", 5000)

    def _program_selected(self, program) -> None:
        self._update_plan()
        self._update_start_action()

    def _update_start_action(self) -> None:
        state = self.device_status
        self.start_action.setEnabled(
            self.link is not None and self._device_ready and not self._start_pending
            and not self._closing and not self._disconnecting
            and self.editor.current_program() is not None
            and not state.get("running") and not state.get("fault") and state.get("lcd_ok", 1))
        self._update_write_actions()

    def _link_profile(self) -> dict | None:
        profile = self.config.upload_profile()
        if "thermal_model" not in profile and not profile.get("models"):
            answer = QMessageBox.question(
                self, "Нет модели в файле",
                "В файле печи нет thermal_model. Полный набор передаст пустые модели "
                "и отключит Profile на контроллере. Продолжить?")
            if answer != QMessageBox.StandardButton.Yes:
                return None
        if not self.config.programs and not self.config._programs_present:
            answer = QMessageBox.question(
                self, "Нет программ в файле",
                "В файле печи нет секции programs. Полный набор очистит библиотеку "
                "программ на контроллере. Продолжить?")
            if answer != QMessageBox.StandardButton.Yes:
                return None
        try:
            link.validate_profile(profile)
            link.validate_bundle_targets(profile)
        except ValueError as error:
            self._error("Набор не готов", str(error))
            return None
        return profile

    def read_controller(self) -> None:
        if self.link is None:
            self._info("Нет связи", "Сначала подключись к контроллеру.")
            return
        self._submit("read", lambda stream: link.read_bundle(
            stream, caps=getattr(stream.worker, "caps", None)))

    def import_controller(self) -> None:
        if not self._active_bundle or not self._active_ready():
            self._info("Нет активного снимка",
                       "Сначала прочитай набор из контроллера. "
                       "Автосинхронизация сама редактор не заменяет.")
            if self.link is not None:
                self._submit("sync", lambda stream: link.read_bundle(
                    stream, caps=getattr(stream.worker, "caps", None)))
            return
        answer = QMessageBox.question(
            self, "Заменить редактор",
            "Заменить текущий черновик последним прочитанным набором контроллера?\n\n"
            "Файл TOML не будет сохранён автоматически: после замены его нужно "
            "сохранить отдельной командой.")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.config.apply_device_bundle(self._active_bundle)
        self._draft_dirty = False
        self.editor.set_config(self.config)
        self._update_plan()
        self._update_ceiling()
        self.statusBar().showMessage(
            "Редактор заменён набором контроллера; файл печи не перезаписан", 10000)

    def apply_controller(self) -> None:
        profile = self._link_profile()
        if profile is not None:
            self._submit("apply", lambda stream: link.upload_bundle(
                stream, profile, mode="apply", caps=getattr(stream.worker, "caps", None)))

    def write_controller(self) -> None:
        profile = self._link_profile()
        if profile is not None:
            profile = copy.deepcopy(profile)
            self._submit("save", lambda stream: link.upload_bundle(
                stream, profile, mode="save", caps=getattr(stream.worker, "caps", None)))

    def csave_controller(self) -> None:
        self._submit("csave", lambda stream: link.save_active(stream))

    def restore_controller(self) -> None:
        self._submit("crestore", lambda stream: link.restore_saved(stream))

    def select_controller(self) -> None:
        program = self.editor.current_program()
        if program is None:
            slot = 0
        elif not self._active_ready():
            self._info("Нужен активный снимок",
                       "Сначала прочитай набор из контроллера. "
                       "Черновик и активный набор сейчас не сверены.")
            if self.link is not None:
                self._submit("sync", lambda stream: link.read_bundle(
                    stream, caps=getattr(stream.worker, "caps", None)))
            return
        else:
            slot = self._slot_for_program(program)
            if slot is None:
                self._error(
                    "Программа ещё не в контроллере",
                    "Эта программа или её ступени не совпадают с активным набором. "
                    "Сначала примени набор, дождись синхронизации и повтори выбор.")
                return
        expected_hash = self._active_state().get("active_hash")
        self._submit("select", lambda stream: link.select_program(
            stream, slot, expected_hash=expected_hash))

    def start_controller(self) -> None:
        if self._start_pending:
            return
        if self.link is None:
            self._info("Нет связи", "Сначала подключись к контроллеру.")
            return
        program = self.editor.current_program()
        if program is None:
            self._info("Выбери программу", "Выбери нужную программу в дереве слева.")
            return
        profile = self._link_profile()
        if profile is None:
            return
        # Editing the tree after this click cannot change the queued run.
        frozen = copy.deepcopy(profile)
        name = program.name
        self._start_pending = True
        self._update_start_action()
        token = self._submit("start", lambda stream: link.start_program(
            stream, frozen, name, caps=getattr(stream.worker, "caps", None)))
        if token is None:
            self._start_pending = False
            self._update_start_action()

    def stop_controller(self) -> None:
        self._submit("stop", lambda stream: link.stop_session(
            stream, caps=getattr(stream.worker, "caps", None)), priority=True)

    # -------------------------------------------------------------- misc

    def _error(self, title: str, text: str) -> None:
        if not self._closing or self._close_ready:
            QMessageBox.critical(self, title, text)

    def _info(self, title: str, text: str) -> None:
        if not self._closing:
            QMessageBox.information(self, title, text)

    def show_about(self) -> None:
        self._info(
            "О программе",
            "Запись телеметрии нагревательного стола по UART.\n\n"
            "Слева дерево печи и редактор программ, справа график H1/H2 и история целей.\n"
            "Набор читается и загружается через CONTROL_INTERFACE v5: Apply в RAM, "
            "CCOMMIT во flash, CSAVE, CRESTORE, SELECT.\n"
            "Подключение обновляет только снимок устройства; редактор и TOML не меняются. "
            "Для замены черновика есть отдельное действие в меню «Печь».\n"
            "Кнопка «Стоп» выключает выходы, но не снимает аварию; ACK и STATUS проверяются "
            "отдельно. «Запустить выбранную» проверяет набор, при необходимости загружает его "
            "в RAM, выбирает программу и отправляет Arm/Start. Закрытие GUI не останавливает "
            "автономный нагрев; сохранение во flash остаётся отдельным действием.\n"
            "Потолочная температура ограничивает только шкалу: защита от перегрева "
            "выполняется прошивкой (300 °C, датчик, LCD).\n\n"
            "CSV остаётся 16-польным и совместим с --analyze и --fit-profile; "
            "рядом пишутся журнал событий и снимок на каждый active_hash с обеими моделями.",
        )

    def closeEvent(self, event) -> None:
        if self._closing and not self._close_ready:
            event.ignore()
            return
        if len(self.session) > max(self._exported_rows, self._saved_rows, self._close_discarded_rows):
            answer = QMessageBox.question(
                self, "Несохранённые данные",
                "В записи есть отсчёты, не экспортированные в CSV. Сохранить их?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                if self._closing:
                    self._cancel_close()
                event.ignore()
                return
            if answer == QMessageBox.StandardButton.Yes:
                self.export_csv()
                if len(self.session) > self._exported_rows:
                    if self._closing:
                        self._cancel_close()
                    event.ignore()
                    return
            else:
                # This close event is retried after QThread.finished; do not ask
                # twice about the same data already discarded explicitly.
                self._close_discarded_rows = len(self.session)
        if self._close_ready or self.link is None:
            self._closing = True
            self.timer.stop()
            self.poll_timer.stop()
            self._recording = False
            self._close_recorder()
            event.accept()
            return
        self._closing = True
        self._close_save_errors.clear()
        self.timer.stop()
        self.poll_timer.stop()
        self.editor.setEnabled(False)
        self.menuBar().setEnabled(False)
        for toolbar in self.findChildren(QToolBar):
            toolbar.setEnabled(False)
        self.status_mode.setText("Завершение работы…")
        self.statusBar().showMessage("Завершаю запись во flash и закрываю USART…" if self._save_tokens
                                     else "Закрываю USART…")
        self._update_start_action()
        worker = self.link
        worker.request_stop(finish_saves=True)
        event.ignore()
        if not worker.isRunning():
            self._on_capture_finished()

    def _cancel_close(self) -> None:
        self._closing = False
        self._close_ready = False
        self._close_discarded_rows = 0
        self.editor.setEnabled(True)
        self.menuBar().setEnabled(True)
        for toolbar in self.findChildren(QToolBar):
            toolbar.setEnabled(True)
        self.timer.start()
        self.poll_timer.start()
        self._update_start_action()
