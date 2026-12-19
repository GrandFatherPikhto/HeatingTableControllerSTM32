"""Session settings dialog: port, oven passport, channel limits and plan points."""

import copy

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

try:
    from .config import HeatingPoint, OvenConfig, SENSOR_MAX_C
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    from gui.config import HeatingPoint, OvenConfig, SENSOR_MAX_C


AUTO_PORT = "Автоопределение"
POINT_COLUMNS = ("Температура, °C", "Выдержка, мин", "Подпись")


class ChannelEditor(QGroupBox):
    """One heater: enable flag plus the four settings the firmware accepts."""

    def __init__(self, channel: int, parent=None):
        super().__init__(f"Нагреватель H{channel}", parent)
        self.channel = channel
        self.enabled = QCheckBox("Разрешён в профиле")
        self.target = QSpinBox()
        self.target.setRange(50, 250)
        self.target.setSuffix(" °C")
        self.minutes = QSpinBox()
        self.minutes.setRange(0, 999)
        self.minutes.setSpecialValueText("∞ без таймера")
        self.minutes.setSuffix(" мин")
        self.lead = QSpinBox()
        self.lead.setRange(0, 120)
        self.lead.setSuffix(" с")
        self.pwm_period = QSpinBox()
        self.pwm_period.setRange(1, 10)
        self.pwm_period.setSuffix(" с")
        self.pwm_period.setToolTip("Период окна мощности при Profile On. По умолчанию 2 с.")
        layout = QFormLayout(self)
        layout.addRow(self.enabled)
        layout.addRow("Цель калибровки (target_c)", self.target)
        layout.addRow("Время", self.minutes)
        layout.addRow("Упреждение Lead", self.lead)
        layout.addRow("Период ШИМ", self.pwm_period)

    def load(self, config) -> None:
        self.enabled.setChecked(bool(config.enabled))
        self.target.setValue(int(config.target_c))
        self.minutes.setValue(int(config.minutes))
        self.lead.setValue(int(config.lead_s))
        self.pwm_period.setValue(int(config.pwm_period_s))

    def store(self, config) -> None:
        config.enabled = self.enabled.isChecked()
        config.target_c = int(self.target.value())
        config.minutes = int(self.minutes.value())
        config.lead_s = int(self.lead.value())
        config.pwm_period_s = int(self.pwm_period.value())


