import contextlib
import copy
import io
from pathlib import Path
import tempfile
import unittest

from scripts import controller_link as link
from scripts import profile_io


TEMPLATE = '''# Мой комментарий о печи
version = 1

[oven]
id = "plate-01"
name = "Плита с диском" # Не терять название

[[channels]]
channel = 2
lead_s = 20 # Второй канал

[[channels]]
channel = 1
lead_s = 97 # Упреждение первого канала

[channels.hardware]
disk_mass_kg = 0.447 # Измерено весами
heater_resistance_ohm = 50.8
material = "aluminium"
specific_heat_j_kg_k = 900.0
'''


class ProfileIOTests(unittest.TestCase):
    def test_template_updates_by_channel_and_preserves_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            template = Path(directory) / "before.toml"
            result = Path(directory) / "after.toml"
            template.write_text(TEMPLATE, encoding="utf-8")
            profile_io.save_profile(result, {
                "version": 1,
                "channels": [{"channel": 1, "lead_s": 60, "target_c": 100}],
            }, template)
            text = result.read_text(encoding="utf-8")
            for comment in ("# Мой комментарий", "# Не терять название", "# Второй канал",
                            "# Упреждение первого канала", "# Измерено весами"):
                self.assertIn(comment, text)
            loaded = profile_io.load_profile(result)
            self.assertEqual(loaded["channels"][0]["channel"], 2)
            self.assertEqual(loaded["channels"][0]["lead_s"], 20)
            self.assertEqual(loaded["channels"][1]["lead_s"], 60)
            self.assertEqual(loaded["channels"][1]["hardware"]["disk_mass_kg"], 0.447)
            link.validate_profile(loaded)
            self.assertEqual(template.read_text(encoding="utf-8"), TEMPLATE)

    def test_json_toml_round_trip_and_unknown_analysis_value(self):
        profile = {"version": 1, "channels": [{"channel": 1, "lead_s": 30}],
                   "analysis": {"complete": False, "events": [{"rate": None, "peak": 100.0}]}}
        with tempfile.TemporaryDirectory() as directory:
            json_path = Path(directory) / "profile.json"
            toml_path = Path(directory) / "profile.toml"
            profile_io.save_profile(json_path, profile)
            self.assertEqual(profile_io.load_profile(json_path), profile)
            profile_io.save_profile(toml_path, profile_io.load_profile(json_path))
            loaded = profile_io.load_profile(toml_path)
            self.assertNotIn("rate", loaded["analysis"]["events"][0])
            self.assertEqual(loaded["channels"], profile["channels"])
            with self.assertRaisesRegex(ValueError, "расчёт неполный"):
                link.validate_profile(loaded)
            with self.assertRaises(FileExistsError):
                profile_io.save_profile(toml_path, loaded)

    def test_bad_toml_and_root_and_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.toml"
            path.write_text("version = [", encoding="utf-8")
            with self.assertRaises(ValueError):
                profile_io.load_profile(path)
            path = Path(directory) / "bad.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                profile_io.load_profile(path)
            with self.assertRaises(ValueError):
                profile_io.save_profile(Path(directory) / "bad.txt", {})

    def test_overwrite_keeps_comments_of_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oven.toml"
            path.write_text(TEMPLATE, encoding="utf-8")
            profile = profile_io.load_profile(path)
            profile["channels"][1]["lead_s"] = 55
            profile["heating_points"] = [{"temperature_c": 80.0, "minutes": 15}]
            profile_io.save_profile(path, profile, overwrite=True)
            text = path.read_text(encoding="utf-8")
            for comment in ("# Мой комментарий", "# Не терять название",
                            "# Упреждение первого канала", "# Измерено весами"):
                self.assertIn(comment, text)
            loaded = profile_io.load_profile(path)
            self.assertEqual(loaded["channels"][1]["lead_s"], 55)
            self.assertEqual(loaded["heating_points"], profile["heating_points"])

    def test_hardware_validation_and_physical_estimates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "plate.toml"
            path.write_text(TEMPLATE, encoding="utf-8")
            profile = profile_io.load_profile(path)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            link.describe_profile(profile)
        self.assertIn("402.3 J/K", output.getvalue())
        self.assertIn("952.8 W", output.getvalue())
        self.assertIn("1041.3 W", output.getvalue())
        for field, bad in (("disk_mass_kg", -1), ("heater_resistance_ohm", 0),
                           ("specific_heat_j_kg_k", float("nan")), ("emissivity", 1.1)):
            changed = copy.deepcopy(profile)
            changed["channels"][1]["hardware"][field] = bad
            with self.subTest(field=field), self.assertRaises(ValueError):
                link.validate_profile(changed)


if __name__ == "__main__":
    unittest.main()
