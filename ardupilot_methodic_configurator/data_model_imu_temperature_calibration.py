"""
Fit and validate IMU temperature calibration from loaded samples.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2021 Andrew Tridgell <andrew@tridgell.net>, 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import math
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

import numpy as np
from pymavlink.rotmat import Vector3

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_imu_calibration_parameters import (
    AXES,
    IMU_CALIBRATION_PARAMETERS,
    MIN_TEMPERATURE_SPAN,
    temperature_span_below_minimum,
)

POLY_ORDER = 3
SUPPORTED_IMUS = len(IMU_CALIBRATION_PARAMETERS)
_TEMPERATURE_DECIMALS = 1
_TEMPERATURE_FORMAT = f".{_TEMPERATURE_DECIMALS}f"

# Limit the worst-case amplification of float32 roundoff to the inverse square root of machine epsilon (2^-23).
_MAX_FIT_CONDITION = math.sqrt(2.0**23)
_FLOAT32_MAX = float.fromhex("0x1.fffffep127")

# A fixed reference allows firmware to fit samples without knowing the final temperature.
TEMP_REF = 35.0
# Store the coefficients without requiring exponential notation in parameter files.
SCALE_FACTOR = 1.0e6
AXEST = (*AXES, "T", "time")


class CalibrationError(ValueError):
    """
    The calibration cannot be done from this log.

    The message is translated and meant for the user. When it is raised the results file is untouched.
    """


class Coefficients:  # pylint: disable=too-many-instance-attributes
    """Per-IMU calibration coefficients and reference temperatures."""

    def __init__(self) -> None:
        self.acoef: dict[int, dict[str, np.ndarray | list[float]]] = {}
        self.gcoef: dict[int, dict[str, np.ndarray | list[float]]] = {}
        self.enable: list[float] = [0] * SUPPORTED_IMUS
        self.tmin: list[float] = [math.nan] * SUPPORTED_IMUS
        self.tmax: list[float] = [math.nan] * SUPPORTED_IMUS
        self.gtcal: dict[int, float] = {}
        self.atcal: dict[int, float] = {}
        self.gofs: dict[int, dict[str, float]] = {}
        self.aofs: dict[int, dict[str, float]] = {}
        self.ascale: dict[int, dict[str, float]] = {}

    def copy_fit(self, imu: int, source: "Coefficients") -> None:
        """Keep both sensor polynomials and their temperature bounds from the same save."""
        self.acoef[imu] = deepcopy(source.acoef.get(imu, {}))
        self.gcoef[imu] = deepcopy(source.gcoef.get(imu, {}))
        self.tmin[imu], self.tmax[imu] = source.tmin[imu], source.tmax[imu]

    def set_accel_scale(self, imu: int, axis: str, value: float) -> None:
        self.ascale.setdefault(imu, {})[axis] = value or 1.0

    def accel_scale(self, imu: int, axis: str) -> float:
        return self.ascale.get(imu, {}).get(axis, 1.0)

    def set_accel_poly(self, imu: int, axis: str, values: np.ndarray | list[float]) -> None:
        self.acoef.setdefault(imu, {})[axis] = values

    def set_gyro_poly(self, imu: int, axis: str, values: np.ndarray | list[float]) -> None:
        self.gcoef.setdefault(imu, {})[axis] = values

    def set_acoeff(self, imu: int, axis: str, order: int, value: float) -> None:
        if imu not in self.acoef:
            self.acoef[imu] = {}
        if axis not in self.acoef[imu]:
            self.acoef[imu][axis] = [0.0] * (POLY_ORDER + 1)
        self.acoef[imu][axis][POLY_ORDER - order] = value

    def set_gcoeff(self, imu: int, axis: str, order: int, value: float) -> None:
        if imu not in self.gcoef:
            self.gcoef[imu] = {}
        if axis not in self.gcoef[imu]:
            self.gcoef[imu][axis] = [0.0] * (POLY_ORDER + 1)
        self.gcoef[imu][axis][POLY_ORDER - order] = value

    def set_aoffset(self, imu: int, axis: str, value: float) -> None:
        self.aofs.setdefault(imu, {})[axis] = value

    def set_goffset(self, imu: int, axis: str, value: float) -> None:
        self.gofs.setdefault(imu, {})[axis] = value

    def set_tmin(self, imu: int, tmin: float) -> None:
        self.tmin[imu] = tmin

    def set_tmax(self, imu: int, tmax: float) -> None:
        self.tmax[imu] = tmax

    def set_gyro_tcal(self, imu: int, value: float) -> None:
        self.gtcal[imu] = value

    def set_accel_tcal(self, imu: int, value: float) -> None:
        self.atcal[imu] = value

    def set_enable(self, imu: int, value: float) -> None:
        self.enable[imu] = value

    def correction(
        self, coeff: dict[str, np.ndarray | list[float]], imu: int, temperature: float, axis: str, cal_temp: float
    ) -> float:
        """Calculate correction from temperature calibration from log data using parameters."""
        if self.enable[imu] != 1:  # called once per sample, np.isclose() is too slow here
            return 0.0
        if cal_temp < -80:
            return 0.0
        if axis not in coeff:
            return 0.0
        temperature = constrain(temperature, self.tmin[imu], self.tmax[imu])
        cal_temp = constrain(cal_temp, self.tmin[imu], self.tmax[imu])
        poly = np.poly1d(coeff[axis])
        return float(poly(cal_temp - TEMP_REF) - poly(temperature - TEMP_REF))

    def correction_accel(self, imu: int, temperature: float) -> Vector3:
        """Calculate accel correction from temperature calibration from log data using parameters."""
        cal_temp = self.atcal.get(imu, TEMP_REF)
        return Vector3(
            self.correction(self.acoef[imu], imu, temperature, "X", cal_temp) * self.accel_scale(imu, "X"),
            self.correction(self.acoef[imu], imu, temperature, "Y", cal_temp) * self.accel_scale(imu, "Y"),
            self.correction(self.acoef[imu], imu, temperature, "Z", cal_temp) * self.accel_scale(imu, "Z"),
        )

    def correction_gyro(self, imu: int, temperature: float) -> Vector3:
        """Calculate gyro correction from temperature calibration from log data using parameters."""
        cal_temp = self.gtcal.get(imu, TEMP_REF)
        return Vector3(
            self.correction(self.gcoef[imu], imu, temperature, "X", cal_temp),
            self.correction(self.gcoef[imu], imu, temperature, "Y", cal_temp),
            self.correction(self.gcoef[imu], imu, temperature, "Z", cal_temp),
        )

    def param_string(self, imu: int) -> str:
        names = IMU_CALIBRATION_PARAMETERS[imu]
        params = (
            f"{names.tcal('ENABLE')} 1\n"
            f"{names.tcal('TMIN')} {self.tmin[imu]:{_TEMPERATURE_FORMAT}}\n"
            f"{names.tcal('TMAX')} {self.tmax[imu]:{_TEMPERATURE_FORMAT}}\n"
        )
        for sensor, coefficients in (("ACC", self.acoef[imu]), ("GYR", self.gcoef[imu])):
            for order in range(1, POLY_ORDER + 1):
                for axis in AXES:
                    value = coefficients[axis][POLY_ORDER - order] * SCALE_FACTOR
                    name = names.tcal(f"{sensor}{order}_{axis}")
                    params += f"{name} {value:.9f}\n"
        return params


class OnlineIMUfit:  # pylint: disable=too-few-public-methods
    """Implement the online learning used in ArduPilot."""

    def __init__(self) -> None:
        self.porder: int = 0
        self.mat = np.zeros((1, 1))
        self.vec = np.zeros(1)

    def __update(self, x: float, y: float) -> None:
        temp = 1.0

        for i in range(2 * (self.porder - 1), -1, -1):
            k = 0 if (i < self.porder) else (i - self.porder + 1)
            for j in range(i - k, k - 1, -1):
                self.mat[j][i - j] += temp
            temp *= x

        temp = 1.0
        for i in range(self.porder - 1, -1, -1):
            self.vec[i] += y * temp
            temp *= x

    def __get_polynomial(self) -> np.ndarray:
        inv_mat = np.linalg.inv(self.mat)
        res = np.zeros(self.porder)
        for i in range(self.porder):
            for j in range(self.porder):
                res[i] += inv_mat[i][j] * self.vec[j]
        return res

    def polyfit(self, x: np.ndarray, y: np.ndarray, order: int) -> np.ndarray:
        self.porder = order + 1
        self.mat = np.zeros((self.porder, self.porder))
        self.vec = np.zeros(self.porder)
        for i, value in enumerate(x):
            self.__update(value, y[i])
        return self.__get_polynomial()


# pylint: disable=invalid-name
class IMUData:
    """
    A class to manage IMU data, including acceleration and gyroscope readings.

    This class provides methods to add acceleration and gyroscope data, apply
    moving average filters, and retrieve data for specific IMUs and temperatures.
    """

    def __init__(self) -> None:
        self._accel: dict[int, dict[str, np.ndarray]] = {}
        self._gyro: dict[int, dict[str, np.ndarray]] = {}
        # Samples not yet in the arrays. Appending to a NumPy array copies all of it,
        # so samples are collected in lists and converted once, on first use.
        self._new_accel: dict[int, list[tuple[float, ...]]] = {}
        self._new_gyro: dict[int, list[tuple[float, ...]]] = {}

    @property
    def accel(self) -> dict[int, dict[str, np.ndarray]]:
        """Accelerometer data of each IMU."""
        self._convert(self._accel, self._new_accel)
        return self._accel

    @property
    def gyro(self) -> dict[int, dict[str, np.ndarray]]:
        """Gyroscope data of each IMU."""
        self._convert(self._gyro, self._new_gyro)
        return self._gyro

    @staticmethod
    def _convert(data: dict[int, dict[str, np.ndarray]], new: dict[int, list[tuple[float, ...]]]) -> None:
        """Move the collected samples into the arrays."""
        for imu, samples in new.items():
            for axis, column in zip(AXEST, np.array(samples, dtype=float).T, strict=True):
                data[imu][axis] = np.concatenate((data[imu][axis], column))
        new.clear()

    def IMUs(self) -> list[int]:  # noqa: N802
        """Return list of IMUs."""
        if self.accel.keys() != self.gyro.keys():
            raise CalibrationError(_("The accelerometer and the gyroscope of the log file have different IMUs"))
        return list(self.accel)

    def add_accel(self, imu: int, temperature: float, time: float, value: Vector3) -> None:
        if imu not in self._accel:
            self._accel[imu] = {axis: np.zeros(0, dtype=float) for axis in AXEST}
        # same order as AXEST
        self._new_accel.setdefault(imu, []).append((value.x, value.y, value.z, temperature, time))

    def add_gyro(self, imu: int, temperature: float, time: float, value: Vector3) -> None:
        if imu not in self._gyro:
            self._gyro[imu] = {axis: np.zeros(0, dtype=float) for axis in AXEST}
        # same order as AXEST
        self._new_gyro.setdefault(imu, []).append((value.x, value.y, value.z, temperature, time))

    def moving_average(self, data: np.ndarray, w: int) -> np.ndarray:
        """Apply a moving average filter over a window of width w."""
        ret: np.ndarray = np.cumsum(data)
        ret[w:] = ret[w:] - ret[:-w]
        return ret[w - 1 :] / w

    def filter_array(self, data: dict[str, np.ndarray], width_s: int) -> dict[str, np.ndarray]:
        """Apply moving average filter of width width_s seconds."""
        nseconds = data["time"][-1] - data["time"][0]
        if not nseconds > 0:
            raise CalibrationError(_("The log file has IMU samples without any time between them"))
        nsamples = len(data["time"])
        window = int(nsamples / nseconds) * width_s
        if window > 1:
            for axis in AXEST:
                data[axis] = self.moving_average(data[axis], window)
        return data

    def filter(self, width_s: int) -> None:
        """Apply moving average filter of width width_s seconds."""
        for imu in self.IMUs():
            self.accel[imu] = self.filter_array(self.accel[imu], width_s)
            self.gyro[imu] = self.filter_array(self.gyro[imu], width_s)

    def accel_at_temp(self, imu: int, axis: str, temperature: float) -> float:
        """Return the accel value closest to the given temperature."""
        if temperature < self.accel[imu]["T"][0]:
            return float(self.accel[imu][axis][0])
        for i in range(len(self.accel[imu]["T"]) - 1):
            if self.accel[imu]["T"][i] <= temperature <= self.accel[imu]["T"][i + 1]:
                v1 = self.accel[imu][axis][i]
                v2 = self.accel[imu][axis][i + 1]
                delta_t = self.accel[imu]["T"][i + 1] - self.accel[imu]["T"][i]
                if np.isclose(delta_t, 0.0, rtol=1e-09, atol=1e-09):
                    return float(v1)
                p = (temperature - self.accel[imu]["T"][i]) / delta_t
                return float(v1 + (v2 - v1) * p)
        return float(self.accel[imu][axis][-1])

    def gyro_at_temp(self, imu: int, axis: str, temperature: float) -> float:
        """Return the gyro value closest to the given temperature."""
        if temperature < self.gyro[imu]["T"][0]:
            return float(self.gyro[imu][axis][0])
        for i in range(len(self.gyro[imu]["T"]) - 1):
            if self.gyro[imu]["T"][i] <= temperature <= self.gyro[imu]["T"][i + 1]:
                v1 = self.gyro[imu][axis][i]
                v2 = self.gyro[imu][axis][i + 1]
                delta_t = self.gyro[imu]["T"][i + 1] - self.gyro[imu]["T"][i]
                if np.isclose(delta_t, 0.0, rtol=1e-09, atol=1e-09):
                    return float(v1)
                p = (temperature - self.gyro[imu]["T"][i]) / delta_t

                return float(v1 + (v2 - v1) * p)
        return float(self.gyro[imu][axis][-1])


def constrain(value: float, minv: float, maxv: float) -> float:
    """Constrain a value to a range."""
    value = max(minv, value)
    return min(maxv, value)


def _check_finite_samples(data: IMUData) -> None:
    """Raise CalibrationError if a sample is not a finite number: the fit would write a calibration nobody can read."""
    for sensor in (data.accel, data.gyro):
        for imu in data.IMUs():
            if not all(np.isfinite(values).all() for values in sensor[imu].values()):
                raise CalibrationError(_("The log file has IMU samples that are not valid numbers"))


def _written_temperature(temperature: float) -> float:
    """The temperature as the results file will say it."""
    return float(format(temperature, _TEMPERATURE_FORMAT))


def _rounded_inward(temperature: float, rounding: Callable[[float], int]) -> float:
    """Round to the written precision without leaving the measured range, unless that is only float32 noise."""
    nearest = _written_temperature(temperature)
    if np.float32(nearest) == np.float32(temperature):
        return nearest
    scale = 10.0**_TEMPERATURE_DECIMALS
    return rounding(temperature * scale) / scale


def _check_distinct_temperatures(temperatures: np.ndarray) -> None:
    if len(np.unique(temperatures, sorted=False)) <= POLY_ORDER:
        raise CalibrationError(_("The log file does not have enough different temperatures to calibrate the IMU"))


def _validated_sensor_bounds(temperatures: np.ndarray, imu: int) -> tuple[float, float]:
    """Validate one sensor's samples and return its measured temperature range."""
    _check_distinct_temperatures(temperatures)
    # NumPy 2.6 can find both limits in one pass. Python 3.11 uses NumPy 2.4.
    if hasattr(np, "minmax"):
        tmin, tmax = np.minmax(temperatures)
    else:
        tmin, tmax = temperatures.min(), temperatures.max()
    # Rounded again, because the difference of two rounded temperatures can be 9.999999999999998.
    span = round(_written_temperature(tmax) - _written_temperature(tmin), _TEMPERATURE_DECIMALS)
    if temperature_span_below_minimum(span):
        msg = _("The log file covers only {span:.1f} C of temperature, the IMU calibration needs at least {minimum:.0f} C")
        raise CalibrationError(msg.format(span=span, minimum=MIN_TEMPERATURE_SPAN))

    # Test the cubic design on [-1, 1] so the condition reflects sample coverage, not temperature units.
    scaled = 2.0 * ((temperatures - tmin) / (tmax - tmin)) - 1.0
    condition = np.linalg.cond(np.vander(scaled, POLY_ORDER + 1))
    if not math.isfinite(condition) or condition > _MAX_FIT_CONDITION:
        msg = _("IMU {imu} temperatures are too clustered for a reliable polynomial fit")
        raise CalibrationError(msg.format(imu=imu + 1))
    return tmin, tmax


