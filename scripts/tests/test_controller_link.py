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

import controller_link as link
import read_telemetry as reader


def model_profile():
    return {"version": 1, "channels": [{"channel": 1, "target_c": 100, "lead_s": 0}],
            "calibration": {"requested_min_c": 100, "requested_max_c": 250},
            "thermal_model": {"kind": "heater_disk_convection_radiation_v1", "channel": 1,
                              "disk_capacity_j_k": 402.3, "input_power_w": 1000,
                              "reference_ambient_c": 27,
                              "parameters": {"heater_capacity_j_k": 379.737,
                                             "contact_w_k": 1.162525, "heater_loss_w_k": .312127,
                                             "disk_convection_w_k": .01,
                                             "disk_radiation_w_k4": 2.869865e-9}}}


class Controller:
    def __init__(self):
        self.values = [1, 10, 100, 0, 0, 20, 120, 0, 1, 1]
        self.received = bytearray()
        self.busy = False
        self.ignore_set = False
        self.bad_crc_only = False
        self.models = [[0] * 12 for _ in range(2)]
        self.periods = [2, 2]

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
        elif operation == "GET2":
            values = [*self.values[:4], self.periods[0], *self.values[4:8], self.periods[1], *self.values[8:]]
            reply = f"HT1 CONFIG2 {request_id} " + " ".join(map(str, values))
        elif operation == "MGET":
            channel = int(parts[3])
            reply = f"HT1 MODEL {request_id} {channel} " + " ".join(map(str, self.models[channel-1]))
        elif self.busy:
            reply = f"HT1 ERR {request_id} BUSY"
        else:
            if not self.ignore_set:
                values = [int(value) for value in parts[3:]]
                if operation in ("MSET", "MSET2"):
                    self.models[values[0]-1] = values[1:13]
                    values = values[13:]
                if operation in ("MSET2", "SET2"):
                    self.periods = [values[4], values[9]]
                    values = [*values[:4], *values[5:9], *values[10:]]
                self.values = values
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

    def test_bundle_crc_golden_and_id_is_pc_only(self):
        profile = {
            "version": 1,
            "channels": [
                {"channel": 1, "enabled": False, "minutes": 10, "target_c": 100,
                 "lead_s": 0, "pwm_period_s": 2},
                {"channel": 2, "enabled": False, "minutes": 10, "target_c": 100,
                 "lead_s": 0, "pwm_period_s": 2},
            ],
            "sound": True,
            "data_output": False,
            "programs": [],
        }
        self.assertEqual(link.bundle_crc(profile), 964036268)
        with_id = copy.deepcopy(profile)
        with_id["programs"] = [{
            "id": "b1656e20-c823-4a4e-9a4c-81c532af7a40",
            "name": "Photores80", "channel": 1, "pwm_period_s": 2,
            "steps": [{"target_c": 80, "hold_min": 0}],
        }]
        without_id = copy.deepcopy(with_id)
        without_id["programs"][0].pop("id")
        self.assertEqual(link.bundle_crc(with_id), link.bundle_crc(without_id))
        self.assertNotIn("id", link.wire_programs(with_id["programs"])[0])
        self.assertEqual(link.normalize_programs(with_id["programs"])[0]["id"],
                         "b1656e20-c823-4a4e-9a4c-81c532af7a40")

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

    def test_model_upload_is_complete_and_readable(self):
        controller = Controller()
        original = controller.values.copy()
        profile = model_profile()
        channel, encoded = link.encode_model(profile)
        result = link.upload_profile(controller, profile)
        self.assertEqual(controller.models[0], encoded)
        self.assertEqual(controller.values[4:], original[4:])
        self.assertEqual(controller.values[2:4], [100, 0])
        self.assertEqual(link.encode_model(result), (channel, encoded))
        self.assertEqual(link.read_profile(controller)["thermal_model"], result["thermal_model"])
        self.assertTrue(result["thermal_model"]["control_enabled"])

    def test_model_capability_and_validation_precede_writes(self):
        controller = Controller()
        before = controller.values.copy()
        with patch.object(link, "get_model", side_effect=TimeoutError("old firmware")):
            with self.assertRaises(TimeoutError):
                link.upload_profile(controller, model_profile())
        self.assertEqual(controller.values, before)
        for field, value in (("input_power_w", float("nan")), ("reference_ambient_c", -100)):
            profile = model_profile()
            profile["thermal_model"][field] = value
            with patch.object(link, "get_model") as get:
                with self.assertRaises(ValueError): link.upload_profile(controller, profile)
                get.assert_not_called()
        controller.busy = True
        with self.assertRaisesRegex(RuntimeError, "останови нагрев"):
            link.upload_profile(controller, model_profile())
        self.assertEqual(controller.values, before)
        self.assertFalse(any(controller.models[0]))

    def test_probe_checks_get_and_mget_without_writing_settings(self):
        controller = Controller()
        before = controller.values.copy()
        result = link.probe_link(controller, timeout=0.01)
        self.assertTrue(result["get_ok"])
        self.assertTrue(result["mget_ok"])
        self.assertGreater(result["received_bytes"], 0)
        self.assertEqual(controller.values, before)
        self.assertFalse(any(controller.models[0]))

        class Legacy(Controller):
            def write(self, message):
                if b" MGET " in message:
                    return len(message)
                return super().write(message)

        legacy = Legacy()
        before = legacy.values.copy()
        result = link.probe_link(legacy, timeout=0.01)
        self.assertTrue(result["get_ok"])
        self.assertFalse(result["mget_ok"])
        self.assertIn("прошивку", result["message"])
        self.assertEqual(legacy.values, before)

        class TelemetryOnly(Controller):
            def write(self, message):
                self.received.extend(b"1000,0,0,1,0,0,1,100,27.00,0,0,0,100,,0,0\r\n")
                return len(message)

        result = link.probe_link(TelemetryOnly(), timeout=0.01)
        self.assertFalse(result["get_ok"])
        self.assertFalse(result["mget_ok"])
        self.assertEqual(result["telemetry_rows"], 2)
        self.assertIn("TX адаптера", result["message"])

    def test_pwm_period_validation_and_round_trip(self):
        controller = Controller()
        for bad in (0, 11, True, 1.5):
            with self.subTest(bad=bad), patch.object(link, "get_config") as get:
                with self.assertRaises(ValueError):
                    link.upload_profile(controller, {"version":1,"channels":[{"channel":1,"pwm_period_s":bad}]})
                get.assert_not_called()
        profile = model_profile()
        profile["channels"][0]["pwm_period_s"] = 3
        result = link.upload_profile(controller, profile)
        self.assertEqual(result["channels"][0]["pwm_period_s"], 3)
        self.assertEqual(result["channels"][1]["pwm_period_s"], 2)
        self.assertEqual(link.read_profile(controller), result)

    def test_drying_setpoints_and_model_range(self):
        controller = Controller()
        for target in (50, 80, 250):
            config = link.upload_profile(controller, {
                "version": 1, "channels": [{"channel": 1, "target_c": target}],
            })
            self.assertEqual(config["channels"][0]["target_c"], target)
        with patch.object(link, "get_config") as get:
            with self.assertRaises(ValueError):
                link.upload_profile(controller, {
                    "version": 1, "channels": [{"channel": 1, "target_c": 49}],
                })
            get.assert_not_called()
        profile = model_profile()
        profile["thermal_model"]["control_min_c"] = 50
        profile["channels"][0]["target_c"] = 80
        config = link.upload_profile(controller, profile)
        self.assertEqual(config["thermal_model"]["control_min_c"], 50)
        self.assertEqual(config["channels"][0]["target_c"], 80)
        profile["thermal_model"]["control_min_c"] = 49
        with patch.object(link, "get_config") as get:
            with self.assertRaises(ValueError):
                link.upload_profile(controller, profile)
            get.assert_not_called()


