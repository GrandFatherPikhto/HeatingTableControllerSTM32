"""Joint identification of a heater/contact/disk model from complete experiments.

Ch*dTh = P*u - G*(Th-Td) - Kh*(Th-Ta)
Cd*dTd = G*(Th-Td) - Kd*(Td-Ta) - Kr*((Td+273.15)**4-(Ta+273.15)**4)

The measured node is the disk. Fit and validation are separate; generated cutoff
tables depend on both target temperature and the current rate of temperature rise.
"""

from dataclasses import dataclass
import csv
import hashlib
import math
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares, minimize_scalar


PARAMETERS = ("heater_capacity_j_k", "contact_w_k", "heater_loss_w_k",
              "disk_convection_w_k", "disk_radiation_w_k4")
LOWER = np.array([20, 0.05, 0.01, 0.01, 1e-13])
UPPER = np.array([50000, 500, 100, 30, 1e-8])

TEMPERATURE_FILTER = {
    "kind": "local_linear_short_transients_v1",
    "window_s": 15.0, "guard_s": 2.0, "minimum_deviation_c": 3.0,
    "noise_factor": 6.0, "maximum_duration_s": 10.0,
}


def temperature_outliers(time, temperature):
    """Flag short excursions from a robust local trend, without replacing data.

    Two side windows estimate the local ramp; their detrended MAD estimates noise.
    The guard interval keeps a short disturbance out of its own reference. Long
    excursions, unbracketed endpoints and sustained steps are deliberately kept.
    This is an offline diagnostic, never a filter for firmware safety decisions.
    """
    settings = TEMPERATURE_FILTER
    window, guard = settings["window_s"], settings["guard_s"]
    boundaries = [np.searchsorted(time, time + offset, side=side)
                  for offset, side in ((-window, "left"), (-guard, "right"),
                                       (guard, "left"), (window, "right"))]
    candidate = np.zeros(len(time), dtype=bool)
    for i, (l0, l1, r0, r1) in enumerate(zip(*boundaries)):
        if l1 - l0 < 3 or r1 - r0 < 3:
            continue
        left, right = temperature[l0:l1], temperature[r0:r1]
        lt, rt = np.median(time[l0:l1]), np.median(time[r0:r1])
        ly, ry = np.median(left), np.median(right)
        slope = (ry - ly) / (rt - lt)
        reference = ly + slope * (time[i] - lt)
        residual = np.r_[left - (ly + slope * (time[l0:l1] - lt)),
                         right - (ly + slope * (time[r0:r1] - lt))]
        sigma = 1.4826 * np.median(np.abs(residual - np.median(residual)))
        threshold = max(settings["minimum_deviation_c"], settings["noise_factor"] * sigma)
        candidate[i] = abs(temperature[i] - reference) > threshold
    accepted = np.zeros_like(candidate)
    edges = np.diff(np.r_[False, candidate, False].astype(int))
    interval = float(np.median(np.diff(time))) if len(time) > 1 else 0
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        if (start > 0 and end < len(time)
                and time[end - 1] - time[start] + interval <= settings["maximum_duration_s"]):
            accepted[start:end] = True
    return accepted


@dataclass
class Experiment:
    path: Path
    sha256: str
    time: np.ndarray
    temperature: np.ndarray
    output: np.ndarray
    ambient: float
    grid: np.ndarray
    grid_output: np.ndarray
    observation_time: np.ndarray
    observation_temp: np.ndarray
    cold_start: bool
    has_cooldown: bool
    has_coast: bool
    outliers: np.ndarray
    observation_valid: np.ndarray
    despike: bool


