"""Live sample buffer, chart decimation and CLI-compatible CSV export.

Kept free of Qt and numpy imports so the logic is testable in the plain reader
environment. Time on the X axis is wall-clock time from the first sample: the
controller restarts ``uptime_ms`` from zero, which is recorded as a marker.
"""

from dataclasses import dataclass
from datetime import datetime
import csv
import json
import math
from pathlib import Path

try:
    from ..read_telemetry import COLUMNS
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    from read_telemetry import COLUMNS


DEFAULT_MAX_POINTS = 4000


@dataclass(frozen=True)
class SampleEvent:
    """One accepted telemetry row exactly as it is written to CSV."""

    received_at: str
    values: tuple[str, ...]


def _temperature(value: str) -> float:
    return float(value) if value else math.nan


class SessionBuffer:
    """Samples of one recording session; the plot and the CSV both read it."""

    def __init__(self, max_points: int = DEFAULT_MAX_POINTS):
        self.max_points = max_points
        self.rows: list[tuple[str, tuple[str, ...]]] = []
        self.time: list[float] = []
        self.temperatures = {1: [], 2: []}
        self.targets = {1: [], 2: []}
        self.outputs = {1: [], 2: []}
        self.enabled = {1: [], 2: []}
        self.restarts: list[float] = []
        self.skipped = 0
        self.revision = 0
        self._start: datetime | None = None
        self._last_uptime: int | None = None

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def duration(self) -> float:
        return self.time[-1] if self.time else 0.0

    def add(self, event: SampleEvent, *, wall_clock: datetime | None = None) -> float:
        values = tuple(event.values)
        if len(values) != len(COLUMNS):
            raise ValueError("неверное число столбцов телеметрии")
        moment = wall_clock if wall_clock is not None else datetime.fromisoformat(event.received_at)
        if self._start is None:
            self._start = moment
        elapsed = (moment - self._start).total_seconds()
        elapsed = max(elapsed, self.time[-1] if self.time else 0.0)
        uptime = int(values[0])
        if self._last_uptime is not None and uptime < self._last_uptime:
            self.restarts.append(elapsed)
        self._last_uptime = uptime
        row = dict(zip(COLUMNS, values))
        self.rows.append((event.received_at, values))
        self.time.append(elapsed)
        for channel in (1, 2):
            prefix = f"h{channel}_"
            self.temperatures[channel].append(_temperature(row[prefix + "temp_c"]))
            self.targets[channel].append(_temperature(row[prefix + "target_c"]))
            self.outputs[channel].append(int(row[prefix + "output"]))
            self.enabled[channel].append(int(row[prefix + "enabled"]))
        self.revision += 1
        return elapsed

    def clear(self) -> None:
        self.__init__(self.max_points)

    def last_row(self) -> dict | None:
        if not self.rows:
            return None
        return dict(zip(COLUMNS, self.rows[-1][1]))

    def series(self, channel: int, max_points: int | None = None) -> tuple[list[float], list[float]]:
        """Decimate by keeping the minimum and maximum of every time bucket."""
        limit = self.max_points if max_points is None else max_points
        times, temperatures = self.time, self.temperatures[channel]
        count = len(times)
        if count <= limit or limit < 4:
            return list(times), list(temperatures)
        bucket = max(1, count // (limit // 2))
        out_time: list[float] = []
        out_value: list[float] = []
        for start in range(0, count, bucket):
            valid = [(offset, value) for offset, value in
                     enumerate(temperatures[start:start + bucket]) if not math.isnan(value)]
            if not valid:
                continue
            lowest = min(valid, key=lambda item: item[1])
            highest = max(valid, key=lambda item: item[1])
            for offset, value in sorted({lowest, highest}, key=lambda item: item[0]):
                out_time.append(times[start + offset])
                out_value.append(value)
        return out_time, out_value

    def stats(self) -> dict:
        summary = {"count": len(self.rows), "skipped": self.skipped,
                   "duration": self.duration, "restarts": len(self.restarts)}
        for channel in (1, 2):
            values = [value for value in self.temperatures[channel] if not math.isnan(value)]
            summary[f"h{channel}"] = {
                "min": min(values) if values else None,
                "max": max(values) if values else None,
                "last": values[-1] if values else None,
                "current": self.temperatures[channel][-1] if self.temperatures[channel] else None,
                "target": next((value for value in reversed(self.targets[channel])
                                if not math.isnan(value)), None),
                "output": self.outputs[channel][-1] if self.outputs[channel] else None,
                "enabled": self.enabled[channel][-1] if self.enabled[channel] else None,
            }
        return summary

    def export_csv(self, path: Path) -> Path:
        """Same 16 columns as the reader plus ``received_at_utc``; new file only."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(("received_at_utc", *COLUMNS))
            for received_at, values in self.rows:
                writer.writerow((received_at, *values))
        return path


class EventLog:
    """JSON-lines sidecar: connection, commands, applied hash and program state."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._output = self.path.open("x", encoding="utf-8")

    def write(self, event: str, **data) -> None:
        if self._output is None:
            return
        payload = {"received_at_utc": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                   "event": event}
        payload.update(data)
        self._output.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        self._output.flush()

    def close(self) -> None:
        output, self._output = self._output, None
        if output is not None:
            output.close()


class CsvRecorder:
    """Creates a new CSV and flushes every row, so a crash keeps the recording."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._output = None
        try:
            self._output = self.path.open("x", encoding="utf-8", newline="")
            self._writer = csv.writer(self._output)
            self._writer.writerow(("received_at_utc", *COLUMNS))
            self._output.flush()
        except OSError:
            self.close()
            raise

    def write(self, received_at: str, values) -> None:
        if self._output is None:
            raise ValueError("запись CSV уже закрыта")
        self._writer.writerow((received_at, *tuple(values)))
        self._output.flush()
        self.rows += 1

    def close(self) -> None:
        output, self._output = self._output, None
        if output is not None:
            output.close()

    def __enter__(self) -> "CsvRecorder":
        return self

    def __exit__(self, *_):
        self.close()


def plan_series(points, ceiling: float | None = None) -> tuple[list[float], list[float]]:
    """Step line for the PC-side plan: hold each point for its duration."""
    times: list[float] = []
    values: list[float] = []
    moment = 0.0
    for point in points:
        temperature = float(point.temperature_c)
        if ceiling is not None:
            temperature = min(temperature, float(ceiling))
        duration = float(point.minutes * 60)
        times.extend((moment, moment + duration))
        values.extend((temperature, temperature))
        moment += duration
    return times, values