class DiagStream:
    """CRC-valid DIAG reply for the public client parser."""

    def __init__(self, channel, values):
        self.channel = channel
        self.values = values
        self.pending = bytearray()

    @property
    def in_waiting(self):
        return len(self.pending)

    def write(self, message):
        payload, _checksum = message.strip().rsplit(b" ", 1)
        request_id = payload.decode().split()[2]
        reply = (f"HT1 DIAG {request_id} {self.channel} "
                 + " ".join(map(str, self.values)))
        self.pending.extend(link.frame(reply))
        return len(message)

    def flush(self):
        pass

    def read(self, size):
        chunk = bytes(self.pending[:size])
        del self.pending[:size]
        return chunk


class ControlSemanticsTests(unittest.TestCase):
    state = {"revision": 1, "active_hash": 0, "saved_hash": 0, "dirty": 0,
             "ram": 0, "token": 0, "received_mask": 0}
    caps = {"protocol": 5, "schema": 5, "features": 255}

    def test_stop_is_sent_before_any_read(self):
        calls = []

        def exchange(stream, operation, values=(), timeout=5, **kwargs):
            calls.append(operation)
            return None

        with patch.object(link, "exchange", side_effect=exchange), \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 0, "lcd_ok": 1}), \
                patch.object(link, "info", side_effect=AssertionError("INFO must not run")):
            result = link.stop_session(object(), caps=self.caps)
        self.assertEqual(calls, ["STOP"])
        self.assertTrue(result["ack"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["running"], 0)

    def test_stop_ack_lost_but_status_proves_off(self):
        with patch.object(link, "exchange", side_effect=TimeoutError("ACK lost")), \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 0, "lcd_ok": 1}):
            result = link.stop_session(object(), caps=self.caps)
        self.assertFalse(result["ack"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["running"], 0)

    def test_stop_status_lost_is_not_proof_of_shutdown(self):
        with patch.object(link, "exchange", return_value=None), \
                patch.object(link, "status", side_effect=TimeoutError("STATUS lost")):
            result = link.stop_session(object(), caps=self.caps)
        self.assertTrue(result["ack"])
        self.assertFalse(result["verified"])
        self.assertIsNone(result["running"])

    def test_stop_works_with_fault_and_bad_lcd(self):
        with patch.object(link, "exchange", return_value=None) as exchange, \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 1, "lcd_ok": 0}):
            result = link.stop_session(object(), caps=self.caps)
        exchange.assert_called_once()
        self.assertEqual(exchange.call_args.args[1], "STOP")
        self.assertEqual(result["fault"], 1)
        self.assertFalse(result["lcd_ok"])

    def test_diag_parses_channel_and_quarters(self):
        values = [320, -1, -1, -1, 0, 320, 0, 1, 1, 0, 12345]
        reading = link.diag(DiagStream(2, values), 2, timeout=0.2)
        self.assertEqual(reading["channel"], 2)
        self.assertEqual(reading["raw_q"], 320)
        self.assertEqual(reading["raw_c"], 80.0)
        self.assertEqual(reading["target_c"], 80.0)
        self.assertTrue(reading["model_enabled"])
        with self.assertRaises(ValueError):
            link.diag(DiagStream(1, values), 2, timeout=0.2)

    def test_lost_final_ack_is_reconciled_and_cabort_is_not_rollback(self):
        profile = model_profile()
        programs = link.wire_programs(profile.get("programs", []))
        expected = link.bundle_crc(profile)
        filled = {"revision": 2, "active_hash": expected, "saved_hash": expected,
                  "dirty": 0, "ram": 0, "token": 0, "received_mask": 0}
        states = [dict(self.state), dict(filled), dict(filled)]
        operations = []
        token = {}

        def exchange(stream, operation, values=(), timeout=5, **kwargs):
            operations.append(operation)
            if operation == "CBEGIN":
                token["value"] = values[0]
                return None
            if operation == "CCHECK":
                return token["value"], expected, (1 << (3 + len(programs))) - 1
            if operation in ("CAPPLY", "CCOMMIT"):
                raise TimeoutError("final ACK lost")
            return None

        with patch.object(link, "exchange", side_effect=exchange), \
                patch.object(link, "config_state", side_effect=states), \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 0, "lcd_ok": 1}), \
                patch.object(link, "read_programs", return_value={
                    "programs": programs, "selected_program": 0}):
            result = link.upload_bundle(object(), profile, mode="save", caps=self.caps)
        self.assertTrue(result["reconciled"])
        self.assertFalse(result["ack"])
        self.assertEqual(result["state"]["saved_hash"], expected)
        self.assertNotIn("CABORT", operations)

    def test_unconfirmed_final_state_is_unknown_not_rollback(self):
        profile = model_profile()
        programs = link.wire_programs(profile.get("programs", []))
        expected = link.bundle_crc(profile)
        operations = []
        token = {}

        def exchange(stream, operation, values=(), timeout=5, **kwargs):
            operations.append(operation)
            if operation == "CBEGIN":
                token["value"] = values[0]
                return None
            if operation == "CCHECK":
                return token["value"], expected, (1 << (3 + len(programs))) - 1
            if operation in ("CAPPLY", "CCOMMIT"):
                raise TimeoutError("final ACK lost")
            return None

        with patch.object(link, "exchange", side_effect=exchange), \
                patch.object(link, "config_state", side_effect=[dict(self.state),
                                                                 dict(self.state)]), \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 0, "lcd_ok": 1}):
            with self.assertRaises(link.LinkResultUnknown):
                link.upload_bundle(object(), profile, mode="save", caps=self.caps)
        self.assertNotIn("CABORT", operations)

    def test_interrupted_upload_does_not_delay_stop_with_cabort(self):
        profile = model_profile()
        operations = []

        class Interrupted:
            interrupted = True

        def exchange(stream, operation, values=(), timeout=5, **kwargs):
            operations.append(operation)
            raise RuntimeError("STOP interrupted the upload")

        with patch.object(link, "exchange", side_effect=exchange), \
                patch.object(link, "config_state", return_value=dict(self.state)), \
                patch.object(link, "status", return_value={
                    "running": 0, "fault": 0, "lcd_ok": 1}):
            with self.assertRaises(RuntimeError):
                link.upload_bundle(Interrupted(), profile, mode="apply", caps=self.caps)
        self.assertEqual(operations, ["CBEGIN"])
        self.assertNotIn("CABORT", operations)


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
                    fitted = model_profile()
                    config = link.upload_profile(bridge, fitted)
                    self.assertTrue(config["thermal_model"]["control_enabled"])
                    self.assertEqual(link.encode_model(config), link.encode_model(fitted))
                    self.assertFalse(config["channels"][0]["enabled"])
                    self.assertEqual(link.read_profile(bridge)["thermal_model"], config["thermal_model"])
                    fitted["channels"][0]["pwm_period_s"] = 3
                    config = link.upload_profile(bridge, fitted)
                    self.assertEqual(config["channels"][0]["pwm_period_s"], 3)
                    self.assertEqual(link.read_profile(bridge), config)
                    # Low drying targets must reach the real MCU parser with the
                    # expanded model range; changing the GUI alone is insufficient.
                    fitted["thermal_model"]["control_min_c"] = 50
                    for target in (80, 50):
                        fitted["channels"][0]["target_c"] = target
                        config = link.upload_profile(bridge, fitted)
                        self.assertEqual(config["channels"][0]["target_c"], target)
                        self.assertEqual(config["thermal_model"]["control_min_c"], 50)
                        self.assertEqual(link.read_profile(bridge), config)
                    with self.assertRaisesRegex(RuntimeError, "диапазона"):
                        link.exchange(bridge, "SET", [0, 10, 49, 0, 0, 10, 100, 0, 1, 0])
                    self.assertEqual(link.read_profile(bridge), config)
                    # The complete named bank is transferred and verified using
                    # real firmware commands, including a four-step program.
                    programs = [
                        {"name": "Photores80", "channel": 1, "pwm_period_s": 2,
                         "steps": [{"target_c": 80, "hold_min": 0}]},
                        {"name": "Metall160", "channel": 1, "pwm_period_s": 2,
                         "steps": [{"target_c": 60, "hold_min": 15},
                                   {"target_c": 160, "hold_min": 15}]},
                        {"name": "FourSteps", "channel": 1, "pwm_period_s": 3,
                         "steps": [{"target_c": t, "hold_min": 1} for t in (50, 80, 160, 240)]},
                    ]
                    fitted["programs"] = programs
                    config = link.upload_profile(bridge, fitted)
                    self.assertEqual(config["programs"], link.wire_programs(programs))
                    self.assertEqual(config["selected_program"], 0)
                    self.assertEqual(link.read_profile(bridge, include_programs=True), config)
                    # Incomplete atomic staging leaves the active library intact.
                    revision = link.config_state(bridge)["revision"]
                    link.exchange(bridge, "CBEGIN", [555, 5, 2, revision])
                    link.exchange(bridge, "CPROG", [555, 1, "Partial", 1, 2, 1, 15, 300, 8])
                    link.exchange(bridge, "CSTEP", [555, 1, 1, 80, 0, 100, 0, 20, 300])
                    with self.assertRaisesRegex(RuntimeError, "не все"):
                        link.exchange(bridge, "CCHECK", [555])
                    link.exchange(bridge, "CABORT", [555])
                    self.assertEqual(link.read_programs(bridge)["programs"], link.wire_programs(programs))
                    fitted.pop("programs")
                    # A second channel model must preserve the first channel model.
                    second = copy.deepcopy(fitted)
                    second["thermal_model"]["channel"] = 2
                    second["channels"] = [{"channel": 2, "target_c": 150}]
                    link.upload_profile(bridge, second)
                    self.assertEqual(link.read_profile(bridge)["thermal_model"], config["thermal_model"])
                    self.assertEqual(link.read_profile(bridge, 2)["thermal_model"]["channel"], 2)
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