def _validated_calibration_bounds(data: IMUData, *, tclr: bool) -> dict[int, tuple[float, float]]:
    """
    Raise CalibrationError if a sensor has too few different temperatures, or too narrow a range, for the fit.

    The range is the one the results file will state, once TMIN and TMAX are rounded. The log analysis reads it from
    there, so a log whose range rounds to less than the minimum would produce a calibration that it rejects.
    """
    bounds = {}
    for imu in data.IMUs():
        accel_min, accel_max = _validated_sensor_bounds(data.accel[imu]["T"], imu)
        gyro_min, gyro_max = _validated_sensor_bounds(data.gyro[imu]["T"], imu)
        if tclr:
            # Firmware uses one range for both sensors. Round inward so it does not extrapolate either fit.
            low = _rounded_inward(max(accel_min, gyro_min), math.ceil)
            high = _rounded_inward(min(accel_max, gyro_max), math.floor)
            overlap = max(0.0, round(high - low, _TEMPERATURE_DECIMALS))
            if temperature_span_below_minimum(overlap):
                msg = _(
                    "IMU {imu} accelerometer and gyroscope temperatures overlap by only {span:.1f} C. "
                    "Calibration needs at least {minimum:.0f} C of overlap"
                )
                raise CalibrationError(msg.format(imu=imu + 1, span=overlap, minimum=MIN_TEMPERATURE_SPAN))
        else:
            low, high = _written_temperature(accel_min), _written_temperature(accel_max)
        bounds[imu] = low, high
    return bounds


