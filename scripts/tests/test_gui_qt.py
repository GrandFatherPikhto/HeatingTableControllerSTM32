import csv
import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.config import HeatingPoint, OvenConfig
from gui.session import SampleEvent
import read_telemetry as reader


HEADER = (",".join(reader.COLUMNS) + "\r\n").encode("ascii")
SAMPLE = b"1000,0,1,1,0,0,1,120,100.00,1,0,0,60,24.00,0,0\r\n"


HAVE_QT = all(importlib.util.find_spec(name) is not None
              for name in ("PyQt6", "pyqtgraph", "numpy"))

if HAVE_QT:
    from PyQt6.QtWidgets import QApplication, QTableWidgetItem

    from gui.main_window import MainWindow
    from gui.settings_dialog import SettingsDialog


def telemetry(offset_ms=0, h1="100.00", h2="24.00", output="1", uptime="1000"):
    row = {
        "uptime_ms": uptime, "run_ms": "0", "running": "1", "lcd_ok": "1",
        "fault": "0", "fault_channel": "0",
        "h1_enabled": "1", "h1_target_c": "120", "h1_temp_c": h1,
        "h1_output": output, "h1_done": "0",
        "h2_enabled": "0", "h2_target_c": "60", "h2_temp_c": h2,
        "h2_output": "0", "h2_done": "0",
    }
    values = tuple(row[column] for column in reader.COLUMNS)
    return SampleEvent(f"2026-01-01T12:00:{offset_ms // 1000:02d}.000+00:00", values)


