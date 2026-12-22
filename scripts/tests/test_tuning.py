import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication
import controller_link as link
from gui.config import OvenConfig
from gui.program_editor import ProgramEditor
from gui.model_editor import ModelEditor
from profile_io import load_profile


PROFILE = Path(__file__).resolve().parent / "fixtures/programs-v3.toml"


class TuningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_defaults_and_bad_values_fail(self):
        profile = load_profile(PROFILE)
        expected = link.bundle_crc(profile)
        profile["programs"][0]["control"] = dict(link.TUNING_DEFAULTS)
        self.assertEqual(link.bundle_crc(profile), expected)
        self.assertNotIn("control", link.wire_programs(profile["programs"])[0])
        for control in ({"max_power_pct": 0}, {"ramp_cutoff_delta_c": -1},
                        {"ramp_cutoff_delta_c": 30.5}, {"heater_response_s": 0},
                        {"integral_time_s": True}, {"coast_allowance_c": float("nan")},
                        {"coast_allowance_c": .1}, {"approach_power_pct": 101},
                        {"ramp_time_s": 90}):
            with self.subTest(control=control), self.assertRaises(ValueError):
                link.normalize_control(control)

    def test_old_firmware_rejected_before_mutating_commands(self):
        profile = load_profile(PROFILE)
        profile["programs"][0]["steps"][0]["ramp_cutoff_delta_c"] = 30
        caps = {"protocol": 2, "schema": 1, "features": 63}
        with patch.object(link, "exchange") as exchange, \
             patch.object(link, "status", return_value={"running": 0, "fault": 0, "lcd_ok": 1}), \
             patch.object(link, "config_state", return_value={"revision": 1}):
            with self.assertRaises(RuntimeError):
                link.upload_bundle(object(), profile, caps=caps)
            exchange.assert_not_called()

    def test_editor_temperature_cutoff_roundtrip_copy_and_reset(self):
        config = OvenConfig.load(PROFILE)
        editor = ProgramEditor(config)
        program = editor.current_program()
        self.assertEqual(editor.tree.currentItem().text(0), program.name)
        editor.steps_table.item(0, 3).setText("30")
        editor.steps_table.item(0, 4).setText("12")
        editor.control_spins["integral_time_s"].setValue(0)
        editor.control_spins["coast_allowance_c"].setValue(.13)
        self.assertEqual(program.control["coast_allowance_c"], .25)
        self.assertIn("50 °C", editor.cutoff_label.text())
        self.assertEqual(program.steps[0].ramp_cutoff_delta_c, 30)
        editor.steps_table.item(0, 5).setText("110")
        self.assertEqual(program.steps[0].trip_c, 110)
        clone = program.copy("Copy80")
        self.assertEqual(clone.steps[0].trip_c, 110)
        self.assertNotEqual(clone.id, program.id)
        clone.steps[0].ramp_cutoff_delta_c = 25
        self.assertEqual(program.steps[0].ramp_cutoff_delta_c, 30)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "oven.toml"
            config.save(target)
            with target.open("a") as out:
                out.write("\n# user note\n")
            reread = OvenConfig.load(target)
            self.assertEqual(reread.programs[0].control, program.control)
            self.assertEqual(reread.programs[0].steps[0].trip_c, 110)
            self.assertEqual(link.bundle_crc(reread.upload_profile()), link.bundle_crc(config.upload_profile()))
            editor.reset_control()
            config.save(target)
            self.assertNotIn("control", load_profile(target)["programs"][0])
            self.assertIn("# user note", target.read_text())
        editor.close()

    def test_thresholds_follow_each_step_and_power_caps_are_consistent(self):
        config = OvenConfig.load(PROFILE)
        editor = ProgramEditor(config)
        editor.select_program(config.programs[3])
        editor.steps_table.item(0, 3).setText("20")
        editor.steps_table.item(1, 3).setText("30")
        self.assertIn("40 °C", editor.cutoff_label.text())
        self.assertIn("130 °C", editor.cutoff_label.text())
        editor.steps_table.item(1, 4).setText("10")
        editor.steps_table.item(1, 2).setText("30")
        self.assertEqual(editor.current_program().steps[1].max_power_pct, 30)
        self.assertEqual(editor.current_program().steps[0].max_power_pct, 100)
        editor.close()

    def test_model_edits_preserve_other_channel_and_reach_bundle(self):
        config = OvenConfig.load(PROFILE)
        second = copy.deepcopy(config.extra["thermal_model"])
        second["channel"] = 2
        config.extra["models"] = {"2": second}
        before = link.wire_models(config.upload_profile())
        dialog = ModelEditor(config, 1)
        self.assertEqual(dialog.collect_model(), config.extra["thermal_model"])
        dialog.fields["input_power_w"].setText("950")
        dialog.fields["reference_ambient_c"].setText("25,5")
        dialog.fields["disk_radiation_w_k4"].setText("2.5e-9")
        dialog.accept()
        after = link.wire_models(config.upload_profile())
        self.assertNotEqual(before[1], after[1])
        self.assertEqual(before[2], after[2])
        decoded = link.decode_model(1, after[1])
        self.assertEqual(decoded["input_power_w"], 950)
        self.assertAlmostEqual(decoded["reference_ambient_c"], 25.5)
        self.assertFalse(config.extra["thermal_model"]["independent_validation_passed"])
        dialog.close()

    def test_editor_uses_bytes_instead_of_eight_program_slots(self):
        config = OvenConfig.default()
        editor = ProgramEditor(config)
        for _ in range(24):
            editor.add_program()
        self.assertEqual(len(config.programs), 24)
        self.assertEqual(editor._used_bytes(), 994)
        self.assertIn("994 / 1024", editor.memory_label.text())
        with patch("gui.program_editor.QMessageBox.warning") as warning:
            editor.add_program()
            self.assertEqual(len(config.programs), 24)
            warning.assert_called_once()
        editor.set_capacity({"protocol": 5, "config_capacity": 1024})
        self.assertIn("контроллер", editor.memory_label.text())
        editor.close()

    def test_step_parameters_survive_reordering_and_copy(self):
        config = OvenConfig.load(PROFILE)
        editor = ProgramEditor(config)
        program = config.programs[3]
        editor.select_program(program)
        editor.steps_table.item(0, 3).setText("10")
        editor.steps_table.item(1, 3).setText("40")
        editor.steps_table.selectRow(1)
        editor.move_step(-1)
        self.assertEqual([s.ramp_cutoff_delta_c for s in program.steps], [40, 10])
        editor.copy_program()
        copied = editor.current_program()
        copied.steps[0].ramp_cutoff_delta_c = 25
        self.assertEqual(program.steps[0].ramp_cutoff_delta_c, 40)
        editor.close()

    def test_model_rejects_invalid_coefficients_without_changing_draft(self):
        config = OvenConfig.load(PROFILE)
        before = copy.deepcopy(config.extra)
        dialog = ModelEditor(config, 1)
        dialog.fields["contact_w_k"].setText("-1")
        with self.assertRaises(ValueError):
            dialog.collect_model()
        self.assertEqual(config.extra, before)
        dialog.close()


if __name__ == "__main__":
    unittest.main()