def _make_fit_reporter(callback: Callable[[int], None] | None, num_fits: int) -> Callable[[], None]:
    """Report the start of the fit as 220 and return a callable to be called after each of the num_fits fits."""
    if callback is None:
        return lambda: None

    progress = 220
    step = int(60 / num_fits)
    callback(progress)

    def report() -> None:
        nonlocal progress
        progress += step
        callback(progress)

    return report


def _accel_offset(data: IMUData, clog: Coefficients, imu: int, axis: str, online: bool) -> float:
    """Accelerometer value at the calibration temperature, or the mean value if the log does not have one."""
    if imu in clog.atcal:
        return data.accel_at_temp(imu, axis, clog.atcal[imu])
    if online:
        msg = _("The log needs {param} for an online temperature calibration fit")
        raise CalibrationError(msg.format(param=IMU_CALIBRATION_PARAMETERS[imu].calibration_temperature("ACC")))
    return float(np.mean(data.accel[imu][axis]))


def _fit_imu(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    data: IMUData, c: Coefficients, clog: Coefficients, imu: int, online: bool, report_fit: Callable[[], None]
) -> None:
    """Fit the temperature polynomials of one IMU into c."""

    def fit(temperatures: np.ndarray, values: np.ndarray) -> np.ndarray:
        x = temperatures - TEMP_REF
        if online:
            return OnlineIMUfit().polyfit(x, values, POLY_ORDER)
        return np.polyfit(x, values, POLY_ORDER)

    for axis in AXES:
        offset = _accel_offset(data, clog, imu, axis, online)
        # Firmware applies TCAL before scaling. Validate and export the fit in sensor units.
        accel = (data.accel[imu][axis] - offset) / clog.accel_scale(imu, axis)
        c.set_accel_poly(imu, axis, fit(data.accel[imu]["T"], accel))
        c.set_gyro_poly(imu, axis, fit(data.gyro[imu]["T"], data.gyro[imu][axis]))
        report_fit()