def read_experiment(path: Path, channel: int, ambient: float | None = None,
                    step: float = 0.5, *, despike: bool = False) -> Experiment:
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise ValueError(f"{path}: запись ещё содержит неполную последнюю строку; останови чтец")
    rows = list(csv.DictReader(raw.decode("utf-8-sig").splitlines()))
    if len(rows) < 100:
        raise ValueError(f"{path}: слишком короткая запись")
    try:
        time = np.array([int(row["uptime_ms"]) / 1000 for row in rows])
        temperature = np.array([float(row[f"h{channel}_temp_c"]) for row in rows])
        output = np.array([int(row[f"h{channel}_output"]) for row in rows])
        other = np.array([int(row[f"h{3-channel}_output"]) for row in rows])
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"{path}: отсутствуют корректные время, температура или состояния выходов") from error
    if (not np.all(np.isfinite(temperature)) or np.any(temperature < 0)
            or np.any(temperature > 1023.75) or not np.all(np.isin(output, [0, 1]))):
        raise ValueError(f"{path}: некорректная температура/состояние выхода")
    if np.any(other):
        raise ValueError(f"{path}: работал второй нагреватель; одноканальная модель не учитывает его мощность")
    delta = np.diff(time)
    if np.any(delta <= 0) or np.any(delta > 2):
        raise ValueError(f"{path}: сброс времени или пропуск данных более 2 секунд")
    time -= time[0]
    outliers = temperature_outliers(time, temperature) if despike else np.zeros(len(time), dtype=bool)
    if np.count_nonzero(outliers) > len(time) * 0.1:
        raise ValueError(f"{path}: фильтр отметил более 10% температур; проверь датчик и запись")
    good = ~outliers
    active = np.flatnonzero(output)
    if not len(active) or np.all(output):
        raise ValueError(f"{path}: нужны участки и включённого, и выключенного нагревателя")
    baseline = temperature[:active[0]][good[:active[0]]]
    if ambient is None:
        raise ValueError("Укажи температуру воздуха через --ambient-c или calibration.ambient_c")
    room = float(ambient)
    if not math.isfinite(room) or room <= -273.15:
        raise ValueError("Некорректная температура воздуха")
    cold = bool(len(baseline) and time[active[0]] >= 20 and abs(float(np.median(baseline)) - room) <= 3
                and abs(float(np.median(baseline[-20:]) - np.median(baseline[:20]))) <= 1)
    peak = int(np.flatnonzero(good)[np.argmax(temperature[good])])
    cooldown = bool(not output[-1] and time[-1] - time[peak] >= 30
                    and np.any(good[-20:])
                    and float(np.median(temperature[-20:][good[-20:]])) <= room + 5)
    coast = False
    for off in np.flatnonzero(np.diff(output) == -1) + 1:
        following_on = np.flatnonzero(output[off:] == 1)
        end = off + int(following_on[0]) if len(following_on) else len(output)
        valid = np.flatnonzero(good[off:end]) + off
        tail = temperature[max(off, end - 20):end][good[max(off, end - 20):end]]
        if not len(valid) or not len(tail):
            continue
        maximum = int(valid[np.argmax(temperature[valid])])
        if (time[end - 1] - time[maximum] >= 30
                and np.median(tail) <= temperature[maximum] - 5):
            coast = True
    switches = time[np.flatnonzero(np.diff(output)) + 1]
    grid = np.unique(np.r_[np.arange(0, time[-1], step), switches, time[-1]])
    grid_output = output[np.searchsorted(time, grid[:-1], side="right") - 1]
    indices = [0]
    for index in range(1, len(time)):
        if time[index] - time[indices[-1]] >= 1 or index == len(time) - 1:
            indices.append(index)
    return Experiment(path, hashlib.sha256(raw).hexdigest(), time, temperature, output, room,
                      grid, grid_output, time[indices], temperature[indices], cold, cooldown, coast,
                      outliers, good[indices], despike)


def step_model(heater, disk, dt, on, parameters, capacity, power, ambient):
    ch, contact, kh, kd, kr = parameters
    kelvin = disk + 273.15
    loss = kr * (kelvin**4 - (ambient + 273.15)**4)
    gradient = 4 * kr * kelvin**3
    a = ch / dt + contact + kh
    b = capacity / dt + contact + kd + gradient
    rh = ch / dt * heater + power * on + kh * ambient
    rd = capacity / dt * disk + kd * ambient - loss + gradient * disk
    determinant = a * b - contact * contact
    return ((rh * b + contact * rd) / determinant,
            (rd * a + contact * rh) / determinant)