class SettingsDialog(QDialog):
    """Edits a copy: pressing Cancel never touches the running configuration."""

    def __init__(self, config: OvenConfig, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройки печи")
        self.setMinimumWidth(620)
        self._config = copy.deepcopy(config)
        self.channel_editors: dict[int, ChannelEditor] = {}

        self.name_edit = QLineEdit()
        self.id_edit = QLineEdit()
        self.port_combo = QComboBox()
        self.port_combo.setEditable(True)
        self.port_combo.setMinimumWidth(280)
        self.refresh_button = QToolButton()
        self.refresh_button.setText("Обновить")
        self.refresh_button.setToolTip("Перечитать список последовательных портов")
        self.baud_spin = QSpinBox()
        self.baud_spin.setRange(1200, 4_000_000)
        self.baud_spin.setSingleStep(100)
        self.baud_spin.setSuffix(" бод")
        self.csv_edit = QLineEdit()
        self.csv_edit.setToolTip(
            "Шаблон имени CSV: {oven}, {id}, {target_c}, {timestamp}. "
            "Относительный путь считается от каталога запуска.")
        self.ceiling_spin = QDoubleSpinBox()
        self.ceiling_spin.setRange(1.0, SENSOR_MAX_C)
        self.ceiling_spin.setDecimals(1)
        self.ceiling_spin.setSuffix(" °C")

        self.points_table = QTableWidget(0, len(POINT_COLUMNS))
        self.points_table.setHorizontalHeaderLabels(POINT_COLUMNS)
        self.points_table.horizontalHeader().setStretchLastSection(True)
        self.points_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.points_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.points_table.verticalHeader().setVisible(False)
        self.points_table.setMinimumHeight(160)

        add_button = QPushButton("Добавить")
        remove_button = QPushButton("Удалить")
        up_button = QPushButton("Вверх")
        down_button = QPushButton("Вниз")
        add_button.clicked.connect(self.add_point)
        remove_button.clicked.connect(self.remove_point)
        up_button.clicked.connect(lambda: self.move_point(-1))
        down_button.clicked.connect(lambda: self.move_point(1))

        points_buttons = QHBoxLayout()
        points_buttons.addWidget(add_button)
        points_buttons.addWidget(remove_button)
        points_buttons.addWidget(up_button)
        points_buttons.addWidget(down_button)
        points_buttons.addStretch(1)

        connection = QGroupBox("Соединение")
        connection_layout = QGridLayout(connection)
        port_row = QHBoxLayout()
        port_row.addWidget(self.port_combo, 1)
        port_row.addWidget(self.refresh_button)
        connection_layout.addWidget(QLabel("Порт"), 0, 0)
        connection_layout.addLayout(port_row, 0, 1)
        connection_layout.addWidget(QLabel("Скорость"), 1, 0)
        connection_layout.addWidget(self.baud_spin, 1, 1)
        connection_layout.addWidget(QLabel("Файл CSV"), 2, 0)
        connection_layout.addWidget(self.csv_edit, 2, 1)
        csv_note = QLabel("Подстановки: {oven}, {id}, {target_c}, {timestamp}; "
                          "путь от каталога запуска.")
        csv_note.setStyleSheet("color: #555;")
        connection_layout.addWidget(csv_note, 3, 1)

        oven_group = QGroupBox("Печь")
        oven_layout = QFormLayout(oven_group)
        oven_layout.addRow("Название", self.name_edit)
        oven_layout.addRow("ID файла", self.id_edit)
        oven_layout.addRow("Потолочная температура", self.ceiling_spin)

        ceiling_note = QLabel(
            "Потолочная температура только ограничивает шкалу графика. "
            "За аварийное отключение отвечает прошивка: TRIP_C = 300 °C, "
            "плюс контроль датчика и таймаута."
        )
        ceiling_note.setWordWrap(True)
        ceiling_note.setStyleSheet("color: #555;")

        channels = QHBoxLayout()
        for number in (1, 2):
            editor = ChannelEditor(number)
            self.channel_editors[number] = editor
            channels.addWidget(editor)

        points_group = QGroupBox("Точки прогрева (план на ПК, прошивка их не исполняет)")
        points_layout = QVBoxLayout(points_group)
        points_layout.addWidget(self.points_table)
        points_layout.addLayout(points_buttons)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(connection)
        layout.addWidget(oven_group)
        layout.addWidget(ceiling_note)
        layout.addLayout(channels)
        layout.addWidget(points_group, 1)
        layout.addWidget(buttons)

        self.refresh_button.clicked.connect(self.reload_ports)
        self.load(self._config)

    def reload_ports(self) -> None:
        current = self.current_port_text()
        self.port_combo.clear()
        self.port_combo.addItem(AUTO_PORT)
        try:
            from serial.tools import list_ports
            ports = sorted(list_ports.comports(), key=lambda port: port.device)
        except ImportError:
            ports = []
        for port in ports:
            self.port_combo.addItem(port.device)
            index = self.port_combo.count() - 1
            self.port_combo.setItemData(index, port.description, Qt.ItemDataRole.ToolTipRole)
        if current and self.port_combo.findText(current) < 0:
            self.port_combo.addItem(current)
        if current:
            self.port_combo.setCurrentText(current)

    def current_port_text(self) -> str:
        text = self.port_combo.currentText().strip()
        return "" if text == AUTO_PORT else text

    def load(self, config: OvenConfig) -> None:
        self._config = copy.deepcopy(config)
        self.name_edit.setText(config.name)
        self.id_edit.setText(config.oven_id)
        self.baud_spin.setValue(int(config.baud))
        self.csv_edit.setText(config.csv_output)
        self.ceiling_spin.setValue(float(config.max_temp_c))
        self.reload_ports()
        if config.port:
            if self.port_combo.findText(config.port) < 0:
                self.port_combo.addItem(config.port)
            self.port_combo.setCurrentText(config.port)
        else:
            self.port_combo.setCurrentIndex(0)
        for number, editor in self.channel_editors.items():
            editor.load(config.channel(number))
        self.points_table.setRowCount(0)
        for point in config.points:
            self._append_point_row(point)

    def _append_point_row(self, point: HeatingPoint) -> None:
        row = self.points_table.rowCount()
        self.points_table.insertRow(row)
        self.points_table.setItem(row, 0, QTableWidgetItem(f"{point.temperature_c:g}"))
        self.points_table.setItem(row, 1, QTableWidgetItem(str(int(point.minutes))))
        label = QTableWidgetItem(point.label)
        self.points_table.setItem(row, 2, label)

    def add_point(self) -> None:
        previous = 20.0
        if self.points_table.rowCount():
            try:
                previous = float(self._cell(self.points_table.rowCount() - 1, 0) or 20)
            except ValueError:
                previous = 20.0
        temperature = min(max(previous + 20.0, 30.0), float(self.ceiling_spin.value()))
        self._append_point_row(HeatingPoint(temperature, 10))
        self.points_table.selectRow(self.points_table.rowCount() - 1)

    def remove_point(self) -> None:
        row = self.points_table.currentRow()
        if row >= 0:
            self.points_table.removeRow(row)

    def move_point(self, delta: int) -> None:
        row = self.points_table.currentRow()
        target = row + delta
        if row < 0 or not 0 <= target < self.points_table.rowCount():
            return
        values = [self._cell(row, column) for column in range(self.points_table.columnCount())]
        other = [self._cell(target, column) for column in range(self.points_table.columnCount())]
        for column, value in enumerate(other):
            self.points_table.setItem(row, column, QTableWidgetItem(value))
        for column, value in enumerate(values):
            self.points_table.setItem(target, column, QTableWidgetItem(value))
        self.points_table.selectRow(target)

    def _cell(self, row: int, column: int) -> str:
        item = self.points_table.item(row, column)
        return item.text().strip() if item is not None else ""

    def _collect_points(self) -> list[HeatingPoint]:
        points = []
        for row in range(self.points_table.rowCount()):
            temperature_text = self._cell(row, 0).replace(",", ".")
            minutes_text = self._cell(row, 1)
            label = self._cell(row, 2)
            if not temperature_text and not minutes_text and not label:
                continue
            try:
                temperature = float(temperature_text)
            except ValueError:
                raise ValueError(f"строка {row + 1}: температура должна быть числом") from None
            if not 0 < temperature <= SENSOR_MAX_C:
                raise ValueError(f"строка {row + 1}: температура вне диапазона 0–{SENSOR_MAX_C:g} °C")
            try:
                minutes = int(minutes_text or "0")
            except ValueError:
                raise ValueError(f"строка {row + 1}: выдержка должна быть целым числом минут") from None
            points.append(HeatingPoint(temperature, minutes, label))
        return points

    def collect(self) -> OvenConfig:
        """Build and validate a configuration from the widgets."""
        config = copy.deepcopy(self._config)
        config.name = self.name_edit.text().strip()
        config.oven_id = self.id_edit.text().strip()
        config.baud = int(self.baud_spin.value())
        config.csv_output = self.csv_edit.text().strip()
        config.max_temp_c = float(self.ceiling_spin.value())
        config.port = self.current_port_text() or None
        for number, editor in self.channel_editors.items():
            editor.store(config.channel(number))
        config.points = self._collect_points()
        config.validate()
        return config

    def accept(self) -> None:
        try:
            self._config = self.collect()
        except ValueError as error:
            QMessageBox.warning(self, "Проверь настройки", str(error))
            return
        super().accept()

    def result_config(self) -> OvenConfig:
        return copy.deepcopy(self._config)
