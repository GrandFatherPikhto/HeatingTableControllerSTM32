import copy
import csv
import importlib.util
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest


HAS_MODEL = all(importlib.util.find_spec(name) for name in ("numpy", "scipy"))


@unittest.skipUnless(HAS_MODEL, "Install scripts/requirements-model.txt for model tests")
class HeaterModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np
        from scipy.integrate import solve_ivp
        from scripts import heater_model as model
        cls.np, cls.model = np, model
        cls.directory = tempfile.TemporaryDirectory(prefix="heater-model-test-")
        cls.root = Path(cls.directory.name)
        cls.capacity, cls.power = 100.0, 500.0
        cls.truth = (80.0, 6.0, 2.0, 1.0, 3e-10)
        def experiment(name, intervals, initial=(25.0, 25.0)):
            time = np.arange(0, 600.25, 0.5)
            def on(t):
                return int(any(start <= t < end for start, end in intervals))
            def rhs(t, y):
                h, d = y
                ch, g, kh, kd, kr = cls.truth
                return ((cls.power * on(t) - g * (h-d) - kh * (h-25)) / ch,
                        (g * (h-d) - kd * (d-25) - kr * ((d+273.15)**4-298.15**4)) / cls.capacity)
            # Independent adaptive ODE solver, rather than the fitter's implicit steps.
            solution = solve_ivp(rhs, (0, 600), initial, t_eval=time,
                                 max_step=0.25, rtol=1e-8, atol=1e-9)
            path = cls.root / name
            with path.open("w", newline="") as output:
                writer = csv.writer(output)
                writer.writerow(("uptime_ms", "h1_temp_c", "h1_output", "h2_output"))
                for t, d in zip(time, solution.y[1]):
                    writer.writerow((int(1000+t*1000), f"{d:.6f}", on(t), 0))
            return model.read_experiment(path, 1, 25)
        cls.cold = experiment("cold.csv", [(30, 70)])
        cls.reheat = experiment("reheat.csv", [(30, 100), (160, 190), (260, 280)])
        cls.warm = experiment("warm-validation.csv", [(35, 55), (140, 170)], (100.0, 70.0))
        cls.parameters, cls.info, cls.initials = model.identify(
            [cls.cold, cls.reheat], cls.capacity, cls.power)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_joint_fit_and_reheat_predictions(self):
        for run, initial in zip((self.cold, self.reheat), self.initials):
            predicted = self.model.simulate(run, self.parameters, self.capacity, self.power, initial)[1]
            metric = self.model.run_metrics(run, predicted)
            self.assertLess(metric["rmse_c"], 0.5)
            self.assertLess(metric["max_error_c"], 1.5)
        self.assertTrue(self.cold.cold_start)
        self.assertTrue(self.cold.has_cooldown)

    def test_independent_warm_start_validation(self):
        self.assertFalse(self.warm.cold_start)
        initial, ignored = self.model.validation_initial(
            self.warm, self.parameters, self.capacity, self.power)
        self.assertEqual(ignored, 20)
        predicted = self.model.simulate(self.warm, self.parameters, self.capacity, self.power, initial)[1]
        self.assertLess(self.model.run_metrics(self.warm, predicted, ignored)["rmse_c"], 1)

    def test_cutoff_surface_depends_on_rise_rate(self):
        points = self.model.cutoff_table(self.truth, self.capacity, self.power, 25,
                                        [100], rates=(0, 0.5))
        self.assertTrue(all(point["reference_available"] for point in points))
        self.assertGreater(points[0]["cutoff_c"], points[1]["cutoff_c"])
        self.assertAlmostEqual(points[0]["cutoff_c"], 100, delta=0.05)
        for point in points:
            self.assertAlmostEqual(point["predicted_peak_c"], 100, delta=0.05)

    def test_energy_conservation_and_coast(self):
        heater, disk = self.model.step_model(120, 80, 0.5, 1, (80, 6, 0, 0, 0), 100, 500, 25)
        self.assertAlmostEqual(80*heater + 100*disk, 80*120 + 100*80 + 250)
        _, disk = self.model.step_model(120, 80, 0.5, 0, self.truth, 100, 500, 25)
        self.assertGreater(disk, 80)

    def test_duplicate_training_and_other_heater_rejected(self):
        with self.assertRaises(ValueError):
            self.model.identify([self.cold, self.cold], self.capacity, self.power)
        path = self.root / "other-heater.csv"
        text = self.cold.path.read_text()
        lines = text.splitlines()
        fields = lines[50].split(",")
        fields[-1] = "1"
        lines[50] = ",".join(fields)
        path.write_text("\n".join(lines) + "\n")
        with self.assertRaisesRegex(ValueError, "второй нагреватель"):
            self.model.read_experiment(path, 1, 25)

    def test_cli_saves_joint_model_surface_and_report(self):
        from scripts import profile_io, controller_link
        source = self.root / "oven.toml"
        source.write_text('''# Synthetic test fixture, not measurements of the user's plate.
version = 1
[calibration]
requested_min_c = 100.0
requested_max_c = 125.0
[[channels]]
channel = 1
lead_s = 0
[channels.hardware]
sensor_node = "disk"
disk_mass_kg = 0.1
specific_heat_j_kg_k = 1000.0
''')
        destination = self.root / "model.toml"
        report = self.root / "report"
        script = Path(__file__).resolve().parents[1] / "read_telemetry.py"
        result = subprocess.run([
            sys.executable, str(script), "--fit-profile", str(self.cold.path), str(self.reheat.path),
            "--validation-run", str(self.warm.path), "--template", str(source),
            "--ambient-c", "25", "--power-w", "500", "--save-profile", str(destination),
            "--report-dir", str(report),
        ], capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = profile_io.load_profile(destination)
        model = saved["thermal_model"]
        self.assertEqual(len(model["training_runs"]), 2)
        self.assertEqual(len(model["validation_runs"]), 1)
        self.assertTrue(model["independent_validation_passed"])
        self.assertFalse(model["firmware_compatible"])
        self.assertEqual(len(model["cutoff_reference"]), 12)
        self.assertGreater((report / "model-fit.png").stat().st_size, 1000)
        self.assertTrue((report / "predictions.csv").exists())
        with self.assertRaisesRegex(ValueError, "Тепловую модель"):
            controller_link.upload_profile(object(), saved)
