"""Single serial owner: telemetry during commands and STOP priority."""
import importlib.util
import os
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import controller_link as link
import read_telemetry as reader


HAVE_QT = importlib.util.find_spec("PyQt6") is not None
if HAVE_QT:
    from PyQt6.QtCore import QCoreApplication

    from gui.link_worker import JobStream, LinkWorker


TELEMETRY = (",".join(reader.COLUMNS).replace(
    "uptime_ms,run_ms,running,lcd_ok,fault,fault_channel,"
    "h1_enabled,h1_target_c,h1_temp_c,h1_output,h1_done,"
    "h2_enabled,h2_target_c,h2_temp_c,h2_output,h2_done",
    "1000,0,1,1,0,0,1,120,100.00,1,0,0,60,24.00,0,0") + "\r\n").encode()


class FakeSerial:
    """Minimal pyserial replacement with automatic HT1 replies."""

    def __init__(self, *args, **kwargs):
        self.rx = bytearray()
        self.lock = threading.Lock()
        self.requests = []
        self.delay_status = threading.Event()
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.rx)

    def feed(self, data: bytes) -> None:
        with self.lock:
            self.rx.extend(data)

    def read(self, size):
        with self.lock:
            chunk = bytes(self.rx[:size])
            del self.rx[:size]
        if not chunk:
            time.sleep(0.01)
        return chunk

    def write(self, data):
        line = data.decode("ascii").strip()
        parts = line.rsplit(" ", 1)[0].split()
        operation, request_id = parts[1], parts[2]
        self.requests.append(operation)
        if operation == "STATUS" and self.delay_status.is_set():
            timer = threading.Timer(0.6, self._reply, (request_id, "HT1 STATE "
                f"{request_id} 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0"))
            timer.daemon = True
            timer.start()
        elif operation == "INFO":
            self._reply(request_id, f"HT1 CAPS {request_id} 2 1 50 250 300 2 8 4 12 "
                                    "192 160 1000 10000 63")
        elif operation == "CSTATE":
            self._reply(request_id, f"HT1 CONFIGSTATE {request_id} 1 0 0 0 0 0 0")
        elif operation == "STATUS":
            self._reply(request_id, f"HT1 STATE {request_id} 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0")
        else:
            self._reply(request_id, f"HT1 OK {request_id}")
        return len(data)

    def _reply(self, request_id, text):
        self.feed(link.frame(text))

    def flush(self):
        pass

    def cancel_read(self):
        pass

    def close(self):
        self.closed = True


class LostPortSerial(FakeSerial):
    """Handshake works, then a STATUS command loses the port."""

    def write(self, data):
        line = data.decode("ascii").strip()
        parts = line.rsplit(" ", 1)[0].split()
        if parts[1] == "STATUS":
            self.requests.append("STATUS")
            raise OSError("port lost during STATUS")
        return super().write(data)


