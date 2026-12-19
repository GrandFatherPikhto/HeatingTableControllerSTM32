"""Explicit edits of a channel's physical model, kept in the PC draft."""
import copy

from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
    QMessageBox, QVBoxLayout,
)

import controller_link as link


LABELS = (
    "Теплоёмкость диска, Дж/К", "Теплоёмкость нагревателя, Дж/К",
    "Теплопередача нагреватель → диск, Вт/К", "Потери нагревателя, Вт/К",
    "Конвекция диска, Вт/К", "Излучение диска, Вт/К⁴",
    "Полная мощность нагревателя, Вт", "Температура воздуха, °C",
    "Нижняя уставка модели, °C", "Верхняя уставка модели, °C",
)


class ModelEditor(QDialog):
    def __init__(self, config, channel, parent=None):
        super().__init__(parent)
        self.config, self.channel = config, channel
        self.setWindowTitle(f"Тепловая модель H{channel}")
        self.setMinimumWidth(570)
        models = config.extra.get("models", {})
        self.model = models.get(str(channel), models.get(channel))
        if self.model is None:
            fallback = config.extra.get("thermal_model", {})
            self.model = fallback if fallback.get("channel") == channel else None
        self.model = copy.deepcopy(self.model)
        layout = QVBoxLayout(self)
        note = QLabel("Физические коэффициенты общие для всех программ этого канала. "
                      "Поля меняют черновик; передача в контроллер — через Apply RAM. "
                      "Полная мощность — мощность при непрерывном включении, а не предел ШИМ.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.enabled = QCheckBox("Использовать тепловую модель")
        layout.addWidget(self.enabled)
        form = QFormLayout()
        self.fields = {}
        self.initial_text = {}
        for label, (key, scale, low, high) in zip(LABELS, link.MODEL_FIELDS):
            value = (self.model or {}).get(key, (self.model or {}).get("parameters", {}).get(key))
            edit = QLineEdit("" if value is None else f"{value:.12g}")
            edit.setToolTip(key)
            self.fields[key] = edit
            self.initial_text[key] = edit.text()
            form.addRow(label, edit)
        layout.addLayout(form)
        self.enabled.setChecked(bool((self.model or {}).get("control_enabled", True)))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def collect_model(self):
        model = copy.deepcopy(self.model) if self.model else {
            "kind": "heater_disk_convection_radiation_v1", "channel": self.channel,
            "parameters": {},
        }
        for key, edit in self.fields.items():
            if self.model and edit.text() == self.initial_text[key]:
                continue
            try:
                value = float(edit.text().strip().replace(",", "."))
            except ValueError:
                raise ValueError(f"{key}: введи число") from None
            destination = model["parameters"] if key in (
                "heater_capacity_j_k", "contact_w_k", "heater_loss_w_k",
                "disk_convection_w_k", "disk_radiation_w_k4") else model
            if destination is not model:
                model.pop(key, None)
            destination[key] = value
        model["control_enabled"] = self.enabled.isChecked()
        link.encode_model({"thermal_model": model})
        if self.model != model:
            model.pop("controller_tag", None)
            model["independent_validation_passed"] = False
            model["manually_adjusted"] = True
        return model

    def accept(self):
        try:
            model = self.collect_model()
        except ValueError as error:
            QMessageBox.warning(self, "Тепловая модель", str(error))
            return
        models = self.config.extra.setdefault("models", {})
        models.pop(self.channel, None)
        models[str(self.channel)] = model
        previous = self.config.extra.get("thermal_model", {})
        if not previous or previous.get("channel") == self.channel:
            self.config.extra["thermal_model"] = copy.deepcopy(model)
        super().accept()