@unittest.skipUnless(HAVE_QT, "нужны PyQt6 и pyqtgraph")
class QtGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.02)
        return False

    @unittest.skipUnless(os.name == "posix", "PTY-тест требует POSIX")
    def test_capture_from_pty_and_stop(self):
        import pty

        master, slave = pty.openpty()
        window = MainWindow(OvenConfig.default())
        with tempfile.TemporaryDirectory() as directory:
            window.config.csv_output = str(Path(directory) / "gui-{timestamp}.csv")
            try:
                window.config.port = os.ttyname(slave)
                window.start_capture()
                self.assertTrue(self.wait_until(
                    lambda: window.worker is not None and window.worker._stream is not None))
                live_path = window.recorder.path
                self.assertTrue(live_path.exists())
                os.write(master, HEADER + SAMPLE)
                self.assertTrue(self.wait_until(lambda: len(window.session) == 1))
                os.write(master, SAMPLE)
                self.assertTrue(self.wait_until(lambda: len(window.session) == 2))
                with live_path.open(newline="", encoding="utf-8") as source:
                    rows = list(csv.reader(source))
                self.assertEqual(rows[0], ["received_at_utc", *reader.COLUMNS])
                self.assertEqual(len(rows), 3, "строки должны быть уже на диске")
                window.refresh()
                self.assertIn("Отсчётов: 2", window.status_count.text())
                self.assertEqual(window.session.temperatures[1][-1], 100.0)
                self.assertEqual(window.session.temperatures[2][-1], 24.0)
                window.stop_capture()
                self.assertTrue(self.wait_until(lambda: window.worker is None))
                self.assertIsNone(window.recorder)
                self.assertEqual(window._saved_rows, 2)
                self.assertEqual(window.capture_action.text(), "Подключиться")
                self.assertIn(live_path.name, window.status_file.text())
                self.assertIn("CSV на диске", window.status_mode.text())
            finally:
                if window.worker is not None:
                    window.worker.request_stop()
                    window.worker.wait(2000)
                window._exported_rows = len(window.session)
                window.close()
                os.close(master)
                os.close(slave)

    def test_window_draws_curves_and_ceiling(self):
        config = OvenConfig.default()
        config.max_temp_c = 320.0
        config.points = [HeatingPoint(120, 10)]
        window = MainWindow(config)
        try:
            for index in range(3):
                window._on_sample(telemetry(index * 1000, h1=f"{100 + index:.2f}"))
            window.refresh()
            _, values = window.curve_h1.getData()
            self.assertEqual(len(values), 3)
            self.assertAlmostEqual(values[-1], 102.0)
            self.assertEqual(window.ceiling_line.value(), 320.0)
            self.assertGreaterEqual(window.plot.viewRange()[1][1], 320.0)
            self.assertIn("выход ON", window.status_h1.text())
            self.assertIn("→ 120 °C", window.status_h1.text())
            self.assertIn("24.00", window.status_h2.text())
            self.assertIn("выход OFF", window.status_h2.text())
            target_x, target_y = window.target_h1.getData()
            self.assertEqual(list(target_y), [120.0, 120.0])
            target_x, target_y = window.target_h2.getData()
            self.assertEqual(list(target_y), [60.0, 60.0])
            plan_x, plan_y = window.plan_curve.getData()
            self.assertEqual(list(plan_x)[:2], [0.0, 600.0])
            self.assertEqual(list(plan_y)[:2], [120.0, 120.0])
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_temperature_above_ceiling_is_recorded_and_plotted(self):
        config = OvenConfig.default()
        config.max_temp_c = 250.0
        window = MainWindow(config)
        try:
            window._on_sample(telemetry(0, h1="272.50"))
            window.refresh()
            _, values = window.curve_h1.getData()
            self.assertAlmostEqual(values[-1], 272.5)
            self.assertEqual(window.ceiling_line.value(), 250.0)
            self.assertGreater(window.plot.viewRange()[1][1], 272.5)
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_window_marks_controller_restart(self):
        window = MainWindow(OvenConfig.default())
        try:
            window._on_sample(telemetry(0, uptime="9000"))
            window._on_sample(telemetry(1000, uptime="10000"))
            window._on_sample(telemetry(2000, uptime="50"))
            window.refresh()
            self.assertEqual(len(window._restart_items), 1)
            self.assertEqual(window.session.restarts, [2.0])
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_settings_dialog_round_trip(self):
        dialog = SettingsDialog(OvenConfig.default())
        try:
            dialog.name_edit.setText("Плита с диском")
            dialog.id_edit.setText("plate-02")
            dialog.ceiling_spin.setValue(400.0)
            dialog.baud_spin.setValue(57600)
            dialog.csv_edit.setText("logs/plate-{timestamp}.csv")
            dialog.channel_editors[2].enabled.setChecked(True)
            dialog.channel_editors[1].target.setValue(150)
            dialog.channel_editors[1].pwm_period.setValue(5)
            dialog.add_point()
            config = dialog.collect()
            self.assertEqual(config.name, "Плита с диском")
            self.assertEqual(config.csv_output, "logs/plate-{timestamp}.csv")
            self.assertEqual(config.oven_id, "plate-02")
            self.assertEqual(config.max_temp_c, 400.0)
            self.assertEqual(config.baud, 57600)
            self.assertTrue(config.channel(2).enabled)
            self.assertEqual(config.channel(1).target_c, 150)
            self.assertEqual(config.channel(1).pwm_period_s, 5)
            self.assertEqual(len(config.points), 1)
        finally:
            dialog.deleteLater()

    def test_settings_dialog_rejects_bad_point(self):
        dialog = SettingsDialog(OvenConfig.default())
        try:
            dialog.add_point()
            dialog.points_table.setItem(0, 0, QTableWidgetItem("не число"))
            with self.assertRaises(ValueError):
                dialog.collect()
        finally:
            dialog.deleteLater()

    def test_settings_dialog_keeps_port_outside_list(self):
        config = OvenConfig.default()
        config.port = "/dev/serial/by-id/custom-device"
        dialog = SettingsDialog(config)
        try:
            self.assertEqual(dialog.current_port_text(), config.port)
            collected = dialog.collect()
            self.assertEqual(collected.port, config.port)
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