@unittest.skipUnless(HAVE_QT, "нужны PyQt6")
class LinkWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def wait_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_telemetry_and_stop_priority(self):
        fake = FakeSerial()
        with patch("serial.Serial", return_value=fake):
            worker = LinkWorker("fake", 115200)
            samples = []
            failures = []
            done = []
            worker.sample.connect(lambda event: samples.append(event))
            worker.job_failed.connect(lambda token, name, text: failures.append((name, text)))
            worker.job_done.connect(lambda token, name, result: done.append(name))
            worker.start()
            try:
                fake.delay_status.set()
                worker.submit("slow", lambda stream: link.status(stream))
                self.assertTrue(self.wait_until(lambda: "STATUS" in fake.requests))
                fake.feed(TELEMETRY)
                self.assertTrue(self.wait_until(lambda: len(samples) == 1))
                worker.submit("stop", lambda stream: link.stop_session(stream), priority=True)
                self.assertTrue(self.wait_until(lambda: failures and "stop" in done))
                self.assertEqual(failures[0][0], "slow")
                self.assertIn("STOP", failures[0][1])
                self.assertIn("STOP", fake.requests)
                self.assertEqual(len(samples), 1)
            finally:
                worker.request_stop()
                worker.wait(2000)

    def test_input_assembly_is_shared_between_idle_and_jobs(self):
        worker = LinkWorker("unused", 115200)
        samples = []
        worker.sample.connect(samples.append)
        half = len(TELEMETRY) // 2
        worker.consume(TELEMETRY[:half], None)
        worker.consume(TELEMETRY[half:], JobStream(worker))
        self.assertEqual(len(samples), 1)
        worker.consume(TELEMETRY[:half], JobStream(worker))
        worker.consume(TELEMETRY[half:], None)
        self.assertEqual(len(samples), 2)
        worker.consume(TELEMETRY[:half], JobStream(worker))
        worker.consume(TELEMETRY[half:], JobStream(worker))
        self.assertEqual(len(samples), 3)
        self.assertEqual(worker._skipped, 0)

    def test_fault_5_and_6_accepted_and_7_skipped(self):
        worker = LinkWorker("unused", 115200)
        samples = []
        worker.sample.connect(samples.append)

        def row(fault: str) -> bytes:
            values = TELEMETRY.decode().strip().split(",")
            values[4] = fault
            return (",".join(values) + "\r\n").encode()

        row5 = row("5")
        row6 = row("6")
        worker.consume(row5[:10], None)
        worker.consume(row5[10:], None)
        worker.consume(row6, None)
        worker.consume(row("7"), None)
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples[0].values[4], "5")
        self.assertEqual(samples[1].values[4], "6")
        self.assertEqual(worker._skipped, 1)

    def test_ht1_frame_routes_where_it_is_completed(self):
        worker = LinkWorker("unused", 115200)
        reply = link.frame("HT1 CAPS 77 2 1 50 250 300 2 8 4 12 192 160 1000 10000 63")
        first, second = JobStream(worker), JobStream(worker)
        worker.consume(reply[:7], first)
        worker.consume(reply[7:], second)
        self.assertEqual(first.pending, b"")
        self.assertEqual(bytes(second.pending), reply)
        self.assertEqual(bytes(worker._rx), b"")

    def test_shutdown_finishes_requested_flash_writes_and_cancels_start(self):
        fake = FakeSerial()
        worker = LinkWorker("fake", 115200)
        entered, release = threading.Event(), threading.Event()
        done, cancelled, failed = [], [], []
        worker.job_done.connect(lambda token, name, result: done.append(name))
        worker.job_cancelled.connect(lambda token, name, text: cancelled.append(name))
        worker.job_failed.connect(lambda token, name, text: failed.append((name, text)))

        def save(stream):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test did not release save")
            return link.exchange(stream, "CCOMMIT", [123, 456])

        with patch("serial.Serial", return_value=fake):
            worker.submit("save", save)
            worker.submit("start", lambda stream: self.fail("START ran during shutdown"))
            worker.submit("status", lambda stream: link.status(stream))
            worker.submit("csave", lambda stream: link.exchange(stream, "CSAVE", [1, 456]))
            worker.start()
            try:
                self.assertTrue(self.wait_until(entered.is_set))
                worker.request_stop(finish_saves=True)
                with self.assertRaises(RuntimeError):
                    worker.submit("start", lambda stream: None)
                self.assertFalse(JobStream(worker).interrupted)
                release.set()
                self.assertTrue(self.wait_until(lambda: not worker.isRunning() and len(done) == 2))
                self.assertEqual(done, ["save", "csave"])
                self.assertEqual(set(cancelled), {"start", "status"})
                self.assertEqual(failed, [])
                self.assertEqual(fake.requests, ["INFO", "CCOMMIT", "CSAVE"])
                self.assertTrue(fake.closed)
            finally:
                release.set()
                worker.request_stop()
                worker.wait(2000)

    def test_stop_event_cannot_be_cleared_by_job_transition(self):
        worker = LinkWorker("unused", 115200)
        worker.serial = FakeSerial()
        worker.submit("start", lambda stream: self.fail("start after shutdown"))
        worker.request_stop()
        worker.interrupted = False  # Simulate an already-running job finishing.
        self.assertIsNone(worker._next_job())
        self.assertTrue(JobStream(worker).interrupted)
        with self.assertRaises(RuntimeError):
            JobStream(worker).write(b"HT1 START 1 2 3 0 0\r\n")
        self.assertEqual(worker.serial.requests, [])

    def test_job_exchange_does_not_use_uncancellable_serial_flush(self):
        worker = LinkWorker("unused", 115200)
        worker.serial = FakeSerial()
        with patch.object(worker.serial, "flush", side_effect=AssertionError("tcdrain would block")):
            result = link.status(JobStream(worker), timeout=.5)
        self.assertEqual(result["running"], 0)
        self.assertEqual(worker.serial.requests, ["STATUS"])

    def test_reconnect_discards_queued_mutating_jobs(self):
        first, second = LostPortSerial(), FakeSerial()
        connected = []
        mutations = []
        failures = []
        with patch("serial.Serial", side_effect=[first, second]):
            worker = LinkWorker("fake", 115200)
            worker.connected.connect(lambda: connected.append(1))
            worker.job_failed.connect(
                lambda token, name, text: failures.append((name, text)))
            worker.start()
            try:
                worker.submit("boom", lambda stream: link.status(stream))
                worker.submit("apply", lambda stream: mutations.append("apply"))
                self.assertTrue(self.wait_until(lambda: len(connected) >= 2, timeout=5))
                self.assertTrue(self.wait_until(
                    lambda: any(name == "apply" for name, _text in failures)))
                self.assertEqual(mutations, [])
                self.assertEqual(second.requests[0], "INFO")
                self.assertIn("отменено", dict(failures)["apply"])
            finally:
                worker.request_stop()
                worker.wait(3000)


if __name__ == "__main__":
    unittest.main()
