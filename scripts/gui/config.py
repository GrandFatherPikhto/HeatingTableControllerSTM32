"""One TOML file per oven: passport, channel settings, PC-side heating plan.

The file is a normal profile understood by ``controller_link.validate_profile``,
so ``--read-profile``/``--upload-profile`` keep working. Sections the GUI does
not edit (``calibration``, ``channels.hardware``, ``analysis``, ``thermal_model``,
``sound``, ``data_output``) are carried through unchanged.
"""

from dataclasses import dataclass, field
from datetime import datetime
import math
from pathlib import Path
import re
import uuid

try:
    from .. import controller_link as link
    from ..profile_io import load_profile, save_profile
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from profile_io import load_profile, save_profile


DEFAULT_BAUD = 115200
DEFAULT_MAX_TEMP_C = 250.0
DEFAULT_CSV_TEMPLATE = "logs/{oven}_{target_c}-{timestamp}.csv"
CSV_PLACEHOLDERS = ("oven", "id", "target_c", "timestamp")
SENSOR_MAX_C = 1023.75
DEFAULT_NAME = "Новая печь"
DEFAULT_ID = "oven-01"

MANAGED_KEYS = {"version", "oven", "channels", "heating_points", "gui", "programs"}
CHANNEL_FIELDS = link.POWER_FIELDS


def _slug(text: str) -> str:
    value = re.sub(r"[^\w.-]+", "-", text.strip(), flags=re.UNICODE).strip("-")
    return value or DEFAULT_ID


def _unique_path(path: Path) -> Path:
    """Never overwrite an existing recording; append -2, -3, ... instead."""
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"нет свободного имени рядом с {path}")


def _number(value, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} должен быть конечным числом")
    return float(value)


@dataclass
class HeatingPoint:
    """A plan step; firmware has no multi-stage program, this is drawn only."""

    temperature_c: float = 60.0
    minutes: int = 10
    label: str = ""

    def to_dict(self) -> dict:
        point = {"temperature_c": round(float(self.temperature_c), 2), "minutes": int(self.minutes)}
        if self.label.strip():
            point["label"] = self.label.strip()
        return point

    @classmethod
    def from_dict(cls, table: dict) -> "HeatingPoint":
        if not isinstance(table, dict):
            raise ValueError("точка прогрева должна быть таблицей")
        temperature = _number(table.get("temperature_c"), "температура точки прогрева")
        if not 0 < temperature <= SENSOR_MAX_C:
            raise ValueError(f"температура точки прогрева должна быть 0–{SENSOR_MAX_C:g} °C")
        minutes = table.get("minutes", 0)
        if type(minutes) is not int or not 0 <= minutes <= link.LIMITS["minutes"][1]:
            raise ValueError(f"выдержка точки должна быть целым числом 0–{link.LIMITS['minutes'][1]} мин")
        label = table.get("label", "")
        if not isinstance(label, str):
            raise ValueError("подпись точки должна быть строкой")
        return cls(temperature, minutes, label)


@dataclass
class ProgramStep:
    """One explicit step of a named program; no subroutines or inheritance."""

    target_c: int = 80
    hold_min: int = 0
    max_power_pct: int = 100
    ramp_cutoff_delta_c: int = 0
    approach_power_pct: int = 20
    trip_c: int = link.TRIP_C

    def to_dict(self) -> dict:
        return {key: getattr(self, key) for key in link.STEP_FIELDS}

    @classmethod
    def from_dict(cls, table) -> "ProgramStep":
        if not isinstance(table, dict):
            raise ValueError("ступень программы должна быть таблицей")
        return cls(**link.normalize_step(table))


