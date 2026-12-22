"""Named programs: file validation, GUI passthrough and comment preservation."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import controller_link as link
from gui.config import OvenConfig
from profile_io import load_profile, save_profile


def program():
    return {"name": "Metall160", "channel": 1, "pwm_period_s": 2,
            "steps": [link.normalize_step({"target_c": 60, "hold_min": 15}),
                      link.normalize_step({"target_c": 160, "hold_min": 15})]}


class ProgramTests(unittest.TestCase):
    def test_four_steps_and_infinite_last_stage(self):
        p = program()
        p["steps"] = [link.normalize_step({"target_c": t, "hold_min": 15}) for t in (50, 80, 160, 240)]
        p["steps"][-1]["hold_min"] = 0
        self.assertEqual(link.normalize_programs([p]), [p])
        p["steps"].append({"target_c": 80, "hold_min": 1})
        with self.assertRaises(ValueError):
            link.normalize_programs([p])

    def test_bad_program_never_touches_uart(self):
        bad = []
        for name in ("", "Сушка80", "has space", "TooLongName123", "line\nbreak"):
            p = program(); p["name"] = name; bad.append([p])
        for key, value in (("channel", 0), ("channel", True), ("pwm_period_s", 0)):
            p = program(); p[key] = value; bad.append([p])
        for key, value in (("target_c", 49), ("target_c", 251), ("hold_min", 0),
                           ("trip_c", 60), ("trip_c", 301), ("trip_c", True), ("hold_min", -1), ("hold_min", True), ("hold_min", 1.5)):
            p = program(); p["steps"][0][key] = value; bad.append([p])
        bad.extend(([program(), program()], [program()] * 9))
        for programs in bad:
            with self.subTest(programs=programs), patch.object(link, "exchange") as exchange:
                with self.assertRaises(ValueError):
                    link.upload_profile(None, {"version": 1, "programs": programs})
                exchange.assert_not_called()

    def test_step_reply_contains_trip_temperature(self):
        reply = "HT1 STEP 123 1 2 160 15 100 20 30 180".split()
        self.assertEqual(link.decode_reply("SGET", reply), [1, 2, 160, 15, 100, 20, 30, 180])

    def test_legacy_program_trip_migrates_into_each_stage(self):
        text = """version = 1
[[programs]]
name = "Metall160"
trip_c = 200

[[programs.steps]]
target_c = 60 # drying
hold_min = 15

[[programs.steps]]
target_c = 160
hold_min = 15
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "programs.toml"
            path.write_text(text, encoding="utf-8")
            config = OvenConfig.load(path)
            program = config.programs[0]
            self.assertEqual([step.trip_c for step in program.steps], [200, 200])
            program.steps[0].trip_c = 90
            config.save()
            stored = load_profile(path)["programs"][0]
            self.assertNotIn("trip_c", stored)
            self.assertEqual([step["trip_c"] for step in stored["steps"]], [90, 200])
            self.assertIn("# drying", path.read_text(encoding="utf-8"))
            self.assertEqual(link.bundle_crc(config.upload_profile()),
                             link.bundle_crc(OvenConfig.load(path).upload_profile()))

    def test_program_capability_precedes_settings_writes(self):
        with patch.object(link, "exchange", side_effect=TimeoutError("no programs")) as exchange:
            with self.assertRaises(TimeoutError):
                link.upload_profile(None, load_profile(Path(__file__).resolve().parent / "fixtures/programs-v3.toml"))
            self.assertEqual(exchange.call_args.args[1], "INFO")
            self.assertEqual(exchange.call_count, 1)

    def test_gui_library_and_round_trip_keep_comments(self):
        text = '''version = 1
[[programs]]
name = "Metall160" # Latin LCD name
channel = 1
pwm_period_s = 2
[[programs.steps]]
target_c = 60 # Drying
hold_min = 15
[[programs.steps]]
target_c = 160 # Second stage
hold_min = 15
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "programs.toml"
            source.write_text(text)
            config = OvenConfig.load(source)
            self.assertEqual(config.upload_profile()["programs"], [program()])
            updated = copy.deepcopy(config.profile())
            updated["programs"][0]["steps"][0]["hold_min"] = 20
            save_profile(source, updated, overwrite=True)
            result = source.read_text()
            for comment in ("# Latin LCD name", "# Drying", "# Second stage"):
                self.assertIn(comment, result)
            self.assertEqual(load_profile(source)["programs"][0]["steps"][0]["hold_min"], 20)

    def test_program_id_is_pc_only_uuid_and_unique(self):
        program_id = "b1656e20-c823-4a4e-9a4c-81c532af7a40"
        item = program()
        item["id"] = program_id
        self.assertEqual(link.normalize_programs([item])[0]["id"], program_id)
        self.assertNotIn("id", link.wire_programs([item])[0])
        self.assertEqual(link.normalize_programs([item], keep_id=False)[0], program())
        duplicate = [item, {**copy.deepcopy(item), "name": "Copy"}]
        with self.assertRaises(ValueError):
            link.normalize_programs(duplicate)
        for bad in ("B1656E20-C823-4A4E-9A4C-81C532AF7A40", "not-uuid", "", 123):
            changed = copy.deepcopy(item)
            changed["id"] = bad
            with self.subTest(program_id=bad), self.assertRaises(ValueError):
                link.normalize_programs([changed])

    def test_gui_generates_ids_on_load_and_saves_them_with_comments(self):
        text = '''version = 1
[[programs]]
name = "Metall160" # Latin LCD name
channel = 1
pwm_period_s = 2
[[programs.steps]]
target_c = 60 # Drying
hold_min = 15
[[programs.steps]]
target_c = 160 # Second stage
hold_min = 15
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "programs.toml"
            path.write_text(text)
            config = OvenConfig.load(path)
            first = config.programs[0]
            self.assertRegex(first.id, link.PROGRAM_ID.pattern)
            self.assertEqual(path.read_text(), text, "ids stay in memory until save")
            first.name = "Metall170"
            first.steps[0].hold_min = 20
            copied = first.copy("MetallCopy")
            self.assertNotEqual(copied.id, first.id)
            config.programs.append(copied)
            config.save()
            saved = path.read_text()
            for comment in ("# Latin LCD name", "# Drying", "# Second stage"):
                self.assertIn(comment, saved)
            self.assertIn(f'id = "{first.id}"', saved)
            self.assertIn(f'id = "{copied.id}"', saved)
            self.assertIn('name = "Metall170"', saved)
            reloaded = OvenConfig.load(path)
            self.assertEqual([program.id for program in reloaded.programs],
                             [first.id, copied.id])
            self.assertEqual(reloaded.programs[0].steps[0].hold_min, 20)

    def test_ready_library_uses_existing_model_without_claiming_validation(self):
        profile = load_profile(Path(__file__).resolve().parent / "fixtures/programs-v3.toml")
        link.validate_profile(profile)
        self.assertEqual([p["name"] for p in profile["programs"]],
                         ["Photores80", "Heat100", "Sold240", "Metall160"])
        self.assertFalse(profile["thermal_model"]["independent_validation_passed"])
        self.assertEqual([s["target_c"] for s in profile["programs"][-1]["steps"]], [60, 160])


if __name__ == "__main__":
    unittest.main()
