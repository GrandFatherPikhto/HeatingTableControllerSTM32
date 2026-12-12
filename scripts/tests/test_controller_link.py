import copy
import csv
import io
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import controller_link as link
from scripts import read_telemetry as reader


class Controller:
    def __init__(self):
        self.values = [1, 10, 100, 0, 0, 20, 120, 0, 1, 1]
        self.received = bytearray()
        self.busy = False
        self.ignore_set = False
        self.bad_crc_only = False

    @property
    def in_waiting(self):
        return len(self.received)

    def write(self, message):
        payload, checksum = message.strip().rsplit(b" ", 1)
        assert int(checksum) == link.crc16(payload)
        parts = payload.decode().split()
        operation, request_id = parts[1:3]
        if operation == "GET":
            reply = f"HT1 CONFIG {request_id} " + " ".join(map(str, self.values))
        elif self.busy:
            reply = f"HT1 ERR {request_id} BUSY"
        else:
            if not self.ignore_set:
                self.values = [int(value) for value in parts[3:]]
            reply = f"HT1 OK {request_id}"
        self.received.extend(b"123,456,telemetry\r\nHT1 OK 0 0\r\n")
        self.received.extend(reply.encode() + f" {link.crc16(reply.encode()) ^ 1}\r\n".encode())
        if not self.bad_crc_only:
            self.received.extend(link.frame(reply))
        return len(message)

    def flush(self):
        pass

    def read(self, size):
        chunk = bytes(self.received[:size])
        del self.received[:size]
        return chunk


class ProfileTests(unittest.TestCase):
    def test_crc_golden_vector(self):
        self.assertEqual(link.crc16(b"123456789"), 0x4B37)

    def test_partial_upload_preserves_existing_settings(self):
        controller = Controller()
        before = controller.values.copy()
        config = link.upload_profile(controller, {
            "version": 1, "oven": {"id": "plate-01", "name": "Печь 1"},
            "channels": [{"channel": 1, "lead_s": 97,
                          "hardware": {"disk_mass_kg": 0.447, "heater_resistance_ohm": 50.8}}],
        })
        before[3] = 97
        self.assertEqual(controller.values, before)
        self.assertEqual(config["channels"][0]["lead_s"], 97)
        self.assertEqual(config["channels"][1]["minutes"], 20)

    def test_busy_and_readback_failure(self):
        controller = Controller()
        profile = {"version": 1, "channels": [{"channel": 1, "lead_s": 50}]}
        controller.busy = True
        with self.assertRaisesRegex(RuntimeError, "останови нагрев"):
            link.upload_profile(controller, profile)
        self.assertEqual(controller.values[3], 0)
        controller.busy = False
        controller.ignore_set = True
        with self.assertRaisesRegex(RuntimeError, "отличаются"):
            link.upload_profile(controller, profile)

    def test_invalid_profile_never_sends_commands(self):
        invalid = [
            {"version": 1, "channels": [{"channel": 1, "lead_s": 121}]},
            {"version": 1, "channels": [{"channel": 1, "target_c": 251}]},
            {"version": 1, "channels": [], "thermal_model": {"kind": "model"}},
            {"version": 1, "channels": [{"channel": 1, "enabled": 1}]},
            {"version": 1, "channels": [{"channel": 1, "minutes": True}]},
            {"version": 1, "channels": [{"channel": 1, "sound": True}]},
            {"version": 1, "channels": [{"channel": 1}, {"channel": 1}]},
            {"version": 1, "channels": [], "analysis": {"complete": False}},
            {"version": 2, "channels": []},
        ]
        for profile in invalid:
            with self.subTest(profile=profile), patch.object(link, "get_config") as get:
                with self.assertRaises(ValueError):
                    link.upload_profile(Controller(), profile)
                get.assert_not_called()

    def test_timeout_and_invalid_reply_crc(self):
        controller = Controller()
        controller.bad_crc_only = True
        with self.assertRaises(TimeoutError):
            link.exchange(controller, "GET", timeout=0.01)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "Requires Linux and cc")
class FirmwareProtocolTests(unittest.TestCase):
    def test_python_upload_to_real_firmware_parser(self):
        host = Path(reader.__file__).resolve().parents[1] / "firmware/tests/host"
        with tempfile.TemporaryDirectory(prefix="heating-protocol-") as directory:
            binary = Path(directory) / "controller"
            subprocess.run([
                "cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                "-Wno-int-to-pointer-cast", "-Wno-array-parameter", "-I", str(host),
                str(host / "test_controller.c"), "-o", str(binary),
            ], check=True)
            with subprocess.Popen([str(binary), "--uart"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                class Bridge:
                    in_waiting = 0

                    def write(self, data):
                        return process.stdin.write(data)

                    def flush(self):
                        process.stdin.flush()

                    def read(self, size):
                        if process.poll() is not None:
                            raise RuntimeError(process.stderr.read().decode())
                        ready, _, _ = select.select([process.stdout], [], [], 0.1)
                        return os.read(process.stdout.fileno(), size) if ready else b""

                try:
                    bridge = Bridge()
                    before = link.get_config(bridge)
                    config = link.upload_profile(bridge, {
                        "version": 1, "channels": [{"channel": 1, "lead_s": 97, "target_c": 120}],
                    })
                    self.assertEqual(config["channels"][0]["lead_s"], 97)
                    self.assertEqual(config["channels"][0]["target_c"], 120)
                    self.assertEqual(config["channels"][1], before["channels"][1])
                    self.assertFalse(config["channels"][0]["enabled"])
                finally:
                    process.terminate()
                    process.wait(timeout=5)


def make_trace(duration):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(reader.COLUMNS)
    for tick in range(int(duration * 4) + 1):
        seconds = tick / 4
        temp = 60 + 2 * seconds if seconds < 30 else 120 - 0.5 * (seconds - 30)
        writer.writerow((10000 + tick * 250, tick * 250, 1, 1, 0, 0,
                         1, 100, f"{temp:.2f}", int(seconds < 20), 0,
                         0, 100, "", 0, 0))
    return output.getvalue()


class AnalysisTests(unittest.TestCase):
    def analyze(self, duration):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.csv"
            path.write_text(make_trace(duration), encoding="utf-8")
            return reader.analyze_file(path)

    def test_cutoff_rise_delay_and_completed_peak(self):
        events = self.analyze(65)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["cutoff_c"], 100)
        self.assertEqual(event["observed_peak_c"], 120)
        self.assertEqual(event["seconds_to_observed_peak"], 10)
        self.assertTrue(event["peak_confirmed"])
        profile = link.profile_from_analysis(events, Path("trace.csv"))
        self.assertTrue(profile["analysis"]["complete"])
        self.assertEqual(profile["channels"], [{"channel": 1, "lead_s": 10}])
        link.validate_profile(profile)

    def test_incomplete_trace_and_manual_stop_cannot_calibrate(self):
        events = self.analyze(25)
        self.assertFalse(events[0]["peak_confirmed"])
        profile = link.profile_from_analysis(events, Path("trace.csv"))
        self.assertFalse(profile["analysis"]["complete"])
        complete_events = self.analyze(65)
        changed = copy.deepcopy(complete_events)
        changed[0]["thermostat_cutoff"] = False
        self.assertFalse(link.profile_from_analysis(changed, Path("trace.csv"))["analysis"]["complete"])


if __name__ == "__main__":
    unittest.main()