@dataclass
class Program:
    """Named program; id is PC-only and never reaches STM32 or its CRC32."""

    name: str = "Program"
    channel: int = 1
    pwm_period_s: int = 2
    steps: list[ProgramStep] = field(default_factory=lambda: [ProgramStep()])
    id: str | None = None
    control: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        table = {"name": self.name, "channel": int(self.channel),
                 "pwm_period_s": int(self.pwm_period_s),
                 "steps": [step.to_dict() for step in self.steps]}
        control = link.normalize_control(self.control)
        if control != link.TUNING_DEFAULTS:
            table["control"] = control
        if self.id:
            table = {"id": self.id, **table}
        return table

    @classmethod
    def from_dict(cls, table) -> "Program":
        if not isinstance(table, dict):
            raise ValueError("программа должна быть таблицей")
        normalized = link.normalize_programs([table])[0]
        return cls(
            name=normalized["name"],
            channel=normalized["channel"],
            pwm_period_s=normalized["pwm_period_s"],
            steps=[ProgramStep.from_dict(step) for step in normalized["steps"]],
            id=normalized.get("id") or str(uuid.uuid4()),
            control=dict(normalized.get("control", {})),
        )

    def copy(self, name: str) -> "Program":
        return Program(name=name, channel=self.channel, pwm_period_s=self.pwm_period_s,
                       steps=[ProgramStep.from_dict(step.to_dict()) for step in self.steps],
                       id=str(uuid.uuid4()), control=dict(self.control))


@dataclass
class ChannelConfig:
    channel: int
    enabled: bool = False
    target_c: int = 100
    minutes: int = 0
    lead_s: int = 0
    pwm_period_s: int = 2
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        values = {"channel": self.channel, **{key: getattr(self, key) for key in CHANNEL_FIELDS}}
        values.update(self.extra)
        return values

    def to_settings(self) -> dict:
        """Only the fields the firmware accepts; hardware notes stay on the PC."""
        return {"channel": self.channel, **{key: getattr(self, key) for key in CHANNEL_FIELDS}}

    def validate(self) -> None:
        if self.channel not in (1, 2) or type(self.channel) is not int:
            raise ValueError("канал должен быть 1 или 2")
        for key in CHANNEL_FIELDS:
            link.validate_value(key, getattr(self, key))