def simulate(experiment: Experiment, parameters, capacity, power, initial_heater=None):
    parameters = tuple(float(value) for value in parameters)
    disk = float(experiment.temperature[0])
    heater = disk if initial_heater is None else float(initial_heater)
    heaters = np.empty(len(experiment.grid))
    disks = np.empty_like(heaters)
    heaters[0], disks[0] = heater, disk
    last = 0.0
    for index, now in enumerate(experiment.grid[1:], 1):
        heater, disk = step_model(heater, disk, float(now - last),
                                  float(experiment.grid_output[index - 1]), parameters,
                                  capacity, power, experiment.ambient)
        heaters[index], disks[index] = heater, disk
        last = now
    return (np.interp(experiment.observation_time, experiment.grid, heaters),
            np.interp(experiment.observation_time, experiment.grid, disks))


def identify(experiments, capacity, power, progress=None):
    if len(experiments) < 2 or len({run.sha256 for run in experiments}) != len(experiments):
        raise ValueError("Нужны минимум две разные CSV-записи")
    if not any(run.has_coast for run in experiments):
        raise ValueError("Нужен хотя бы один участок OFF: максимум выбега и снижение минимум на 5 C после него")
    warm = [index for index, run in enumerate(experiments) if not run.cold_start]
    def residual(log_parameters):
        parameters = np.exp(log_parameters[:5])
        initials = dict(zip(warm, log_parameters[5:] * 100))
        return np.concatenate([
            (simulate(run, parameters, capacity, power, initials.get(index))[1]
             - run.observation_temp)[run.observation_valid]
            / math.sqrt(np.count_nonzero(run.observation_valid)) for index, run in enumerate(experiments)
        ])
    seeds = ([500, 5, 1, 0.3, 2e-10], [1500, 15, 3, 0.6, 8e-10],
             [3000, 30, 5, 1, 1.5e-9])
    candidates = []
    for index, seed in enumerate(seeds, 1):
        if progress:
            progress(f"Подбор: начальное приближение {index}/{len(seeds)}")
        initial = np.r_[np.log(seed), [experiments[i].temperature[0] / 100 for i in warm]]
        lower = np.r_[np.log(LOWER), [(experiments[i].ambient - 3) / 100 for i in warm]]
        upper = np.r_[np.log(UPPER), [(max(experiments[i].temperature) + 1000) / 100 for i in warm]]
        solution = least_squares(residual, initial, bounds=(lower, upper),
                                 max_nfev=160, ftol=1e-7, xtol=1e-7, gtol=1e-7,
                                 loss="soft_l1", f_scale=0.1)
        candidates.append(solution)
    best = min(candidates, key=lambda result: result.cost)
    singular = np.linalg.svd(best.jac, compute_uv=False)
    condition = float(singular[0] / max(singular[-1], 1e-15))
    parameters = np.exp(best.x[:5])
    warnings = []
    if not any(run.has_cooldown for run in experiments):
        warnings.append("Нет остывания до воздуха +5 C; низкотемпературная часть потерь не проверена.")
    if condition > 1e7:
        warnings.append("Физические коэффициенты плохо разделяются по данным; нужны дополнительные опыты.")
    if np.any((parameters / LOWER < 1.02) | (UPPER / parameters < 1.02)):
        warnings.append("Один из коэффициентов находится у границы диапазона подбора.")
    if not best.success:
        warnings.append("Оптимизатор не подтвердил сходимость.")
    initials = dict(zip(warm, best.x[5:] * 100))
    return parameters, {"converged": bool(best.success), "jacobian_condition": condition,
                        "warnings": warnings}, [float(initials.get(i, run.temperature[0]))
                                                for i, run in enumerate(experiments)]


def validation_initial(run, parameters, capacity, power):
    if run.cold_start:
        return float(run.temperature[0]), 0
    # Only the initial 20 s estimate the hidden state; the rest remains held out.
    mask = (run.observation_time <= 20) & run.observation_valid
    if np.count_nonzero(mask) < 5 or np.count_nonzero((run.observation_time > 20) & run.observation_valid) < 30:
        raise ValueError(f"{run.path}: слишком короткая запись для независимой проверки тёплого старта")
    def error(initial):
        predicted = simulate(run, parameters, capacity, power, initial)[1]
        return float(np.mean((predicted[mask] - run.observation_temp[mask])**2))
    fit = minimize_scalar(error, bounds=(run.ambient - 3, float(max(run.temperature)) + 1000),
                          method="bounded", options={"xatol": 0.01})
    return float(fit.x), 20


