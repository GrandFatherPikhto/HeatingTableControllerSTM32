"""Closing after flash writes must not block Qt or open cancellation dialogs."""
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication, QMessageBox

import controller_link as link
from gui.config import OvenConfig
from gui.link_worker import LinkWorker
from gui.main_window import MainWindow
from gui.session import SampleEvent
from test_link_worker import FakeSerial


class PendingWorker(QObject):
    finished = pyqtSignal()
    accepted = 0
    idle = False

    def __init__(self):
        super().__init__()
        self.jobs = []
        self.stop_requests = []
        self.waits = []
        self.running = True

    def submit(self, name, function, **kwargs):
        self.jobs.append((name, function))
        return len(self.jobs)

    def request_stop(self, **kwargs):
        self.stop_requests.append(kwargs)

    def wait(self, timeout):
        self.waits.append(timeout)
        return not self.running

    def isRunning(self):
        return self.running

    def complete(self):
        self.running = False
        self.finished.emit()


class GuiShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def window(self):
        window = MainWindow(OvenConfig.default())
        window.show()
        self.addCleanup(lambda: self.dispose(window))
        return window

    def dispose(self, window):
        window.link = None
        window._exported_rows = len(window.session)
        window.close()
        self.app.processEvents()

    def drain_events(self):
        for _ in range(5):
            self.app.processEvents()

    def connect_worker(self, window):
        worker = PendingWorker()
        window.link = worker
        worker.finished.connect(window._on_capture_finished)
        window._device_ready = True
        return worker

    def test_close_waits_asynchronously_for_pending_save(self):
        window = self.window()
        worker = self.connect_worker(window)
        token = window._submit("save", lambda stream: {})
        start = time.monotonic()
        window.close()
        self.assertLess(time.monotonic() - start, .2)
        self.assertEqual(worker.waits, [], "Qt thread must never wait() for UART")
        self.assertTrue(window.isVisible(), "window stays alive until the serial thread finishes")
        self.assertEqual(worker.stop_requests, [{"finish_saves": True}])
        with patch.object(window, "_submit") as submit:
            window._on_job_done(token, "save", {"hash": 123, "state": {}})
            submit.assert_not_called()  # No post-save sync while closing.
        worker.complete()
        self.drain_events()
        self.assertFalse(window.isVisible())

    def test_expected_shutdown_does_not_open_error_dialog(self):
        window = self.window()
        worker = self.connect_worker(window)
        with patch("gui.main_window.QMessageBox.critical") as critical, \
             patch("gui.main_window.QMessageBox.information") as info:
            window.close()
            window._on_job_failed(10, "read", "соединение закрыто")
            window._on_job_unknown(11, "apply", "connection closed")
            worker.complete()
            self.drain_events()
            critical.assert_not_called()
            info.assert_not_called()

    def test_flash_badge_follows_verified_result_not_button_click(self):
        window = self.window()
        self.connect_worker(window)
        self.assertIn("все профили", window.write_action.text())
        self.assertIn(window.write_action, window.flash_toolbar.actions())
        token = window._submit("save", lambda stream: {})
        self.assertIn("Запись профилей", window.status_write.text())
        self.assertFalse(window.write_action.isEnabled())
        window._on_job_done(token, "save", {"hash": 123, "state": {}})
        self.assertIn("Запись окончена", window.status_write.text())
        token = window._submit("csave", lambda stream: {})
        with patch.object(window, "_error"):
            window._on_job_failed(token, "csave", "flash failure")
        self.assertIn("Ошибка записи", window.status_write.text())
        token = window._submit("save", lambda stream: {})
        with patch.object(window, "_info"):
            window._on_job_unknown(token, "save", "ACK lost; CSTATE unavailable")
        self.assertIn("не подтверждена", window.status_write.text())

    def test_save_all_profiles_uses_frozen_whole_library(self):
        config = OvenConfig.load(Path(__file__).resolve().parent / "fixtures/programs-v3.toml")
        config.path = None
        window = MainWindow(config)
        self.addCleanup(lambda: self.dispose(window))
        worker = self.connect_worker(window)
        window.editor.select_program(config.programs[-1])
        expected = [p.name for p in config.programs]
        window.write_controller()
        name, function = worker.jobs[0]
        self.assertEqual(name, "save")
        config.programs[0].steps[0].target_c = 70

        class Stream:
            class worker:
                caps = {"protocol": 3, "schema": 3, "features": 255}

        with patch.object(link, "upload_bundle") as upload:
            function(Stream())
        profile = upload.call_args.args[1]
        self.assertEqual([p["name"] for p in profile["programs"]], expected)
        self.assertEqual(profile["programs"][0]["steps"][0]["target_c"], 80)
        self.assertEqual(upload.call_args.kwargs["mode"], "save")

    def test_failed_flash_write_cancels_close_after_worker_has_finished(self):
        window = self.window()
        worker = self.connect_worker(window)
        token = window._submit("save", lambda stream: {})
        with patch("gui.main_window.QMessageBox.critical") as critical:
            window.close()
            window._on_job_failed(token, "save", "flash failure")
            critical.assert_not_called()  # Defer dialog until UART is fully closed.
            worker.complete()
            self.drain_events()
            self.assertTrue(window.isVisible())
            self.assertIsNone(window.link)
            self.assertFalse(window._closing)
            critical.assert_called_once()

    def test_cancel_close_keeps_connection_and_recording(self):
        window = self.window()
        worker = self.connect_worker(window)
        window.session.add(SampleEvent("2026-12-15T12:00:00+00:00", tuple(
            "1000,0,1,1,0,0,1,80,25.00,0,0,0,100,,0,0".split(","))))
        with patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Cancel):
            window.close()
        self.assertEqual(worker.stop_requests, [])
        self.assertIs(window.link, worker)
        self.assertFalse(window._closing)
        self.assertTrue(window.isVisible())

    def test_discard_telemetry_is_not_asked_twice_during_async_close(self):
        window = self.window()
        worker = self.connect_worker(window)
        window.session.add(SampleEvent("2026-12-15T12:00:00+00:00", tuple(
            "1000,0,1,1,0,0,1,80,25.00,0,0,0,100,,0,0".split(","))))
        with patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
            window.close()
            worker.complete()
            self.drain_events()
            self.assertFalse(window.isVisible())
            question.assert_called_once()

    def test_real_worker_save_and_close_keeps_event_loop_alive(self):
        window = self.window()
        fake = FakeSerial()
        worker = LinkWorker("fake", 115200)
        window.link = worker
        window._device_ready = True
        worker.job_done.connect(window._on_job_done)
        worker.job_failed.connect(window._on_job_failed)
        worker.job_unknown.connect(window._on_job_unknown)
        worker.job_cancelled.connect(window._on_job_cancelled)
        worker.finished.connect(window._on_capture_finished)
        entered, release = threading.Event(), threading.Event()

        def save(stream):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("GUI event loop did not release flash save")
            link.exchange(stream, "CCOMMIT", [123, 456])
            return {"hash": 456, "state": link.config_state(stream)}

        with patch("serial.Serial", return_value=fake), \
             patch("gui.main_window.QMessageBox.critical") as critical:
            window._submit("save", save)
            worker.start()
            try:
                deadline = time.monotonic() + 2
                while not entered.is_set() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.005)
                self.assertTrue(entered.is_set())
                QTimer.singleShot(30, release.set)  # Requires a live Qt event loop.
                window.close()
                deadline = time.monotonic() + 3
                while (window.isVisible() or worker.isRunning()) and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.005)
                self.assertFalse(window.isVisible())
                self.assertFalse(worker.isRunning())
                self.assertEqual(fake.requests, ["INFO", "CCOMMIT", "CSTATE"])
                self.assertIn("Запись окончена", window.status_write.text())
                self.assertTrue(fake.closed)
                critical.assert_not_called()
            finally:
                release.set()
                worker.request_stop()
                worker.wait(2000)