@dataclass
class OvenConfig:
    name: str = DEFAULT_NAME
    oven_id: str = DEFAULT_ID
    max_temp_c: float = DEFAULT_MAX_TEMP_C
    notes: str = ""
    channels: list[ChannelConfig] = field(
        default_factory=lambda: [ChannelConfig(1), ChannelConfig(2)])
    points: list[HeatingPoint] = field(default_factory=list)
    programs: list[Program] = field(default_factory=list)
    _programs_present: bool = False
    port: str | None = None
    baud: int = DEFAULT_BAUD
    csv_output: str = DEFAULT_CSV_TEMPLATE
    path: Path | None = None
    extra: dict = field(default_factory=dict)

    @classmethod
    def default(cls) -> "OvenConfig":
        return cls()

    def channel(self, number: int) -> ChannelConfig:
        for item in self.channels:
            if item.channel == number:
                return item
        raise ValueError(f"нет настроек канала H{number}")

    def profile(self) -> dict:
        """Full file contents, including sections the GUI only passes through."""
        oven = {
            "id": self.oven_id.strip() or DEFAULT_ID,
            "name": self.name.strip() or DEFAULT_NAME,
            "max_temp_c": round(float(self.max_temp_c), 2),
        }
        if self.notes.strip():
            oven["notes"] = self.notes.strip()
        profile = dict(self.extra)
        profile.update({
            "version": 1,
            "oven": oven,
            "channels": [item.to_dict() for item in self.channels],
            "heating_points": [point.to_dict() for point in self.points],
            "programs": [program.to_dict() for program in self.programs],
            "gui": {
                "baud": int(self.baud),
                "csv": self.csv_output,
                **({"port": self.port} if self.port else {}),
            },
        })
        if not self.programs and not self._programs_present:
            profile.pop("programs")
        return profile

    def calibration_target_c(self) -> int:
        """Calibration aim: the highest target_c among the channels.

        Enabled flags only decide what ``HT1 SET`` writes; the aim names the
        recording even when the channel is not enabled yet.
        """
        return int(max(item.target_c for item in self.channels))

    def csv_values(self, moment: datetime | None = None,
                   target_c: int | None = None) -> dict:
        stamp = (moment or datetime.now()).strftime("%Y%m%d-%H%M%S")
        return {"oven": _slug(self.name), "id": _slug(self.oven_id),
                "target_c": str(target_c if target_c is not None
                                else self.calibration_target_c()),
                "timestamp": stamp}

    def resolve_csv_path(self, *, unique: bool = False,
                         moment: datetime | None = None,
                         target_c: int | None = None) -> Path:
        """Expand {oven}, {id}, {timestamp}; relative paths start at the launch directory."""
        try:
            text = self.csv_output.format(**self.csv_values(moment, target_c))
        except (KeyError, IndexError, ValueError) as error:
            raise ValueError(f"gui.csv: недопустимый шаблон ({error})") from error
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        return _unique_path(path) if unique else path

    def export_copy_path(self, moment: datetime | None = None) -> Path:
        base = self.resolve_csv_path(moment=moment)
        return base.with_name(f"{base.stem}-export{base.suffix}")

    def upload_profile(self) -> dict:
        """Send settings and, when present, the complete thermal model atomically."""
        profile = {"version": 1, "channels": [item.to_settings() for item in self.channels]}
        for key in ("sound", "data_output"):
            if key in self.extra:
                profile[key] = self.extra[key]
        if self.programs or self._programs_present:
            profile["programs"] = link.wire_programs(
                [program.to_dict() for program in self.programs])
        if "thermal_model" in self.extra:
            profile["thermal_model"] = self.extra["thermal_model"]
            if "calibration" in self.extra:
                profile["calibration"] = self.extra["calibration"]
        if "models" in self.extra:
            profile["models"] = self.extra["models"]
        return profile

    def validate(self) -> None:
        if not self.name.strip():
            raise ValueError("название печи не может быть пустым")
        if not self.oven_id.strip():
            raise ValueError("ID печи не может быть пустым")
        ceiling = _number(self.max_temp_c, "потолочная температура")
        if not 0 < ceiling <= SENSOR_MAX_C:
            raise ValueError(f"потолочная температура должна быть 0–{SENSOR_MAX_C:g} °C")
        if type(self.baud) is not int or not 0 < self.baud <= 10_000_000:
            raise ValueError("скорость порта должна быть положительным целым числом")
        if self.port is not None and (not isinstance(self.port, str) or not self.port.strip()):
            raise ValueError("порт должен быть непустой строкой или пустым для автоопределения")
        if not isinstance(self.csv_output, str) or not self.csv_output.strip():
            raise ValueError("имя CSV не может быть пустым")
        if not self.csv_output.lower().endswith(".csv"):
            raise ValueError("имя CSV должно оканчиваться на .csv")
        self.resolve_csv_path()  # Rejects unknown placeholders early.
        seen = set()
        for item in self.channels:
            item.validate()
            if item.channel in seen:
                raise ValueError(f"канал H{item.channel} описан дважды")
            seen.add(item.channel)
        if seen != {1, 2}:
            raise ValueError("нужны настройки обоих каналов: H1 и H2")
        for point in self.points:
            HeatingPoint.from_dict(point.to_dict())
        link.normalize_programs([program.to_dict() for program in self.programs])
        # The same rules guard an eventual upload through the CLI.
        link.validate_profile(self.profile(), allow_incomplete=True)

    def set_points(self, points) -> None:
        self.points = [HeatingPoint.from_dict(point.to_dict()) if isinstance(point, HeatingPoint)
                       else HeatingPoint.from_dict(point) for point in points]

    def model_range(self, channel: int) -> tuple[int, int]:
        models = self.extra.get("models")
        model = None
        if isinstance(models, dict):
            model = models.get(channel, models.get(str(channel)))
        if not isinstance(model, dict):
            model = self.extra.get("thermal_model")
        if isinstance(model, dict) and model.get("channel") == channel:
            low = model.get("control_min_c", link.LIMITS["target_c"][0])
            high = model.get("control_max_c", link.LIMITS["target_c"][1])
            return int(low), int(high)
        return link.LIMITS["target_c"]

    def apply_device_bundle(self, bundle: dict) -> None:
        """Merge a device snapshot: names identify programs, ids and comments stay."""
        for item in bundle.get("channels", []):
            channel = self.channel(item["channel"])
            for key in CHANNEL_FIELDS:
                if key in item:
                    setattr(channel, key, item[key])
        for key in ("sound", "data_output", "selected_program"):
            if key in bundle:
                self.extra[key] = bundle[key]
        existing = {program.name: program for program in self.programs}
        programs = []
        for wire in bundle.get("programs", []):
            source = existing.get(wire["name"])
            table = dict(wire)
            table["id"] = source.id if source is not None else str(uuid.uuid4())
            programs.append(Program.from_dict(table))
        self.programs = programs
        self._programs_present = True
        models = bundle.get("models") or {}
        if models:
            self.extra["models"] = {
                str(channel): dict(model) for channel, model in models.items()
                if isinstance(model, dict)}
        for channel in (1, 2):
            if models.get(channel):
                self.extra["thermal_model"] = models[channel]
                break

    def save(self, path: Path | None = None, *, overwrite: bool = True) -> Path:
        target = Path(path) if path is not None else self.path
        if target is None:
            raise ValueError("не указан файл настроек печи")
        if target.suffix.lower() != ".toml":
            raise ValueError("настройки печи сохраняются только в TOML")
        self.validate()
        save_profile(target, self.profile(), overwrite=overwrite)
        self.path = target
        return target

    @classmethod
    def load(cls, path: Path) -> "OvenConfig":
        path = Path(path)
        profile = load_profile(path)
        if not isinstance(profile, dict):
            raise ValueError("корень файла печи должен быть таблицей")
        oven = profile.get("oven", {})
        if oven is None:
            oven = {}
        if not isinstance(oven, dict):
            raise ValueError("[oven] должен быть таблицей")
        raw_channels = profile.get("channels", [])
        if not isinstance(raw_channels, list):
            raise ValueError("channels должен быть списком таблиц")
        channels = []
        for entry in raw_channels:
            if not isinstance(entry, dict) or entry.get("channel") not in (1, 2):
                raise ValueError("каждая таблица channel должна содержать channel = 1 или 2")
            defaults = ChannelConfig(entry["channel"])
            values = {"channel": entry["channel"]}
            for key in CHANNEL_FIELDS:
                values[key] = entry.get(key, getattr(defaults, key))
            extra = {key: value for key, value in entry.items()
                     if key not in ("channel", *CHANNEL_FIELDS)}
            channels.append(ChannelConfig(**values, extra=extra))
        numbers = {item.channel for item in channels}
        for number in (1, 2):
            if number not in numbers:
                channels.append(ChannelConfig(number))
        channels.sort(key=lambda item: item.channel)
        points = [HeatingPoint.from_dict(item) for item in profile.get("heating_points", [])]
        raw_programs = profile.get("programs", [])
        if not isinstance(raw_programs, list):
            raise ValueError("programs должен быть списком таблиц")
        programs = [Program.from_dict(item)
                    for item in link.normalize_programs(raw_programs)]
        gui = profile.get("gui", {})
        if gui is None:
            gui = {}
        if not isinstance(gui, dict):
            raise ValueError("[gui] должен быть таблицей")
        extra = {key: value for key, value in profile.items() if key not in MANAGED_KEYS}
        config = cls(
            name=str(oven.get("name", DEFAULT_NAME)),
            oven_id=str(oven.get("id", path.stem or DEFAULT_ID)),
            max_temp_c=float(oven.get("max_temp_c", DEFAULT_MAX_TEMP_C)),
            notes=str(oven.get("notes", "")),
            channels=channels,
            points=points,
            programs=programs,
            _programs_present="programs" in profile,
            port=gui.get("port"),
            baud=int(gui.get("baud", DEFAULT_BAUD)),
            csv_output=str(gui.get("csv", DEFAULT_CSV_TEMPLATE)),
            path=path,
            extra=extra,
        )
        config.validate()
        return config