def run_metrics(run, predicted, initialization_s=0):
    raw_mask = run.observation_time >= initialization_s
    mask = raw_mask & run.observation_valid
    error = predicted[mask] - run.observation_temp[mask]
    raw_error = predicted[raw_mask] - run.observation_temp[raw_mask]
    good = ~run.outliers
    actual_peak = int(np.flatnonzero(good)[np.argmax(run.temperature[good])])
    predicted_peak = int(np.argmax(predicted))
    return {"source_csv": str(run.path), "sha256": run.sha256,
            "ambient_c": run.ambient, "initialization_s": initialization_s,
            "cold_start": run.cold_start, "has_cooldown": run.has_cooldown,
            "has_coast": run.has_coast,
            "rmse_c": float(np.sqrt(np.mean(error**2))),
            "max_error_c": float(np.max(np.abs(error))),
            "raw_rmse_c": float(np.sqrt(np.mean(raw_error**2))),
            "raw_max_error_c": float(np.max(np.abs(raw_error))),
            "total_temperature_samples": len(run.time),
            "excluded_temperature_samples": int(np.count_nonzero(run.outliers)),
            "measured_peak_c": float(np.max(run.temperature[good])),
            "raw_measured_peak_c": float(np.max(run.temperature)),
            "predicted_peak_c": float(np.max(predicted)),
            "peak_time_error_s": float(run.observation_time[predicted_peak] - run.time[actual_peak]),
            "min_measured_c": float(np.min(run.temperature[good])),
            "max_measured_c": float(np.max(run.temperature[good]))}


def cutoff_table(parameters, capacity, power, ambient, targets,
                 rates=(0.0, 0.05, 0.1, 0.25, 0.5, 1.0)):
    """Reference cutoff surface target x rise rate, for warm and cold approaches.

    Infer heater temperature from disk temperature and derivative, then predict
    the OFF coast. A runtime controller still needs a state/derivative observer.
    """
    parameters = tuple(float(value) for value in parameters)
    def coast(heater, disk):
        peak, peak_time = disk, 0.0
        for index in range(1, 7201):
            heater, disk = step_model(heater, disk, 0.5, 0, parameters, capacity, power, ambient)
            if disk > peak:
                peak, peak_time = disk, index * 0.5
            if index * 0.5 > peak_time + 30 and disk < peak - 1:
                return peak, peak_time, True
        return peak, peak_time, False
    points = []
    for target in targets:
        for rate in rates:
            contact, kd, kr = parameters[1], parameters[3], parameters[4]
            def heater_at(disk):
                loss = kd * (disk - ambient) + kr * ((disk + 273.15)**4 - (ambient + 273.15)**4)
                return disk + (capacity * rate + loss) / contact
            minimum_peak = coast(heater_at(ambient), ambient)[0]
            if target <= ambient or minimum_peak > target:
                points.append({"target_c": float(target), "rise_rate_c_s": float(rate),
                               "reference_available": False})
                continue
            lower, upper = ambient, float(target)
            for _ in range(20):
                off = (lower + upper) / 2
                peak, delay, found_peak = coast(heater_at(off), off)
                if peak < target:
                    lower = off
                else:
                    upper = off
            point = {"target_c": float(target), "rise_rate_c_s": float(rate),
                     "reference_available": bool(found_peak), "cutoff_c": float(off),
                     "heater_at_cutoff_c": float(heater_at(off)),
                     "predicted_peak_c": float(peak), "peak_after_off_s": float(delay)}
            point["lead_s"] = float((target - off) / rate) if rate > 0.001 else 0.0
            points.append(point)
    return points


