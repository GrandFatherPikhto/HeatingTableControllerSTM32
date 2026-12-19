from datetime import datetime
import os
import tempfile
import unittest
from pathlib import Path

import controller_link as link
from gui import config as gui_config


PROFILES = Path(gui_config.__file__).resolve().parents[1] / "profiles"


class OvenConfigTests(unittest.TestCase):
    def test_default_profile_passes_shared_validation(self):
        profile = gui_config.OvenConfig.default().profile()
        link.validate_profile(profile)
        self.assertEqual([item["channel"] for item in profile["channels"]], [1, 2])
        self.assertEqual(profile["gui"]["baud"], gui_config.DEFAULT_BAUD)
        self.assertEqual(profile["gui"]["csv"], gui_config.DEFAULT_CSV_TEMPLATE)
        self.assertNotIn("port", profile["gui"])
        self.assertEqual(profile["heating_points"], [])

    def test_round_trip_keeps_passport_comments_and_points(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "oven.toml"
            path.write_text((PROFILES / "oven-template.toml").read_text(encoding="utf-8"),
                            encoding="utf-8")
            config = gui_config.OvenConfig.load(path)
            self.assertIsNone(config.port)
            self.assertEqual(config.max_temp_c, gui_config.DEFAULT_MAX_TEMP_C)
            config.name = "Плита с диском"
            config.max_temp_c = 300.0
            config.port = "/dev/ttyACM0"
            config.baud = 57600
            config.csv_output = "logs/plate-{oven}-{timestamp}.csv"
            config.channel(1).enabled = True
            config.channel(2).lead_s = 12
            config.channel(1).pwm_period_s = 5
            config.points = [gui_config.HeatingPoint(80, 15),
                             gui_config.HeatingPoint(120, 20, "выдержка")]
            config.save()

            text = path.read_text(encoding="utf-8")
            self.assertIn("Паспорт одной печи", text.splitlines()[0])
            self.assertIn("sensor_mount", text)
            self.assertIn("[[heating_points]]", text)

            reloaded = gui_config.OvenConfig.load(path)
            self.assertEqual(reloaded.name, "Плита с диском")
            self.assertEqual(reloaded.max_temp_c, 300.0)
            self.assertEqual(reloaded.port, "/dev/ttyACM0")
            self.assertEqual(reloaded.baud, 57600)
            self.assertEqual(reloaded.csv_output, "logs/plate-{oven}-{timestamp}.csv")
            self.assertTrue(reloaded.channel(1).enabled)
            self.assertEqual(reloaded.channel(2).lead_s, 12)
            self.assertEqual(reloaded.channel(1).pwm_period_s, 5)
            self.assertEqual([(point.temperature_c, point.minutes, point.label)
                              for point in reloaded.points],
                             [(80.0, 15, ""), (120.0, 20, "выдержка")])
            link.validate_profile(reloaded.profile())

    def test_validation_rejects_bad_values(self):
        def broken(**changes):
            config = gui_config.OvenConfig.default()
            for key, value in changes.items():
                setattr(config, key, value)
            return config

        for name, config in (
            ("пустое имя", broken(name="   ")),
            ("пустой ID", broken(oven_id="")),
            ("нулевой потолок", broken(max_temp_c=0)),
            ("потолок выше датчика", broken(max_temp_c=2000)),
            ("нулевая скорость", broken(baud=0)),
            ("пустой порт", broken(port="   ")),
            ("пустой CSV", broken(csv_output="   ")),
            ("CSV не .csv", broken(csv_output="logs/out.txt")),
            ("неизвестная подстановка", broken(csv_output="logs/{nope}.csv")),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                config.validate()

        config = gui_config.OvenConfig.default()
        config.points = [gui_config.HeatingPoint(100, 1000)]
        with self.assertRaises(ValueError):
            config.validate()
        config = gui_config.OvenConfig.default()
        config.points = [gui_config.HeatingPoint(0, 10)]
        with self.assertRaises(ValueError):
            config.validate()

    def test_upload_profile_contains_only_firmware_fields(self):
        config = gui_config.OvenConfig.default()
        config.extra = {
            "calibration": {"status": "not_calibrated"},
            "sound": True,
            "data_output": True,
        }
        config.points = [gui_config.HeatingPoint(100, 10)]
        upload = config.upload_profile()
        link.validate_profile(upload)
        self.assertEqual(set(upload), {"version", "channels", "sound", "data_output"})
        self.assertNotIn("heating_points", upload)
        self.assertNotIn("thermal_model", upload)
        self.assertEqual([item["channel"] for item in upload["channels"]], [1, 2])

    def test_model_is_never_silently_dropped_on_upload(self):
        config = gui_config.OvenConfig.default()
        config.extra["thermal_model"] = {"kind": "unknown_model"}
        upload = config.upload_profile()
        self.assertIn("thermal_model", upload)
        with self.assertRaisesRegex(ValueError, "Тепловую модель"):
            link.validate_profile(upload)

    def test_legacy_json_profile_loads_through_the_same_model(self):
        path = PROFILES / "inertia-04.json"
        if not path.exists():
            self.skipTest("нет legacy-профиля inertia-04.json")
        config = gui_config.OvenConfig.load(path)
        self.assertEqual(config.points, [])
        self.assertIsNone(config.port)
        self.assertIn("analysis", config.extra)
        self.assertEqual(config.profile()["analysis"]["complete"], True)

    def test_new_sections_are_checked_by_shared_rules(self):
        profile = gui_config.OvenConfig.default().profile()
        profile["heating_points"] = [{"temperature_c": 0, "minutes": 10}]
        with self.assertRaises(ValueError):
            link.validate_profile(profile)
        profile = gui_config.OvenConfig.default().profile()
        profile["heating_points"] = [{"minutes": 10}]
        with self.assertRaises(ValueError):
            link.validate_profile(profile)
        profile = gui_config.OvenConfig.default().profile()
        profile["gui"] = {"baud": -1}
        with self.assertRaises(ValueError):
            link.validate_profile(profile)
        profile = gui_config.OvenConfig.default().profile()
        profile["gui"] = {"port": "  "}
        with self.assertRaises(ValueError):
            link.validate_profile(profile)
        for bad_csv in ("logs/out.txt", "logs/{nope}.csv", ""):
            profile = gui_config.OvenConfig.default().profile()
            profile["gui"] = {"csv": bad_csv}
            with self.subTest(csv=bad_csv), self.assertRaises(ValueError):
                link.validate_profile(profile)
        profile = gui_config.OvenConfig.default().profile()
        profile["oven"]["max_temp_c"] = 0
        with self.assertRaises(ValueError):
            link.validate_profile(profile)

    def test_csv_path_template_and_unique_names(self):
        config = gui_config.OvenConfig.default()
        config.name = "Плита с диском"
        config.csv_output = "logs/{oven}_{target_c}-{timestamp}.csv"
        moment = datetime(2026, 1, 2, 3, 4, 5)
        self.assertEqual(config.calibration_target_c(), 100)
        config.channel(1).enabled = True
        config.channel(1).target_c = 250
        config.channel(2).enabled = True
        config.channel(2).target_c = 60
        self.assertEqual(config.calibration_target_c(), 250)
        expected = Path.cwd() / "logs" / "Плита-с-диском_250-20260102-030405.csv"
        self.assertEqual(config.resolve_csv_path(moment=moment), expected)
        config.channel(1).enabled = False
        config.channel(2).enabled = True
        self.assertEqual(config.calibration_target_c(), 250, "цель не зависит от галочек")
        with tempfile.TemporaryDirectory() as directory:
            absolute = Path(directory) / "run.csv"
            absolute.write_text("занято", encoding="utf-8")
            config.csv_output = str(absolute)
            unique = config.resolve_csv_path(unique=True)
            self.assertEqual(unique, absolute.with_name("run-2.csv"))
            self.assertEqual(config.export_copy_path(), absolute.with_name("run-export.csv"))
            config.csv_output = str(Path(directory) / "new.csv")
            self.assertEqual(config.resolve_csv_path(unique=True).name, "new.csv")
            config.csv_output = "logs/{nope}.csv"
            with self.assertRaises(ValueError):
                config.resolve_csv_path()

    def test_relative_csv_path_follows_launch_directory(self):
        config = gui_config.OvenConfig.default()
        config.csv_output = "logs/run.csv"
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            os.chdir(directory)
            try:
                self.assertEqual(config.resolve_csv_path(), Path(directory) / "logs" / "run.csv")
            finally:
                os.chdir(previous)

    def test_save_requires_toml(self):
        config = gui_config.OvenConfig.default()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                config.save(Path(directory) / "oven.json")


if __name__ == "__main__":
    unittest.main()