def _check_firmware_polynomials(c: Coefficients, imu: int) -> None:
    """Check that the firmware can store and evaluate the polynomials throughout the exported interval."""
    # ArduPilot evaluates the scaled coefficients with Horner's method before it divides by SCALE_FACTOR.
    # Use absolute terms and a distance of at least one to bound every intermediate value.
    distance = max(abs(c.tmin[imu] - TEMP_REF), abs(c.tmax[imu] - TEMP_REF), 1.0)
    for polynomials in (c.acoef[imu], c.gcoef[imu]):
        for poly in polynomials.values():
            max_value = np.polyval(np.abs(poly[:-1]), distance) * distance
            if not math.isfinite(max_value) or max_value >= _FLOAT32_MAX / SCALE_FACTOR:
                msg = _("IMU {imu} temperature correction is too large for the flight controller firmware")
                raise CalibrationError(msg.format(imu=imu + 1))


@dataclass(frozen=True)
class TemperatureCalibrationFit:
    """Validated coefficients for plots and a block of parameter rows for each fitted IMU."""

    coefficients: Coefficients
    parameter_blocks: tuple[str, ...]


def fit_temperature_calibration(
    data: IMUData,
    logged: Coefficients,
    *,
    online: bool = False,
    tclr: bool = False,
    progress_callback: Callable[[int], None] | None = None,
) -> TemperatureCalibrationFit:
    """Consume loaded samples, smoothing standard IMU samples in place, and validate the fit."""
    imus = data.IMUs()
    if not imus or any(len(sensor[imu]["T"]) < 2 for sensor in (data.accel, data.gyro) for imu in imus):
        raise CalibrationError(_("The log file has no usable IMU data"))
    _check_finite_samples(data)
    if not tclr:
        for imu in imus:
            # Both sensors use the IMU message temperature. Smoothing can create intermediate values.
            _check_distinct_temperatures(data.accel[imu]["T"])
        data.filter(2)

    bounds = _validated_calibration_bounds(data, tclr=tclr)
    coefficients = Coefficients()
    report_fit = _make_fit_reporter(progress_callback, len(imus) * len(AXES))
    for imu, (tmin, tmax) in bounds.items():
        _fit_imu(data, coefficients, logged, imu, online, report_fit)
        coefficients.set_tmin(imu, tmin)
        coefficients.set_tmax(imu, tmax)
        _check_firmware_polynomials(coefficients, imu)
    return TemperatureCalibrationFit(coefficients, tuple(coefficients.param_string(imu) for imu in imus))