def build_profile(profile, paths, validation_paths, channel, voltage=None, power_w=None,
                  ambient=None, report_dir=None, progress=None, *, despike=False):
    import copy
    from datetime import datetime, timezone
    item = next((item for item in profile.get("channels", []) if item["channel"] == channel), None)
    if item is None:
        raise ValueError(f"В паспорте отсутствует канал {channel}")
    hardware = item.get("hardware", {})
    if hardware.get("sensor_node") != "disk":
        raise ValueError("Эта модель требует sensor_node='disk': датчик должен измерять тело диска")
    mass, cp = hardware.get("disk_mass_kg"), hardware.get("specific_heat_j_kg_k")
    if mass is None or cp is None:
        raise ValueError("В паспорте нужны disk_mass_kg и specific_heat_j_kg_k")
    capacity = float(mass * cp)
    voltage = voltage if voltage is not None else hardware.get("reference_voltage_v")
    power = power_w if power_w is not None else hardware.get("rated_power_w")
    power_source = "provided_power_w"
    if power is None:
        resistance = hardware.get("heater_resistance_ohm")
        if voltage is None or resistance is None:
            raise ValueError("Укажи --power-w или --voltage при известном heater_resistance_ohm")
        power = voltage**2 / resistance
        power_source = "voltage_squared_over_measured_resistance"
    if (not math.isfinite(capacity) or capacity <= 0 or not math.isfinite(power) or power <= 0
            or (voltage is not None and (not math.isfinite(voltage) or voltage <= 0))):
        raise ValueError("Масса, теплоёмкость, напряжение и мощность должны быть положительными")
    ambient = ambient if ambient is not None else profile.get("calibration", {}).get("ambient_c")
    fit = [read_experiment(Path(path), channel, ambient, despike=despike) for path in paths]
    validation = [read_experiment(Path(path), channel, ambient, despike=despike) for path in validation_paths]
    if progress and despike:
        for run in fit + validation:
            progress(f"Фильтр {run.path.name}: исключено {np.count_nonzero(run.outliers)}/{len(run.time)} температур")
    if {run.sha256 for run in fit} & {run.sha256 for run in validation}:
        raise ValueError("Проверочная запись не должна участвовать в подборе")
    if report_dir and report_dir.exists() and any(report_dir.iterdir()):
        raise FileExistsError(f"Каталог отчёта не пуст: {report_dir}")
    parameters, info, initials = identify(fit, capacity, power, progress)
    fit_metrics, validation_metrics, all_runs = [], [], []
    for run, initial in zip(fit, initials):
        metric = run_metrics(run, simulate(run, parameters, capacity, power, initial)[1])
        metric["initial_heater_c"] = initial
        fit_metrics.append(metric)
        all_runs.append((run, "fit", initial))
    for run in validation:
        initial, initialization_s = validation_initial(run, parameters, capacity, power)
        metric = run_metrics(run, simulate(run, parameters, capacity, power, initial)[1], initialization_s)
        metric["initial_heater_c"] = initial
        validation_metrics.append(metric)
        all_runs.append((run, "validation", initial))
    measured_min = min(float(np.min(run.temperature[~run.outliers])) for run in fit)
    measured_max = max(float(np.max(run.temperature[~run.outliers])) for run in fit)
    calibration = profile.get("calibration", {})
    minimum = float(calibration.get("requested_min_c", 100))
    maximum = float(calibration.get("requested_max_c", 250))
    if not 0 <= minimum < maximum <= 270:
        raise ValueError("Для таблицы нужны 0 <= requested_min_c < requested_max_c <= 270")
    targets = list(np.arange(minimum, maximum, 25)) + [maximum]
    if progress:
        progress("Расчёт упреждения для разных уставок и скоростей нагрева")
    points = cutoff_table(parameters, capacity, power, float(ambient), targets)
    fit_rate_max = max(float(np.max(np.gradient(
        simulate(run, parameters, capacity, power, initial)[1], run.observation_time)))
        for run, initial in zip(fit, initials))
    for point in points:
        point["outside_fit_temperature_range"] = not measured_min <= point["target_c"] <= measured_max
        point["outside_fit_rate_range"] = point["rise_rate_c_s"] > fit_rate_max * 1.05
    passed = bool(validation_metrics and all(metric["rmse_c"] <= 2 and metric["max_error_c"] <= 5
                                              for metric in validation_metrics))
    if not validation_metrics:
        info["warnings"].append("Нет независимой проверочной записи; профиль не проверен.")
    if measured_max < maximum:
        info["warnings"].append("Верхняя часть желаемого диапазона не покрыта измерениями; там экстраполяция.")
    if report_dir:
        write_report(report_dir, all_runs, parameters, capacity, power)
    result = copy.deepcopy(profile)
    result.pop("analysis", None)
    result.setdefault("calibration", {}).update(
        status="model_checked" if passed else "model_fitted_unvalidated",
        source_logs=[str(run.path) for run in fit + validation])
    result["thermal_model"] = {
        "kind": "heater_disk_convection_radiation_v1", "channel": channel,
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "firmware_compatible": bool(30 <= minimum < maximum <= 250),
        "note": "Двухузловая модель для регулятора Profile; требуется прошивка с HT1 MSET/MGET.",
        "disk_capacity_j_k": capacity, "input_power_w": float(power), "power_source": power_source,
        "reference_ambient_c": float(ambient),
        "temperature_filter": dict(TEMPERATURE_FILTER) if despike else {"kind": "none"},
        "parameters": dict(zip(PARAMETERS, map(float, parameters))),
        "identification": info, "training_runs": fit_metrics, "validation_runs": validation_metrics,
        "independent_validation_passed": passed,
        "validation_criteria": {"rmse_limit_c": 2.0, "max_error_limit_c": 5.0},
        "fit_temperature_min_c": measured_min, "fit_temperature_max_c": measured_max,
        "fit_rise_rate_max_c_s": fit_rate_max,
        "cutoff_reference": points,
    }
    if voltage is not None:
        result["thermal_model"]["input_voltage_v"] = float(voltage)
    return result


