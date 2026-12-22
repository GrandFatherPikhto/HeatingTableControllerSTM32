"""Tree and form editor for named programs; it never talks to the controller."""

import uuid

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox, QDoubleSpinBox, QFormLayout, QHeaderView, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QTreeWidget, QTreeWidgetItem, QTreeWidgetItemIterator, QVBoxLayout, QWidget, QScrollArea,
)

try:
    from .. import controller_link as link
    from .config import OvenConfig, Program, ProgramStep
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from gui.config import OvenConfig, Program, ProgramStep


STEP_COLUMNS = ("Цель, °C", "Выдержка, мин", "Разгон, %", "До цели, °C", "Подход, %", "Авария, °C")


def _unique_name(config: OvenConfig, base: str) -> str:
    names = {program.name for program in config.programs}
    for index in range(1, 100):
        suffix = "" if index == 1 else str(index)
        candidate = f"{base[:12]}{suffix}"[:12]
        if candidate not in names:
            return candidate
    return f"P{uuid.uuid4().hex[:6]}"[:12]


class ProgramEditor(QWidget):
    changed = pyqtSignal()
    selection_changed = pyqtSignal(object)

    def __init__(self, config: OvenConfig, parent=None):
        super().__init__(parent)
        self.config = config
        self._current: Program | None = None
        self._loading = False
        self.capacity = link.CONFIG_CAPACITY
        self.capacity_from_device = False

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(("Печь и программы", "Ступеней"))
        self.tree.setMinimumWidth(260)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemSelectionChanged.connect(self._tree_selected)

        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(12)
        self.name_edit.editingFinished.connect(self._name_changed)
        self.channel_combo = QComboBox()
        self.channel_combo.addItem("H1", 1)
        self.channel_combo.addItem("H2", 2)
        self.channel_combo.currentIndexChanged.connect(self._channel_changed)
        self.pwm_spin = QSpinBox()
        self.pwm_spin.setRange(*link.LIMITS["pwm_period_s"])
        self.pwm_spin.setSuffix(" с")
        self.pwm_spin.valueChanged.connect(self._pwm_changed)

        self.control_spins = {}
        labels = {
            "heater_response_s": "Время реакции нагревателя, с",
            "integral_time_s": "Интегральная коррекция, с",
            "coast_allowance_c": "Допуск прогнозируемого пика, °C",
        }
        tips = {
            "heater_response_s": "Реакция внутреннего регулятора энергии нагревателя при отступе 0, не длительность разгона. Больше — плавнее. По умолчанию 15 с.",
            "integral_time_s": "Компенсация установившейся ошибки в пределах ±5 °C от цели. Больше — медленнее; 0 — выключена. При ненулевом отступе подстраивает мощность подхода максимум на ±10 процентных пунктов, в пределах 0…мощность разгона. Ошибка 1 °C за указанное время меняет мощность на 1 процентный пункт. Подход 0 остаётся выключенным. Сброс при остановке и смене ступени.",
            "coast_allowance_c": "При отступе 0 нагрев выключается, если рассчитанный пик выше цели на этот допуск. Точность зависит от тепловой модели. Аварийная температура задаётся в каждой ступени.",
        }
        controls = QGroupBox("Регулятор — общие параметры программы")
        control_layout = QFormLayout(controls)
        for key in link.TUNING_DEFAULTS:
            spin = QDoubleSpinBox() if key == "coast_allowance_c" else QSpinBox()
            spin.setRange(*link.TUNING_LIMITS[key])
            if key == "coast_allowance_c":
                spin.setDecimals(2)
                spin.setSingleStep(.25)
            if key in ("integral_time_s", "ramp_cutoff_delta_c"):
                spin.setSpecialValueText("Выключено")
            spin.setToolTip(tips[key])
            spin.valueChanged.connect(lambda value, field=key: self._control_changed(field, value))
            self.control_spins[key] = spin
            control_layout.addRow(labels[key], spin)
        self.model_button = QPushButton("Тепловая модель канала…")
        self.model_button.clicked.connect(self.edit_model)
        control_layout.addRow(self.model_button)
        self.cutoff_label = QLabel()
        self.cutoff_label.setWordWrap(True)
        control_layout.addRow(self.cutoff_label)
        reset_controls = QPushButton("Сбросить общие параметры")
        reset_controls.clicked.connect(self.reset_control)
        control_layout.addRow(reset_controls)

        self.steps_table = QTableWidget(0, len(STEP_COLUMNS))
        self.steps_table.setHorizontalHeaderLabels(STEP_COLUMNS)
        self.steps_table.horizontalHeader().setStretchLastSection(True)
        self.steps_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.steps_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.steps_table.cellChanged.connect(self._step_changed)
        self.steps_table.setMinimumHeight(150)
        self.steps_table.setToolTip("При ненулевом отступе до порога (цель минус отступ) заданная мощность разгона постоянна: 100% — непрерывное включение. После порога включается ШИМ с указанной мощностью подхода. При достижении цели нагрев отключается, при охлаждении на 2 °C возобновляется. Отступ 0 — модельное регулирование с начала. Подход 0 выключает нагрев до охлаждения ниже порога на 2 °C. Аварийное отключение происходит по измеренной температуре при достижении порога текущей ступени.")

        add_step = QPushButton("+ ступень")
        remove_step = QPushButton("− ступень")
        up_step = QPushButton("Выше")
        down_step = QPushButton("Ниже")
        add_step.clicked.connect(self.add_step)
        remove_step.clicked.connect(self.remove_step)
        up_step.clicked.connect(lambda: self.move_step(-1))
        down_step.clicked.connect(lambda: self.move_step(1))
        step_buttons = QHBoxLayout()
        for button in (add_step, remove_step, up_step, down_step):
            step_buttons.addWidget(button)
        step_buttons.addStretch(1)

        add_program = QPushButton("Новая программа")
        copy_program = QPushButton("Копировать")
        delete_program = QPushButton("Удалить")
        add_program.clicked.connect(self.add_program)
        copy_program.clicked.connect(self.copy_program)
        delete_program.clicked.connect(self.delete_program)
        program_buttons = QHBoxLayout()
        for button in (add_program, copy_program, delete_program):
            program_buttons.addWidget(button)
        program_buttons.addStretch(1)

        self.range_label = QLabel("Диапазон модели: —")
        self.range_label.setWordWrap(True)

        form = QGroupBox("Программа")
        form_layout = QFormLayout(form)
        form_layout.addRow("Имя на LCD", self.name_edit)
        form_layout.addRow("Канал", self.channel_combo)
        form_layout.addRow("Период ШИМ", self.pwm_spin)
        form_layout.addRow(controls)
        form_layout.addRow("Ступени", self.steps_table)
        form_layout.addRow(step_buttons)

        layout = QVBoxLayout(self)
        layout.addWidget(self.tree, 1)
        layout.addLayout(program_buttons)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form)
        layout.addWidget(scroll, 2)
        layout.addWidget(self.range_label)
        self.memory_label = QLabel()
        self.memory_label.setWordWrap(True)
        layout.addWidget(self.memory_label)
        self.set_config(config)

    # ------------------------------------------------------------- public

    def set_config(self, config: OvenConfig) -> None:
        self.config = config
        self.refresh()
        if config.programs:
            self.select_program(config.programs[0])
        else:
            self._current = None
            self._show_program(None)

    def refresh(self) -> None:
        self._loading = True
        selected_id = self._current.id if self._current else None
        self.tree.clear()
        root = QTreeWidgetItem([self.config.name or "Печь", ""])
        root.setFlags(root.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        self.tree.addTopLevelItem(root)
        root.setExpanded(True)
        programs = QTreeWidgetItem(["Программы", str(len(self.config.programs))])
        programs.setFlags(programs.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        root.addChild(programs)
        programs.setExpanded(True)
        for program in self.config.programs:
            node = QTreeWidgetItem([program.name, str(len(program.steps))])
            node.setData(0, Qt.ItemDataRole.UserRole, program.id)
            programs.addChild(node)
            for index, step in enumerate(program.steps, 1):
                hold = "∞" if (step.hold_min == 0 and index == len(program.steps)) else f"{step.hold_min} мин"
                child = QTreeWidgetItem([f"{index}. {step.target_c} °C — {hold}", ""])
                child.setData(0, Qt.ItemDataRole.UserRole, program.id)
                child.setData(1, Qt.ItemDataRole.UserRole, index - 1)
                node.addChild(child)
            node.setExpanded(True)
        self._loading = False
        self._update_memory()
        if selected_id:
            self.select_id(selected_id)

    def select_program(self, program: Program) -> None:
        self._current = program
        self.select_id(program.id)
        self._show_program(program)

    def select_id(self, program_id: str) -> None:
        iterator = QTreeWidgetItemIterator(self.tree)
        while iterator.value():
            node = iterator.value()
            if node.data(0, Qt.ItemDataRole.UserRole) == program_id:
                self.tree.setCurrentItem(node)
                return
            iterator += 1

    def current_program(self) -> Program | None:
        return self._current

    # ---------------------------------------------------------- selection

    def _tree_selected(self) -> None:
        if self._loading:
            return
        item = self.tree.currentItem()
        if item is None:
            return
        program_id = item.data(0, Qt.ItemDataRole.UserRole)
        if not program_id:
            return
        for program in self.config.programs:
            if program.id == program_id:
                self._current = program
                self._show_program(program)
                step = item.data(1, Qt.ItemDataRole.UserRole)
                if isinstance(step, int) and 0 <= step < self.steps_table.rowCount():
                    self.steps_table.selectRow(step)
                self.selection_changed.emit(program)
                return

    def _show_program(self, program: Program | None) -> None:
        self._loading = True
        enabled = program is not None
        for widget in (self.name_edit, self.channel_combo, self.pwm_spin, self.steps_table, *self.control_spins.values()):
            widget.setEnabled(enabled)
        if program is None:
            self.name_edit.clear()
            self.steps_table.setRowCount(0)
            self.range_label.setText("Диапазон модели: —")
            self._loading = False
            return
        self.name_edit.setText(program.name)
        self.channel_combo.setCurrentIndex(0 if program.channel == 1 else 1)
        self.pwm_spin.setValue(program.pwm_period_s)
        control = link.normalize_control(program.control)
        for key, spin in self.control_spins.items():
            spin.setValue(control[key])
        self.steps_table.setRowCount(0)
        for step in program.steps:
            self._append_step_row(step)
        self._update_range(program)
        self._loading = False

    def _append_step_row(self, step: ProgramStep) -> None:
        row = self.steps_table.rowCount()
        self.steps_table.insertRow(row)
        for column, key in enumerate(link.STEP_FIELDS):
            self.steps_table.setItem(row, column, QTableWidgetItem(str(getattr(step, key))))

    def _update_range(self, program: Program) -> None:
        low, high = self.config.model_range(program.channel)
        outside = [step.target_c for step in program.steps if not low <= step.target_c <= high]
        text = f"Модель H{program.channel}: допустимо {low}–{high} °C."
        if outside:
            text += " Вне диапазона: " + ", ".join(f"{value} °C" for value in outside)
        self.range_label.setText(text)
        thresholds = [f"{i}: {step.target_c-step.ramp_cutoff_delta_c} °C" if step.ramp_cutoff_delta_c
                      else f"{i}: без отдельного порога" for i, step in enumerate(program.steps, 1)]
        suffix = f"; ещё {len(thresholds)-4} ступеней" if len(thresholds)>4 else ""
        self.cutoff_label.setText("Переход к подходу: " + "; ".join(thresholds[:4]) + suffix)
        self.cutoff_label.setToolTip("; ".join(thresholds))
        self.range_label.setStyleSheet("color: #b03a2e;" if outside else "color: #555;")

    # ------------------------------------------------------------ editing

    def _changed(self) -> None:
        if self._loading:
            return
        row = self.steps_table.currentRow()
        self.refresh()
        if row >= 0:
            self.steps_table.selectRow(row)
        self.changed.emit()

    def _name_changed(self) -> None:
        if self._loading or self._current is None:
            return
        name = self.name_edit.text().strip()
        if name == self._current.name:
            return
        candidate = {**self._current.to_dict(), "name": name}
        try:
            link.normalize_programs([candidate])
        except ValueError as error:
            QMessageBox.warning(self, "Имя программы", str(error))
            self._loading = True
            self.name_edit.setText(self._current.name)
            self._loading = False
            return
        self._current.name = name
        self._changed()

    def _channel_changed(self) -> None:
        if self._loading or self._current is None:
            return
        self._current.channel = int(self.channel_combo.currentData())
        self._update_range(self._current)
        self._changed()

    def _control_changed(self, key, value):
        if self._loading or self._current is None:
            return
        self._loading = True
        if key == "coast_allowance_c":
            self.control_spins[key].setValue(round(value * 4) / 4)
        self._current.control = link.normalize_control({
            field: spin.value() for field, spin in self.control_spins.items()})
        self._loading = False
        self._changed()

    def edit_model(self):
        if self._current is None:
            return
        from .model_editor import ModelEditor
        dialog = ModelEditor(self.config, self._current.channel, self)
        if dialog.exec():
            self._changed()

    def reset_control(self):
        if self._current is None:
            return
        self._current.control = {}
        self._changed()

    def _pwm_changed(self, value: int) -> None:
        if self._loading or self._current is None:
            return
        self._current.pwm_period_s = int(value)
        self._changed()

    def _step_changed(self, row, column):
        if self._loading or self._current is None or row >= len(self._current.steps):
            return
        step = self._current.steps[row]
        key = link.STEP_FIELDS[column]
        previous = step.to_dict()
        item = self.steps_table.item(row, column)
        try:
            candidate = dict(previous)
            candidate[key] = int(item.text().strip())
            clean = link.normalize_step(candidate)
            setattr(step, key, clean[key])
            link.normalize_programs([self._current.to_dict()])
        except (ValueError, AttributeError) as error:
            for field, value in previous.items():
                setattr(step, field, value)
            QMessageBox.warning(self, "Ступень", str(error))
            self._loading = True
            self._append_reset(row, step)
            self._loading = False
            return
        self._changed()

    def _append_reset(self, row, step):
        for column, key in enumerate(link.STEP_FIELDS):
            self.steps_table.item(row, column).setText(str(getattr(step, key)))

    def set_capacity(self, caps):
        self.capacity_from_device = caps.get("protocol") == link.CONTROL_PROTOCOL and "config_capacity" in caps
        self.capacity = int(caps["config_capacity"]) if self.capacity_from_device else link.CONFIG_CAPACITY
        self._update_memory()

    def _used_bytes(self):
        return link.program_memory([p.to_dict() for p in self.config.programs])

    def _update_memory(self):
        used = self._used_bytes()
        source = "контроллер" if self.capacity_from_device else "схема файла; без подключения"
        self.memory_label.setText(f"Набор: {used} / {self.capacity} байт; свободно {self.capacity-used}. ({source})")
        self.memory_label.setStyleSheet("color: #b03a2e" if used > self.capacity else "")

    def _room_for(self, extra):
        if self._used_bytes() + extra <= self.capacity:
            return True
        QMessageBox.warning(self, "Память контроллера", "Не хватает места для этой операции. Удали лишнюю программу или ступень.")
        return False

    # ------------------------------------------------------------- actions

    def add_step(self) -> None:
        if self._current is None:
            return
        if not self._room_for(link.STEP_BYTES):
            return
        last = self._current.steps[-1]
        if last.hold_min == 0:
            QMessageBox.warning(self, "Ступени", "Бесконечная выдержка должна оставаться последней")
            return
        target = min(last.target_c + 20, link.LIMITS["target_c"][1])
        self._current.steps.append(ProgramStep(target, 10))
        self._show_program(self._current)
        self._changed()

    def remove_step(self) -> None:
        if self._current is None or len(self._current.steps) <= 1:
            return
        row = self.steps_table.currentRow()
        if row < 0:
            row = len(self._current.steps) - 1
        del self._current.steps[row]
        self._show_program(self._current)
        self._changed()

    def move_step(self, delta: int) -> None:
        if self._current is None:
            return
        row = self.steps_table.currentRow()
        target = row + delta
        if row < 0 or not 0 <= target < len(self._current.steps):
            return
        steps = self._current.steps
        steps[row], steps[target] = steps[target], steps[row]
        self._show_program(self._current)
        self.steps_table.selectRow(target)
        self._changed()

    def add_program(self) -> None:
        if not self._room_for(link.PROGRAM_BYTES + link.STEP_BYTES):
            return
        name = _unique_name(self.config, "Prog")
        program = Program(name=name, channel=1, pwm_period_s=2,
                          steps=[ProgramStep()], id=str(uuid.uuid4()))
        self.config.programs.append(program)
        self.config._programs_present = True
        self.refresh()
        self.select_program(program)
        self.changed.emit()

    def copy_program(self) -> None:
        if self._current is None:
            return
        if not self._room_for(link.PROGRAM_BYTES + link.STEP_BYTES*len(self._current.steps)):
            return
        name = _unique_name(self.config, self._current.name)
        program = self._current.copy(name)
        self.config.programs.append(program)
        self.refresh()
        self.select_program(program)
        self.changed.emit()

    def delete_program(self) -> None:
        if self._current is None:
            return
        answer = QMessageBox.question(self, "Удалить программу",
                                      f"Удалить «{self._current.name}»?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.config.programs = [program for program in self.config.programs
                                if program.id != self._current.id]
        self._current = None
        self.refresh()
        if self.config.programs:
            self.select_program(self.config.programs[0])
        else:
            self._show_program(None)
        self.changed.emit()
