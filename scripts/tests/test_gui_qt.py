import csv
import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import controller_link as link
from gui.config import HeatingPoint, OvenConfig, Program, ProgramStep
from gui.program_editor import ProgramEditor
from gui.session import CsvRecorder, SampleEvent
from profile_io import load_profile
import read_telemetry as reader


HEADER = (",".join(reader.COLUMNS) + "\r\n").encode("ascii")
SAMPLE = b"1000,0,1,1,0,0,1,120,100.00,1,0,0,60,24.00,0,0\r\n"


HAVE_QT = all(importlib.util.find_spec(name) is not None
              for name in ("PyQt6", "pyqtgraph", "numpy"))

if HAVE_QT:
    from PyQt6.QtWidgets import QApplication, QMessageBox, QTableWidgetItem

    from gui.main_window import MainWindow
    from gui.settings_dialog import SettingsDialog


def wire_program(name, *, target=100, hold=10, channel=1, pwm=2):
    return link.wire_programs([{
        "name": name, "channel": channel, "pwm_period_s": pwm,
        "steps": [{"target_c": target, "hold_min": hold}],
    }])[0]


def active_bundle(programs, *, active_hash=0x1234, models=None, channels=None):
    return {
        "state": {"revision": 3, "active_hash": active_hash,
                  "saved_hash": active_hash, "dirty": 0, "ram": 0,
                  "token": 0, "received_mask": 0},
        "programs": programs,
        "models": models or {},
        "channels": channels or [],
        "caps": {"protocol": 5, "schema": 5, "features": 255},
    }