def write_report(directory, runs, parameters, capacity, power):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    directory.mkdir(parents=True, exist_ok=True)
    figure, axes = plt.subplots(len(runs), 2, figsize=(13, 3.4 * len(runs)), squeeze=False)
    records = []
    excluded = []
    for index, (run, role, initial) in enumerate(runs):
        heater, disk = simulate(run, parameters, capacity, power, initial)
        metric = run_metrics(run, disk)
        axes[index, 0].plot(run.time / 60, run.temperature, color="black", alpha=0.55, label="Measured disk")
        if np.any(run.outliers):
            axes[index, 0].scatter(run.time[run.outliers] / 60, run.temperature[run.outliers],
                                   color="red", marker="x", s=12, label="Excluded transients", zorder=4)
            excluded.extend((str(run.path), int(i + 2), float(run.time[i]), float(run.temperature[i]))
                            for i in np.flatnonzero(run.outliers))
        axes[index, 0].plot(run.observation_time / 60, disk, label="Model disk")
        axes[index, 0].plot(run.observation_time / 60, heater, "--", alpha=0.6, label="Estimated heater")
        axes[index, 0].set(title=f"{role}: {run.path.name}; RMSE={metric['rmse_c']:.2f} C",
                           xlabel="Time, min", ylabel="Temperature, C")
        axes[index, 0].legend()
        axes[index, 1].step(run.time / 60, run.output, where="post", label="Heater command")
        axes[index, 1].set(xlabel="Time, min", ylabel="Output", ylim=(-0.1, 1.1))
        for axis in axes[index]:
            axis.grid(alpha=0.3)
        for time, measured, h, d, valid in zip(run.observation_time, run.observation_temp, heater, disk,
                                               run.observation_valid):
            records.append((str(run.path), role, time, measured, d, h, int(valid)))
    figure.tight_layout()
    figure.savefig(directory / "model-fit.png", dpi=150)
    plt.close(figure)
    with (directory / "predictions.csv").open("x", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("source_csv", "role", "time_s", "measured_disk_c", "model_disk_c", "model_heater_c",
                         "temperature_accepted"))
        writer.writerows(records)
    with (directory / "excluded-temperatures.csv").open("x", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(("source_csv", "csv_line", "time_s", "measured_disk_c"))
        writer.writerows(excluded)
