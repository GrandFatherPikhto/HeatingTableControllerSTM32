import contextlib
import copy
import io
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import controller_link as link
import upload_profile as uploader


PROFILE = Path(__file__).resolve().parents[1] / "profiles/aluminium-disk-447g-programs.toml"


def readback_for(profile):
    channels, sound, data = link.configuration_values(profile)
    models = {
        channel: link.decode_model(channel, values) if any(values) else None
        for channel, values in link.wire_models(profile).items()
    }
    fingerprint = link.bundle_crc(profile)
    return {
        "version": 1,
        "channels": [{"channel": channel, **item, "enabled": bool(item["enabled"])}
                     for channel, item in enumerate(channels, 1)],
        "sound": bool(sound),
        "data_output": bool(data),
        "programs": link.wire_programs(profile.get("programs", [])),
        "models": models,
        "state": {"active_hash": fingerprint, "saved_hash": fingerprint},
    }


class FullProfileUploaderTests(unittest.TestCase):
    def test_cli_uses_atomic_save_and_checks_complete_readback(self):
        profile = uploader.load_configuration(PROFILE)
        verified = readback_for(profile)
        result = {"hash": link.bundle_crc(profile), "caps": {"protocol": 3}}
        stream = MagicMock()
        stream.__enter__.return_value = stream
        with patch("serial.Serial", return_value=stream) as serial_port, \
                patch.object(link, "upload_bundle", return_value=result) as save, \
                patch.object(link, "read_bundle", return_value=verified) as read, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(uploader.main([str(PROFILE), "--port", "COM7"]), 0)
        serial_port.assert_called_once_with(
            "COM7", 115200, timeout=0.2, write_timeout=1, exclusive=True,
            xonxoff=False, rtscts=False, dsrdtr=False)
        save.assert_called_once_with(stream, profile, mode="save")
        read.assert_called_once_with(stream, caps=result["caps"])
        self.assertIn("CRC32", output.getvalue())
        self.assertIn("Photo_80", output.getvalue())

    def test_partial_profile_rejected_before_opening_serial_port(self):
        partial = PROFILE.with_name("aluminium-disk-447g-model-20261212.toml")
        with patch("serial.Serial") as serial_port, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(uploader.main([str(partial), "--port", "COM7"]), 1)
        serial_port.assert_not_called()

    def test_readback_mismatch_is_failure(self):
        profile = uploader.load_configuration(PROFILE)
        verified = readback_for(profile)
        result = {"hash": link.bundle_crc(profile), "caps": {"protocol": 3}}
        bad_readback = copy.deepcopy(verified)
        bad_readback["channels"][0]["target_c"] += 1
        with patch.object(link, "upload_bundle", return_value=result), \
                patch.object(link, "read_bundle", return_value=bad_readback):
            with self.assertRaisesRegex(RuntimeError, "не совпадает"):
                uploader.upload_configuration(object(), profile)

    def test_manual_configuration_has_empty_program_library(self):
        profile = uploader.load_configuration(PROFILE.with_name("oven-template.toml"))
        self.assertEqual(link.wire_programs(profile.get("programs", [])), [])


if __name__ == "__main__":
    unittest.main()
