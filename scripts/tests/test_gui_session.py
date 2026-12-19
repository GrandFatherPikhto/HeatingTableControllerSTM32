import csv
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

import read_telemetry as reader
from gui import session as gui_session
from gui.config import HeatingPoint


BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def values(**overrides) -> tuple:
    row = {
        "uptime_ms": "1000", "run_ms": "0", "running": "1", "lcd_ok": "1",
        "fault": "0", "fault_channel": "0",
        "h1_enabled": "1", "h1_target_c": "120", "h1_temp_c": "100.00",
        "h1_output": "1", "h1_done": "0",
        "h2_enabled": "0", "h2_target_c": "60", "h2_temp_c": "24.00",
        "h2_output": "0", "h2_done": "0",
    }
    row.update(overrides)
    return tuple(row[column] for column in reader.COLUMNS)


def event(offset: float, **overrides) -> gui_session.SampleEvent:
    return gui_session.SampleEvent(
        (BASE + timedelta(seconds=offset)).isoformat(timespec="milliseconds"), values(**overrides))


class SessionBufferTests(unittest.TestCase):
    def test_time_axis_and_channels(self):
        buffer = gui_session.SessionBuffer()
        buffer.add(event(0))
        buffer.add(event(2, h1_temp_c="101.50", h2_temp_c="25.25", h2_output="1"))
        buffer.add(event(4))
        self.assertEqual(buffer.time, [0.0, 2.0, 4.0])
        self.assertEqual(buffer.temperatures[1], [100.0, 101.5, 100.0])
        self.assertEqual(buffer.outputs[2], [0, 1, 0])
        stats = buffer.stats()
        self.assertEqual(stats["count"], 3)
        self.assertEqual(stats["duration"], 4.0)
        self.assertEqual(stats["h1"]["max"], 101.5)
        self.assertEqual(stats["h1"]["current"], 100.0)
        self.assertEqual(buffer.last_row()["h1_target_c"], "120")

    def test_sensor_error_is_stored_as_nan(self):
        buffer = gui_session.SessionBuffer()
        buffer.add(event(0))
        buffer.add(event(1, h1_temp_c=""))
        stats = buffer.stats()["h1"]
        self.assertNotEqual(stats["current"], stats["current"])  # NaN.
        self.assertEqual(stats["last"], 100.0)
        buffer.add(event(2))
        self.assertEqual(buffer.stats()["h1"]["current"], 100.0)

    def test_restart_after_uptime_reset_is_marked(self):
        buffer = gui_session.SessionBuffer()
        buffer.add(event(0, uptime_ms="5000"))
        buffer.add(event(1, uptime_ms="6000"))
        buffer.add(event(2, uptime_ms="100"))
        buffer.add(event(3, uptime_ms="200"))
        self.assertEqual(buffer.restarts, [2.0])
        self.assertEqual(buffer.stats()["restarts"], 1)

    def test_backwards_wall_clock_is_clamped(self):
        buffer = gui_session.SessionBuffer()
        buffer.add(event(0))
        buffer.add(event(5))
        buffer.add(gui_session.SampleEvent(
            (BASE + timedelta(seconds=3)).isoformat(timespec="milliseconds"), values()))
        self.assertEqual(buffer.time, [0.0, 5.0, 5.0])

    def test_decimation_keeps_peaks_and_bounds_length(self):
        buffer = gui_session.SessionBuffer(max_points=100)
        for index in range(1000):
            temperature = 100.0 + (index % 97) - 50.0
            if index == 500:
                temperature = 300.0
            if index == 600:
                temperature = 10.0
            buffer.add(event(index, h1_temp_c=f"{temperature:.2f}"))
        times, temperatures = buffer.series(1, max_points=100)
        self.assertLessEqual(len(times), 120)
        self.assertEqual(max(temperatures), 300.0)
        self.assertEqual(min(temperatures), 10.0)
        self.assertEqual(times, sorted(times))

    def test_export_matches_reader_format(self):
        buffer = gui_session.SessionBuffer()
        buffer.add(event(0))
        buffer.add(event(1, h1_temp_c="", h1_output="0"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.csv"
            buffer.export_csv(path)
            with path.open(newline="", encoding="utf-8") as source:
                rows = list(csv.reader(source))
            self.assertEqual(rows[0], ["received_at_utc", *reader.COLUMNS])
            self.assertEqual(len(rows), 3)
            for row in rows[1:]:
                self.assertEqual(reader.parse_row(",".join(row[1:]).encode("ascii")), row[1:])
            with self.assertRaises(FileExistsError):
                buffer.export_csv(path)

    def test_recorder_writes_header_and_flushes_each_row(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "live.csv"
            recorder = gui_session.CsvRecorder(path)
            try:
                recorder.write("2026-01-01T12:00:00.000+00:00", values())
                with path.open(newline="", encoding="utf-8") as source:
                    rows = list(csv.reader(source))
                self.assertEqual(rows[0], ["received_at_utc", *reader.COLUMNS])
                self.assertEqual(len(rows), 2)
                self.assertEqual(reader.parse_row(",".join(rows[1][1:]).encode("ascii")), rows[1][1:])
                self.assertEqual(recorder.rows, 1)
                with self.assertRaises(FileExistsError):
                    gui_session.CsvRecorder(path)
            finally:
                recorder.close()
            with self.assertRaises(ValueError):
                recorder.write("2026-01-01T12:00:01.000+00:00", values())

    def test_event_log_is_json_lines_and_flushed(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "run.events.jsonl"
            log = gui_session.EventLog(path)
            try:
                log.write("segment_start", hash=123, programs=["Heat100"])
                with path.open(encoding="utf-8") as source:
                    payload = json.loads(source.readline())
            finally:
                log.close()
            self.assertEqual(payload["event"], "segment_start")
            self.assertEqual(payload["hash"], 123)
            self.assertEqual(payload["programs"], ["Heat100"])

    def test_plan_series_is_a_step_line(self):
        points = [HeatingPoint(60, 5), HeatingPoint(120, 10)]
        times, values = gui_session.plan_series(points, ceiling=100)
        self.assertEqual(times, [0.0, 300.0, 300.0, 900.0])
        self.assertEqual(values, [60.0, 60.0, 100.0, 100.0])


if __name__ == "__main__":
    unittest.main()
