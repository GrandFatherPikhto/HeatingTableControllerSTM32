import contextlib
import csv
from datetime import datetime
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

import read_telemetry as reader


HEADER = (",".join(reader.COLUMNS) + "\r\n").encode("ascii")
SAMPLE = b"10000,5000,1,1,0,0,1,100,99.75,1,0,0,100,24.25,0,0\r\n"
SENSOR_ERROR = b"250,0,0,1,1,1,1,100,,0,0,0,100,24.25,0,0\r\n"
SCRIPT = Path(reader.__file__).resolve()


class FakeSerial:
    in_waiting = 0

    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def read(self, size):
        try:
            return next(self.chunks)
        except StopIteration:
            raise KeyboardInterrupt


class ReaderTests(unittest.TestCase):
    def capture(self, chunks):
        output = io.StringIO(newline="")
        with contextlib.redirect_stderr(io.StringIO()):
            count = reader.capture(FakeSerial(chunks), output)
        return count, list(csv.reader(io.StringIO(output.getvalue())))

    def test_fragmented_lines_timeouts_and_repeated_headers(self):
        count, rows = self.capture([
            b"partial,row\r\n", HEADER[:35], b"", HEADER[35:],
            SAMPLE[:20], b"", SAMPLE[20:], HEADER, SENSOR_ERROR,
        ])
        self.assertEqual(count, 2)
        self.assertEqual(rows[0], ["received_at_utc", *reader.COLUMNS])
        self.assertEqual(rows[1][1:], SAMPLE.decode().strip().split(","))
        self.assertEqual(rows[2][1:], SENSOR_ERROR.decode().strip().split(","))
        self.assertEqual(rows[2][9], "")  # A missing temperature stays empty.
        self.assertEqual(datetime.fromisoformat(rows[1][0]).utcoffset().total_seconds(), 0)

    def test_read_lines_honours_stop_predicate_between_timeouts(self):
        reads = []

        class IdleStream:
            in_waiting = 0

            def read(self, size):
                reads.append(size)
                return b""

        checks = {"count": 0}

        def should_stop():
            checks["count"] += 1
            return checks["count"] > 3

        self.assertEqual(list(reader.read_lines(IdleStream(), should_stop)), [])
        self.assertEqual(len(reads), 3)

    def test_join_without_header_and_discard_overlong_noise(self):
        count, rows = self.capture([b"x" * 2048, b"123\n", SAMPLE])
        self.assertEqual(count, 1)
        self.assertEqual(rows[1][1], "10000")

    def test_interrupt_drops_unfinished_line(self):
        count, rows = self.capture([SAMPLE[:-2]])
        self.assertEqual(count, 0)
        self.assertEqual(len(rows), 1)

    def test_invalid_samples(self):
        base = SAMPLE.decode().strip().split(",")
        for index, value in ((0, "-1"), (0, str(2**64)), (2, "2"),
                             (4, "7"), (4, "-1"), (5, "3"), (8, "nan"),
                             (8, "inf"), (8, "-1"), (8, "1024")):
            with self.subTest(index=index, value=value):
                fields = base.copy()
                fields[index] = value
                with self.assertRaises(ValueError):
                    reader.parse_row(",".join(fields).encode("ascii"))
        with self.assertRaises(ValueError):
            reader.parse_row(b"\xffbad")

    def test_fault_codes_zero_to_six_are_accepted(self):
        base = SAMPLE.decode().strip().split(",")
        for code in range(7):
            with self.subTest(code=code):
                fields = base.copy()
                fields[4] = str(code)
                row = reader.parse_row(",".join(fields).encode("ascii"))
                self.assertEqual(row[4], str(code))

    def test_fault_5_and_6_reach_csv(self):
        base = SAMPLE.decode().strip().split(",")
        chunks = []
        for code in (5, 6):
            fields = base.copy()
            fields[4] = str(code)
            chunks.append((",".join(fields) + "\r\n").encode("ascii"))
        count, rows = self.capture([HEADER, *chunks])
        self.assertEqual(count, 2)
        self.assertEqual(rows[1][5], "5")
        self.assertEqual(rows[2][5], "6")

    def test_auto_port_selection(self):
        dap = SimpleNamespace(device="/dev/ttyACM0", description="DAPLink CMSIS-DAP",
                              vid=0x0D28, pid=0x0204)
        usb = SimpleNamespace(device="/dev/ttyUSB0", description="USB UART", vid=1, pid=2)
        self.assertEqual(reader.select_port([usb, dap]), dap.device)
        self.assertEqual(reader.select_port([usb]), usb.device)
        for ports in ([], [usb, usb], [dap, dap]):
            with self.subTest(ports=ports), self.assertRaises(ValueError):
                reader.select_port(ports)


@unittest.skipUnless(os.name == "posix", "PTY integration requires POSIX")
class SerialIntegrationTests(unittest.TestCase):
    def wait_for_rows(self, path, expected, process):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists():
                with path.open(newline="", encoding="utf-8") as saved:
                    rows = list(csv.reader(saved))
                if len(rows) >= expected:
                    return rows
            if process.poll() is not None:
                self.fail(f"Reader exited: {process.communicate()[1]}")
            time.sleep(0.02)
        self.fail("Timed out waiting for flushed CSV rows")

    def test_serial_to_csv_and_ctrl_c(self):
        import pty

        master, slave = pty.openpty()
        try:
            with tempfile.TemporaryDirectory(prefix="heating-reader-test-") as directory:
                path = Path(directory) / "capture.csv"
                process = subprocess.Popen(
                    [sys.executable, str(SCRIPT), "--port", os.ttyname(slave),
                     "--output", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    self.wait_for_rows(path, 1, process)
                    os.write(master, HEADER + SAMPLE[:25])
                    time.sleep(1.1)  # A real pyserial timeout halfway through a row.
                    os.write(master, SAMPLE[25:])
                    self.wait_for_rows(path, 2, process)
                    os.write(master, HEADER + SENSOR_ERROR)
                    rows = self.wait_for_rows(path, 3, process)
                    process.send_signal(signal.SIGINT)
                    _, error = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 0, error)
                    self.assertEqual(len(rows), 3)
                    self.assertEqual(rows[2][1:], SENSOR_ERROR.decode().strip().split(","))
                    self.assertIn("Записано отсчётов: 2", error)

                    original = path.read_bytes()
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), "--port", os.ttyname(slave),
                         "--output", str(path)], capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(path.read_bytes(), original)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)
        finally:
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main()