def telemetry(offset_ms=0, h1="100.00", h2="24.00", output="1", uptime="1000",
              target="120"):
    row = {
        "uptime_ms": uptime, "run_ms": "0", "running": "1", "lcd_ok": "1",
        "fault": "0", "fault_channel": "0",
        "h1_enabled": "1", "h1_target_c": target, "h1_temp_c": h1,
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
                    lambda: window.link is not None and window.link.serial is not None))
                os.write(master, HEADER + SAMPLE)
                self.assertTrue(self.wait_until(lambda: len(window.session) == 1))
                self.assertIsNotNone(window.recorder)
                live_path = window.recorder.path
                self.assertTrue(live_path.exists())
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
                self.assertTrue(self.wait_until(lambda: window.link is None))
                self.assertIsNone(window.recorder)
                self.assertEqual(window._saved_rows, 2)
                self.assertEqual(window.capture_action.text(), "Подключиться")
                self.assertIn(live_path.name, window.status_file.text())
                self.assertIn("CSV на диске", window.status_mode.text())
            finally:
                if window.link is not None:
                    window.link.request_stop()
                    window.link.wait(2000)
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
            self.assertEqual(list(target_y), [120.0, 120.0, 120.0])
            target_x, target_y = window.target_h2.getData()
            self.assertEqual(list(target_y), [60.0, 60.0, 60.0])
            plan_x, plan_y = window.plan_curve.getData()
            self.assertEqual(list(plan_x)[:2], [0.0, 600.0])
            self.assertEqual(list(plan_y)[:2], [120.0, 120.0])
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_live_display_uses_active_channel_settings(self):
        window = MainWindow(OvenConfig.default())
        try:
            window.link = object()
            bundle = active_bundle([wire_program("H2Test", channel=2)],
                                   channels=[{"channel": 1, "enabled": True},
                                             {"channel": 2, "enabled": False}])
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 0}
            window._update_status()
            self.assertFalse(window.status_h1.isHidden())
            self.assertTrue(window.status_h2.isHidden())
            self.assertTrue(window.curve_h1.isVisible())
            self.assertFalse(window.curve_h2.isVisible())
            window.device_status = {"selected": 1}
            window._update_status()
            self.assertTrue(window.status_h1.isHidden())
            self.assertFalse(window.status_h2.isHidden())
            self.assertFalse(window.curve_h1.isVisible())
            self.assertTrue(window.curve_h2.isVisible())
        finally:
            window.link = None
            window.close()

    def test_diag_channel_uses_active_slot_not_editor(self):
        config = OvenConfig.default()
        config.programs = [Program(name="EditorH2", channel=2, pwm_period_s=2,
                                  steps=[ProgramStep(100, 10)],
                                  id="c0010000-0000-4000-8000-000000000001")]
        window = MainWindow(config)
        window.link = object()
        try:
            bundle = active_bundle([wire_program("RunH1", channel=1)],
                                   channels=[{"channel": 1, "enabled": True},
                                             {"channel": 2, "enabled": False}])
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 1}
            self.assertEqual(window._diag_channel(), 1)
            bundle2 = active_bundle([wire_program("RunH2", channel=2)], active_hash=0x5678)
            window.device_state = bundle2["state"]
            window._set_active_bundle(bundle2)
            window.device_status = {"selected": 1}
            self.assertEqual(window._diag_channel(), 2)
        finally:
            window.link = None
            window.close()

    def test_diag_channel_manual_rules(self):
        window = MainWindow(OvenConfig.default())
        window.link = object()
        try:
            state = {"revision": 3, "active_hash": 0x1234, "saved_hash": 0x1234,
                     "dirty": 0, "ram": 0, "token": 0, "received_mask": 0}

            def apply(channels):
                window.device_state = state
                window._set_active_bundle(active_bundle([], channels=channels))
                window.device_status = {"selected": 0}

            apply([{"channel": 1, "enabled": False}, {"channel": 2, "enabled": True}])
            self.assertEqual(window._diag_channel(), 2)
            apply([{"channel": 1, "enabled": True}, {"channel": 2, "enabled": True}])
            self.assertIn(window._diag_channel(), (1, 2))
            apply([{"channel": 1, "enabled": False}, {"channel": 2, "enabled": False}])
            self.assertIn(window._diag_channel(), (1, 2))
        finally:
            window.link = None
            window.close()

    def test_diag_current_discards_stale(self):
        window = MainWindow(OvenConfig.default())
        sentinel = object()
        window.link = sentinel
        try:
            bundle = active_bundle([wire_program("RunH1", channel=1)], active_hash=0x1234)
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 1}
            window.device_diag = {"channel": 1, "power_permille": 500}
            window._diag_result_context = {"channel": 1, "slot": 1, "hash": 0x1234, "link": sentinel}
            self.assertEqual(window._diag_current(), window.device_diag)
            window.device_state["active_hash"] = 0x9999
            self.assertIsNone(window._diag_current())
            window.device_state["active_hash"] = 0x1234
            window.device_status = {"selected": 0}
            self.assertIsNone(window._diag_current())
            window.device_status = {"selected": 1}
            window.link = object()
            self.assertIsNone(window._diag_current())
        finally:
            window.link = None
            window.close()

    def test_diag_requires_snapshot_not_editor(self):
        config = OvenConfig.default()
        config.programs = [Program(name="EditorH2", channel=2, pwm_period_s=2,
                                  steps=[ProgramStep(100, 10)],
                                  id="c0010000-0000-4000-8000-000000000002")]
        config._programs_present = True
        window = MainWindow(config)
        try:
            submitted = []
            window._submit = lambda name, fn: submitted.append((name, fn))
            window._device_ready = True
            window.link = SimpleNamespace(idle=True)
            self.assertIsNone(window._diag_channel())
            window._poll_diag = True
            window._poll_device()
            self.assertEqual(submitted[0][0], "status")
        finally:
            window.link = None
            window.close()

    def test_program_status_labels_diag_channel(self):
        window = MainWindow(OvenConfig.default())
        window.link = object()
        try:
            bundle = active_bundle([wire_program("RunH1", channel=1)])
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 1, "stage": 1, "phase": 1,
                                    "remaining_ms": 0}
            window.device_diag = {"channel": 1, "power_permille": 500}
            window._diag_result_context = {"channel": 1, "slot": 1,
                                    "hash": bundle["state"]["active_hash"],
                                    "link": window.link}
            window._update_program_status()
            self.assertIn("H1: P=50%", window.status_program.text())
            # Stale hash hides the result even while the channel still matches.
            window.device_state["active_hash"] = 0x9999
            window._update_program_status()
            self.assertNotIn("H1: P=", window.status_program.text())
        finally:
            window.link = None
            window.close()

    def test_poll_device_selects_diag_from_snapshot(self):
        window = MainWindow(OvenConfig.default())
        try:
            submitted = []
            window._submit = lambda name, fn: submitted.append((name, fn))
            window._device_ready = True
            window.link = SimpleNamespace(idle=True)
            bundle = active_bundle([wire_program("RunH1", channel=1)])
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 1}
            window._poll_diag = True
            with patch.object(link, "diag", return_value={"channel": 1}) as diag:
                window._poll_device()
                self.assertEqual(submitted[0][0], "diag")
                submitted[0][1](None)
                diag.assert_called_once_with(None, 1)
            window._active_bundle = None
            submitted.clear()
            window._poll_diag = True
            window._poll_device()
            self.assertEqual(submitted[0][0], "status")
        finally:
            window.link = None
            window.close()

    def test_manual_diag_poll_response_display_alternates(self):
        window = MainWindow(OvenConfig.default())
        try:
            submitted = []
            window._submit = lambda name, fn: submitted.append((name, fn))
            window._device_ready = True
            window.link = SimpleNamespace(idle=True)
            bundle = active_bundle([], channels=[{"channel": 1, "enabled": True},
                                                 {"channel": 2, "enabled": True}])
            window.device_state = bundle["state"]
            window._set_active_bundle(bundle)
            window.device_status = {"selected": 0, "stage": 0, "phase": 0}
            with patch.object(link, "diag",
                              side_effect=lambda stream, ch: {"channel": ch,
                                                              "power_permille": 400 + ch * 100}):
                window._poll_diag = True
                window._poll_device()
                _, request = submitted[0]
                context, result = request(None)
                self.assertEqual(context["channel"], 1)
                window._on_job_done(0, "diag", (context, result))
                self.assertIn("H1: P=50%", window.status_program.text())

                window._poll_diag = True
                window._poll_device()
                _, request = submitted[1]
                context, result = request(None)
                self.assertEqual(context["channel"], 2)
                window._on_job_done(0, "diag", (context, result))
                self.assertIn("H2: P=60%", window.status_program.text())
                self.assertNotIn("H1: P=", window.status_program.text())
        finally:
            window.link = None
            window.close()

    def test_program_change_hides_old_power_until_new_response(self):
        window = MainWindow(OvenConfig.default())
        try:
            submitted = []
            window._submit = lambda name, fn: submitted.append((name, fn))
            window._device_ready = True
            window.link = SimpleNamespace(idle=True)
            bundle1 = active_bundle([wire_program("RunH1", channel=1)], active_hash=0x1111)
            window.device_state = bundle1["state"]
            window._set_active_bundle(bundle1)
            window.device_status = {"selected": 1, "stage": 1, "phase": 1, "remaining_ms": 0}
            with patch.object(link, "diag",
                              side_effect=lambda stream, ch: {"channel": ch,
                                                              "power_permille": 700}):
                window._poll_diag = True
                window._poll_device()
                _, request = submitted[0]
                context, result = request(None)
                window._on_job_done(0, "diag", (context, result))
                self.assertIn("H1: P=70%", window.status_program.text())

                bundle2 = active_bundle([wire_program("RunH2", channel=2)], active_hash=0x2222)
                window.device_state = bundle2["state"]
                window._set_active_bundle(bundle2)
                window.device_status = {"selected": 1, "stage": 1, "phase": 1, "remaining_ms": 0}
                window._update_program_status()
                self.assertNotIn("H1: P=", window.status_program.text())
                self.assertIn("RunH2", window.status_program.text())

                window._poll_diag = True
                window._poll_device()
                _, request = submitted[1]
                context, result = request(None)
                self.assertEqual(context["channel"], 2)
                window._on_job_done(0, "diag", (context, result))
                self.assertIn("H2: P=70%", window.status_program.text())
                self.assertNotIn("H1: P=", window.status_program.text())
        finally:
            window.link = None
            window.close()

    def test_target_history_is_stepped_and_editor_checks_model_range(self):
        config = OvenConfig.default()
        config.extra["thermal_model"] = {"channel": 1, "control_min_c": 100,
                                         "control_max_c": 150}
        program = Program(name="Heat100", channel=1, pwm_period_s=2,
                          steps=[ProgramStep(100, 10)],
                          id="b1656e20-c823-4a4e-9a4c-81c532af7a40")
        config.programs = [program]
        config._programs_present = True
        window = MainWindow(config)
        editor = window.editor
        try:
            self.assertIn("100–150", editor.range_label.text())
            active = active_bundle([wire_program("Heat100", target=100)], active_hash=0x1234)
            window.device_state = active["state"]
            window._set_active_bundle(active)
            window.device_status = {"selected": 1, "stage": 1, "phase": 1,
                                    "remaining_ms": 0}
            self.assertEqual(window._actual_target(), 100)
            window._update_program_status()
            self.assertIn("Heat100", window.status_program.text())
            window._on_sample(telemetry(0, h1="100.00", target="120"))
            window._on_sample(telemetry(1000, h1="110.00", target="200"))
            window.refresh()
            _, values = window.target_h1.getData()
            self.assertEqual(list(values), [120.0, 200.0])
            editor.add_program()
            self.assertEqual(len(config.programs), 2)
            self.assertNotEqual(config.programs[0].id, config.programs[1].id)
            self.assertRegex(config.programs[1].id, link.PROGRAM_ID.pattern)
            editor.select_program(program)
            editor.copy_program()
            self.assertEqual(len({item.id for item in config.programs}), 3)
            editor.select_program(program)
            editor.add_step()
            self.assertEqual(len(program.steps), 2)
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_program_editor_rejects_duplicate_and_bad_uuid(self):
        config = OvenConfig.default()
        with self.assertRaises(ValueError):
            link.normalize_programs([
                {"id": "b1656e20-c823-4a4e-9a4c-81c532af7a40", "name": "One",
                 "channel": 1, "pwm_period_s": 2, "steps": [{"target_c": 80, "hold_min": 0}]},
                {"id": "b1656e20-c823-4a4e-9a4c-81c532af7a40", "name": "Two",
                 "channel": 1, "pwm_period_s": 2, "steps": [{"target_c": 90, "hold_min": 0}]},
            ])
        with self.assertRaises(ValueError):
            link.normalize_programs([
                {"id": "B1656E20-C823-4A4E-9A4C-81C532AF7A40", "name": "One",
                 "channel": 1, "pwm_period_s": 2, "steps": [{"target_c": 80, "hold_min": 0}]},
            ])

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

    def test_sync_does_not_replace_document_or_write_toml(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oven.toml"
            config = OvenConfig.default()
            config.programs = [Program(
                name="Local", channel=1, pwm_period_s=2,
                steps=[ProgramStep(100, 10)],
                id="b1656e20-c823-4a4e-9a4c-81c532af7a40")]
            config._programs_present = True
            config.save(path)
            loaded = OvenConfig.load(path)
            before = path.read_bytes()
            window = MainWindow(loaded)
            try:
                result = active_bundle([wire_program("Remote", target=120)],
                                       active_hash=0xABC)
                with patch.object(window, "_submit"), \
                        patch.object(window.config, "save") as save:
                    window._on_job_done(1, "sync", result)
                save.assert_not_called()
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual([program.name for program in window.config.programs],
                                 ["Local"])
                self.assertEqual(window._active_program(1)["name"], "Remote")
                self.assertIn("черновик не изменён", window.statusBar().currentMessage())
            finally:
                window._exported_rows = len(window.session)
                window.close()

    def test_select_uses_active_slot_and_active_name(self):
        first = Program(
            name="Photores80", channel=1, pwm_period_s=2,
            steps=[ProgramStep(80, 10)],
            id="b1656e20-c823-4a4e-9a4c-81c532af7a40")
        second = Program(
            name="Sold240", channel=1, pwm_period_s=2,
            steps=[ProgramStep(240, 10)],
            id="c1656e20-c823-4a4e-9a4c-81c532af7a41")
        config = OvenConfig.default()
        config.programs = [first, second]
        window = MainWindow(config)
        try:
            active = active_bundle([
                wire_program("Sold240", target=240),
                wire_program("Photores80", target=80),
            ], active_hash=0x777)
            window.device_state = active["state"]
            window._set_active_bundle(active)

            def slot_for(program):
                captured = {}
                with patch.object(window, "_submit",
                                  side_effect=lambda name, function, priority=False:
                                  captured.update(name=name, function=function)), \
                        patch.object(link, "select_program", return_value={}) as select:
                    window.editor.select_program(program)
                    window.select_controller()
                    captured["function"](object())
                    self.assertEqual(captured["name"], "select")
                    self.assertEqual(select.call_args.kwargs["expected_hash"], 0x777)
                    return select.call_args.args[1]

            self.assertEqual(slot_for(first), 2)
            window.config.programs = [second, first]
            window.editor.set_config(window.config)
            self.assertEqual(slot_for(second), 1)

            new = Program(name="New", channel=2, pwm_period_s=2,
                          steps=[ProgramStep(120, 10)],
                          id="d1656e20-c823-4a4e-9a4c-81c532af7a42")
            window.config.programs = [second, new]
            window.editor.set_config(window.config)
            window.editor.select_program(new)
            with patch.object(window, "_error") as error, \
                    patch.object(window, "_submit") as submit:
                window.select_controller()
                submit.assert_not_called()
                self.assertTrue(error.called)

            window.device_status = {"selected": 2, "stage": 1, "phase": 1,
                                    "remaining_ms": 0}
            window._update_program_status()
            self.assertIn("Photores80", window.status_program.text())

            window.device_state = {"active_hash": 0x999}
            window.link = object()
            with patch.object(window, "_info") as info, \
                    patch.object(window, "_submit") as submit:
                window.select_controller()
                self.assertEqual(submit.call_args.args[0], "sync")
                self.assertTrue(info.called)
            window.link = None

            with patch.object(window, "_info") as info, \
                    patch.object(window, "_submit") as submit:
                window._on_job_failed(
                    1, "select", "конфигурация изменилась, начни загрузку заново")
                self.assertEqual(submit.call_args.args[0], "sync")
                self.assertTrue(info.called)
        finally:
            window._exported_rows = len(window.session)
            window.close()

    def test_import_replaces_editor_but_not_file_until_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oven.toml"
            config = OvenConfig.default()
            config.programs = [Program(
                name="Local", channel=1, pwm_period_s=2,
                steps=[ProgramStep(100, 10)],
                id="e1656e20-c823-4a4e-9a4c-81c532af7a43")]
            config._programs_present = True
            config.save(path)
            before = path.read_bytes()
            window = MainWindow(OvenConfig.load(path))
            try:
                active = active_bundle([], active_hash=0xCDE)
                window.device_state = active["state"]
                window._set_active_bundle(active)
                with patch("gui.main_window.QMessageBox.question",
                           return_value=QMessageBox.StandardButton.Yes):
                    window.import_controller()
                self.assertEqual(window.config.programs, [])
                self.assertEqual(path.read_bytes(), before)
                window.save_config()
                self.assertEqual(OvenConfig.load(path).programs, [])
            finally:
                window._exported_rows = len(window.session)
                window.close()

    def test_snapshot_has_both_models_and_one_file_per_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            window = MainWindow(OvenConfig.default())
            recorder = CsvRecorder(Path(directory) / "capture.csv")
            window.recorder = recorder
            channels = [
                {"channel": 1, "enabled": 1, "target_c": 100, "minutes": 0,
                 "lead_s": 0, "pwm_period_s": 2},
                {"channel": 2, "enabled": 0, "target_c": 60, "minutes": 0,
                 "lead_s": 0, "pwm_period_s": 2},
            ]
            models = {
                1: {"kind": "heater_disk_convection_radiation_v1", "channel": 1,
                    "control_enabled": True, "controller_tag": 11,
                    "control_min_c": 50, "control_max_c": 250},
                2: {"kind": "heater_disk_convection_radiation_v1", "channel": 2,
                    "control_enabled": False, "controller_tag": 22,
                    "control_min_c": 60, "control_max_c": 200},
            }
            try:
                first_bundle = active_bundle(
                    [wire_program("One", target=100)], active_hash=0xAAAA,
                    models=models, channels=channels)
                window.device_state = first_bundle["state"]
                window._set_active_bundle(first_bundle)
                first = window._write_snapshot()
                self.assertIsNotNone(first)
                self.assertTrue(first.name.endswith("-applied-0000aaaa.toml"))
                profile = load_profile(first)
                self.assertEqual({str(key) for key in profile["models"]}, {"1", "2"})
                self.assertEqual(profile["thermal_model"]["channel"], 1)
                self.assertEqual(profile["device"]["active_hash"], 0xAAAA)
                frozen = first.read_bytes()
                self.assertEqual(window._write_snapshot(), first)
                self.assertEqual(first.read_bytes(), frozen)

                second_bundle = active_bundle(
                    [wire_program("Two", target=120)], active_hash=0xBBBB,
                    models=models, channels=channels)
                window.device_state = second_bundle["state"]
                window._set_active_bundle(second_bundle)
                second = window._write_snapshot()
                self.assertNotEqual(first, second)
                self.assertTrue(second.exists())
                self.assertEqual(first.read_bytes(), frozen)

                window._start_event_log()
                window.event_log.close()
                window.event_log = None
                events = [json.loads(line) for line in
                          (Path(directory) / "capture.events.jsonl").read_text(
                              encoding="utf-8").splitlines()]
                self.assertEqual(events[0]["event"], "segment_start")
                self.assertEqual(events[0]["snapshot"], second.name)
            finally:
                window._close_recorder()
                window.close()

    def test_stop_messages_do_not_claim_unconfirmed_shutdown(self):
        window = MainWindow(OvenConfig.default())
        try:
            window._on_job_done(1, "stop", {
                "ack": False, "verified": False, "running": None, "status": None})
            self.assertIn("не доказано", window.statusBar().currentMessage())
            window._on_job_done(2, "stop", {
                "ack": False, "verified": True, "running": 0,
                "status": {"selected": 0, "stage": 0, "phase": 0,
                           "remaining_ms": 0}})
            self.assertIn("STATUS подтверждает", window.statusBar().currentMessage())
            window._on_job_done(3, "stop", {
                "ack": True, "verified": True, "running": 1,
                "status": {"selected": 0, "stage": 0, "phase": 1,
                           "remaining_ms": 0}})
            self.assertIn("продолжается", window.statusBar().currentMessage())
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
            dialog.channel_editors[1].target.setValue(49)
            self.assertEqual(dialog.channel_editors[1].target.value(), 50)
            dialog.channel_editors[1].target.setValue(80)
            self.assertEqual(dialog.collect().channel(1).target_c, 80)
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
