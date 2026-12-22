#!/usr/bin/env python3
"""
Create temperature calibration parameters for IMUs based on log data.

The original (python2) version of this file is part of the Ardupilot project.
This version has been modified to work with >= python3.6 and to pass pylint and ruff checks.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2021 Andrew Tridgell <andrew@tridgell.net>, 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
import logging
import math
import os
import re
import sys
from argparse import ArgumentParser
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import IO, Any

import numpy as np
from matplotlib import pyplot as plt
from matplotlib.figure import Figure
from pymavlink import DFReader, mavutil
from pymavlink.rotmat import Vector3

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_bin_log import close_log
from ardupilot_methodic_configurator.backend_safe_file_io import safe_write

# fit an order 3 polynomial
POLY_ORDER = 3

# the firmware has the parameters INS_TCAL1 to INS_TCAL3 only, so only three IMUs can be calibrated
SUPPORTED_IMUS = 3


class CalibrationError(ValueError):
    """
    The calibration cannot be done from this log.

    The message is translated and meant for the user. When it is raised the results file is untouched.
    """


@dataclass(frozen=True)
class FitOptions:
    """Options that only the command line uses."""

    log_parm: bool = False  # show the corrections that the log already holds
    online: bool = False  # fit like the online learning of ArduPilot
    tclr: bool = False  # read the TCLR messages of the log instead of the IMU messages


@dataclass(frozen=True)
class CalibrationResult:
    """What a finished calibration tells the caller. The results file has been written."""

    warnings: tuple[str, ...] = ()  # translated texts about problems that do not invalidate the results


# The least temperature range, in degrees Celsius, that a log needs to be calibrated from. Below this the
# temperature does not move enough and the fit cannot be trusted. It is the range that the log analysis asks
# of a finished calibration (_TCAL_MIN_REQUIRED_SPREAD in log_analysis/data_model_availability_imu.py); a test
# keeps the two equal.
MIN_TEMPERATURE_SPAN = 10.0

# How the lowest and the highest temperature are written to the results file
_TEMPERATURE_FORMAT = ".1f"

# we use a fixed reference temperature of 35C. This has the advantage that
# we don't need to know the final temperature when doing an online calibration
# which allows us to have a calibration timeout
TEMP_REF = 35.0

# we scale the parameters so the values work nicely in
# parameter editors and parameter files that don't
# use exponential notation
SCALE_FACTOR = 1.0e6

# The progress reported to the callback goes from 0 to PROGRESS_DONE. The three thirds are: opening the log (the reader
# reports 0 to 100), reading it (100 to 200) and the fit (210 to 280); the figures are the last steps.
PROGRESS_READING = 100
PROGRESS_DATA_READ = 210
PROGRESS_FIT = 220
PROGRESS_FIT_SPAN = 60
PROGRESS_GYRO_FIGURES = 290
PROGRESS_DONE = 300

AXES = ["X", "Y", "Z"]
AXEST = ["X", "Y", "Z", "T", "time"]

# parameter names found in the PARM messages of a log
_ENABLE_PATTERN = re.compile(r"^INS_TCAL(?P<imu>\d)_ENABLE$")
_COEFF_PATTERN = re.compile(r"^INS_TCAL(?P<imu>\d)_(ACC|GYR)([1-3])_([XYZ])$")
_TMIN_PATTERN = re.compile(r"^INS_TCAL(?P<imu>\d)_TMIN$")
_TMAX_PATTERN = re.compile(r"^INS_TCAL(?P<imu>\d)_TMAX$")
_GYR_CALTEMP_PATTERN = re.compile(r"^INS_GYR(?P<imu>\d)_CALTEMP")
_ACC_CALTEMP_PATTERN = re.compile(r"^INS_ACC(?P<imu>\d)_CALTEMP")
_OFFSET_PATTERN = re.compile(r"^INS_(ACC|GYR)(?P<imu>\d?)OFFS_([XYZ])$")


class Coefficients:  # pylint: disable=too-many-instance-attributes
    """class representing a set of coefficients."""

    def __init__(self) -> None:
        self.acoef: dict = {}
        self.gcoef: dict = {}
        self.enable: list[int] = [0] * SUPPORTED_IMUS
        self.tmin: list[float] = [-100] * SUPPORTED_IMUS
        self.tmax: list[float] = [-100] * SUPPORTED_IMUS
        self.gtcal: dict = {}
        self.atcal: dict = {}
        self.gofs: dict = {}
        self.aofs: dict = {}

    def set_accel_poly(self, imu: int, axis: str, values) -> None:
        if imu not in self.acoef:
            self.acoef[imu] = {}
        self.acoef[imu][axis] = values

    def set_gyro_poly(self, imu: int, axis: str, values) -> None:
        if imu not in self.gcoef:
            self.gcoef[imu] = {}
        self.gcoef[imu][axis] = values

    def set_acoeff(self, imu: int, axis: str, order: int, value: dict) -> None:
        if imu not in self.acoef:
            self.acoef[imu] = {}
        if axis not in self.acoef[imu]:
            self.acoef[imu][axis] = [0] * 4
        self.acoef[imu][axis][POLY_ORDER - order] = value

    def set_gcoeff(self, imu: int, axis: str, order: int, value: dict) -> None:
        if imu not in self.gcoef:
            self.gcoef[imu] = {}
        if axis not in self.gcoef[imu]:
            self.gcoef[imu][axis] = [0] * 4
        self.gcoef[imu][axis][POLY_ORDER - order] = value

    def set_aoffset(self, imu: int, axis: str, value: dict) -> None:
        if imu not in self.aofs:
            self.aofs[imu] = {}
        self.aofs[imu][axis] = value

    def set_goffset(self, imu: int, axis: str, value: dict) -> None:
        if imu not in self.gofs:
            self.gofs[imu] = {}
        self.gofs[imu][axis] = value

    def set_tmin(self, imu: int, tmin: float) -> None:
        self.tmin[imu] = tmin

    def set_tmax(self, imu: int, tmax: float) -> None:
        self.tmax[imu] = tmax

    def set_gyro_tcal(self, imu: int, value: dict) -> None:
        self.gtcal[imu] = value

    def set_accel_tcal(self, imu: int, value: dict) -> None:
        self.atcal[imu] = value

    def set_enable(self, imu: int, value: int) -> None:
        self.enable[imu] = value

    def correction(self, coeff: dict, imu: int, temperature: float, axis: str, cal_temp: float) -> float:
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
        return poly(cal_temp - TEMP_REF) - poly(temperature - TEMP_REF)  # type: ignore[no-any-return]

    def correction_accel(self, imu: int, temperature: float) -> Vector3:
        """Calculate accel correction from temperature calibration from log data using parameters."""
        cal_temp = self.atcal.get(imu, TEMP_REF)
        return Vector3(
            self.correction(self.acoef[imu], imu, temperature, "X", cal_temp),
            self.correction(self.acoef[imu], imu, temperature, "Y", cal_temp),
            self.correction(self.acoef[imu], imu, temperature, "Z", cal_temp),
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
        params = ""
        params += f"INS_TCAL{imu + 1}_ENABLE 1\n"
        params += f"INS_TCAL{imu + 1}_TMIN {self.tmin[imu]:{_TEMPERATURE_FORMAT}}\n"
        params += f"INS_TCAL{imu + 1}_TMAX {self.tmax[imu]:{_TEMPERATURE_FORMAT}}\n"
        for p in range(POLY_ORDER):
            for axis in AXES:
                params += (
                    f"INS_TCAL{imu + 1}_ACC{p + 1}_{axis} {self.acoef[imu][axis][POLY_ORDER - (p + 1)] * SCALE_FACTOR:.9f}\n"
                )
        for p in range(POLY_ORDER):
            for axis in AXES:
                params += (
                    f"INS_TCAL{imu + 1}_GYR{p + 1}_{axis} {self.gcoef[imu][axis][POLY_ORDER - (p + 1)] * SCALE_FACTOR:.9f}\n"
                )
        return params


class OnlineIMUfit:  # pylint: disable=too-few-public-methods
    """implement the online learning used in ArduPilot."""

    def __init__(self) -> None:
        self.porder: int = 0
        self.mat = np.zeros((1, 1))
        self.vec = np.zeros(1)

    def __update(self, x, y) -> None:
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

    def polyfit(self, x, y, order: int) -> np.ndarray:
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
        if len(self.accel.keys()) != len(self.gyro.keys()):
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


def constrain(value: float, minv: float, maxv: float) -> float | int:
    """Constrain a value to a range."""
    value = max(minv, value)
    return min(maxv, value)


def _report_progress(callback: Callable[[int], None] | None, pct: int) -> None:
    if callback is not None:
        callback(pct)


def _make_progress_reporter(total_msgs: int, callback: Callable[[int], None] | None) -> Callable[[], None]:
    """Return a callable, to be called once per message, that reports the reading progress as 100 to 200."""
    if callback is None:
        return lambda: None

    state = {"pct": 0, "msgcnt": 0}

    def report() -> None:
        state["msgcnt"] += 1
        new_pct = (100 * state["msgcnt"]) // total_msgs
        if new_pct != state["pct"]:
            callback(PROGRESS_READING + new_pct)
            state["pct"] = new_pct

    return report


def _store_coefficient(c: Coefficients, imu: int, match: re.Match[str], value: float) -> None:
    set_coefficient = c.set_acoeff if match.group(2) == "ACC" else c.set_gcoeff
    set_coefficient(imu, match.group(4), int(match.group(3)), value / SCALE_FACTOR)  # type: ignore[arg-type]


def _store_offset(c: Coefficients, imu: int, match: re.Match[str], value: float) -> None:
    set_offset = c.set_aoffset if match.group(1) == "ACC" else c.set_goffset
    set_offset(imu, match.group(3), value)  # type: ignore[arg-type]


# how to store each kind of parameter. INS_TCALx_ENABLE is not here: it also controls the capture
_PARAMETER_STORES: tuple[tuple[re.Pattern[str], Callable[[Coefficients, int, re.Match[str], float], None]], ...] = (
    (_COEFF_PATTERN, _store_coefficient),
    (_OFFSET_PATTERN, _store_offset),
    (_TMIN_PATTERN, lambda c, imu, _match, value: c.set_tmin(imu, value)),
    (_TMAX_PATTERN, lambda c, imu, _match, value: c.set_tmax(imu, value)),
    (_GYR_CALTEMP_PATTERN, lambda c, imu, _match, value: c.set_gyro_tcal(imu, value)),  # type: ignore[arg-type]
    (_ACC_CALTEMP_PATTERN, lambda c, imu, _match, value: c.set_accel_tcal(imu, value)),  # type: ignore[arg-type]
)


def _imu_index(match: re.Match[str]) -> int:
    """Zero based IMU number of a parameter name. The first IMU has no number in the offset parameters."""
    return int(match["imu"] or 1) - 1


@dataclass(frozen=True)
class _LogContents:
    """What the calibration needs from a log: the samples, the parameters and what was left out."""

    data: IMUData
    coefficients: Coefficients
    warnings: tuple[str, ...] = ()


class _LogInterpreter:  # pylint: disable=too-few-public-methods
    """
    Turn the messages of a log into IMU samples and onboard calibration parameters.

    It does not know where the messages come from: a pymavlink log or a list of messages are the same to it.
    This is the one place that knows which IMUs can be calibrated (see SUPPORTED_IMUS) and what each message means.
    """

    def __init__(self, tclr: bool) -> None:
        self._tclr = tclr
        self.data = IMUData()
        self.coefficients = Coefficients()
        self._orientation = 0
        self._stop_capture = [False] * SUPPORTED_IMUS
        self._ignored_imus: set[int] = set()

    def read(self, messages: Iterable[Any]) -> _LogContents:
        """Interpret all messages. Raises CalibrationError if a message makes the calibration impossible."""
        for msg in messages:
            msg_type = msg.get_type()
            if msg_type == "PARM":
                self._read_parameter(msg.Name, msg.Value)
            elif msg_type == "TCLR" and self._tclr:
                self._read_tclr_sample(msg)
            elif msg_type == "IMU" and not self._tclr:
                self._read_imu_sample(msg)
        return _LogContents(self.data, self.coefficients, self._warnings())

    def _warnings(self) -> tuple[str, ...]:
        if not self._ignored_imus:
            return ()
        numbers = ", ".join(str(imu + 1) for imu in sorted(self._ignored_imus))
        msg = _("The log has data of IMU {numbers}. Only the first {supported} IMUs can be calibrated, so it was left out.")
        return (msg.format(numbers=numbers, supported=SUPPORTED_IMUS),)

    def _is_supported(self, imu: int) -> bool:
        """Say whether the IMU can be calibrated and remember the ones that cannot, to warn about them."""
        if 0 <= imu < SUPPORTED_IMUS:
            return True
        self._ignored_imus.add(imu)
        return False

    def _read_parameter(self, name: str, value: float) -> None:
        if name == "AHRS_ORIENTATION":
            self._orientation = int(value)
            logging.info("Using orientation %d", self._orientation)
            return

        # build up the old coefficients so we can remove the impact of existing coefficients from the data
        if match := _ENABLE_PATTERN.match(name):
            imu = _imu_index(match)
            if self._is_supported(imu) and not self._stop_capture[imu]:
                self._read_enable(imu, value)
            return

        for pattern, store in _PARAMETER_STORES:
            if match := pattern.match(name):
                imu = _imu_index(match)
                if self._is_supported(imu) and not self._stop_capture[imu]:
                    store(self.coefficients, imu, match, value)
                return

    def _read_enable(self, imu: int, value: float) -> None:
        """Track INS_TCALx_ENABLE and stop capturing an IMU when its onboard calibration changes state."""
        if value == 1 and self.coefficients.enable[imu] == 2:
            logging.info("TCAL[%d] enabled", imu)
            self._stop_capture[imu] = True
        elif value == 0 and self.coefficients.enable[imu] == 1:
            logging.info("TCAL[%d] disabled", imu)
            self._stop_capture[imu] = True
        else:
            self.coefficients.set_enable(imu, value)  # type: ignore[arg-type]

    def _read_tclr_sample(self, msg: Any) -> None:  # noqa: ANN401
        if not self._is_supported(msg.I):
            return
        time = msg.TimeUS * 1.0e-6
        if msg.SType == 0:
            self.data.add_accel(msg.I, msg.Temp, time, Vector3(msg.X, msg.Y, msg.Z))
        elif msg.SType == 1:
            self.data.add_gyro(msg.I, msg.Temp, time, Vector3(msg.X, msg.Y, msg.Z))

    def _read_imu_sample(self, msg: Any) -> None:  # noqa: ANN401
        imu = msg.I
        if not self._is_supported(imu) or self._stop_capture[imu]:
            return

        temp = msg.T
        acc = Vector3(msg.AccX, msg.AccY, msg.AccZ)
        gyr = Vector3(msg.GyrX, msg.GyrY, msg.GyrZ)

        # invert the board orientation rotation. Corrections are in sensor frame
        if self._orientation != 0:
            acc = acc.rotate_by_inverse_id(self._orientation)
            gyr = gyr.rotate_by_inverse_id(self._orientation)
        if acc is None or gyr is None:
            raise CalibrationError(_("Invalid AHRS_ORIENTATION: {}").format(self._orientation))

        if self.coefficients.enable[imu] == 1:
            acc -= self.coefficients.correction_accel(imu, temp)
            gyr -= self.coefficients.correction_gyro(imu, temp)

        time = msg.TimeUS * 1.0e-6
        self.data.add_accel(imu, temp, time, acc)
        self.data.add_gyro(imu, temp, time, gyr)


def _select_messages(tclr: bool) -> list[str]:
    return ["PARM", "TCLR"] if tclr else ["PARM", "IMU"]


def _select_figure_factory(show_figures: Callable[[list[Figure]], None] | None) -> Callable[[], Figure]:
    # figures created without pyplot do not open windows of their own
    return Figure if show_figures else plt.figure


class _BinLogWithoutClock(DFReader.DFReader_binary):  # type: ignore[misc]  # pymavlink has no types
    """
    Binary log reader that does not work out the wall-clock time of the log.

    The calibration only uses TimeUS. Without a GPS time, as on a bench, pymavlink parses every
    message of the log looking for one before the reading starts, and reports no progress meanwhile.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            # pymavlink opens the file before it reads it and never closes it when it fails half way,
            # which on Windows keeps the file locked until the garbage collector runs
            for name in ("data_map", "filehandle"):
                with contextlib.suppress(AttributeError, OSError, ValueError):
                    getattr(self, name).close()
            raise

    def init_clock(self) -> None:
        self.clock = DFReader.DFReaderClock_usec()


def _open_log(logfile: str, progress_callback: Callable[[int], None] | None) -> Any:  # noqa: ANN401
    try:
        if logfile.lower().endswith(".bin"):
            return _BinLogWithoutClock(logfile, progress_callback=progress_callback)
        return mavutil.mavlink_connection(logfile, progress_callback=progress_callback)
    except OSError:
        raise
    except Exception as error:
        # pymavlink raises a bare Exception for a log whose format description it cannot use
        msg = _("The log file is damaged or is not an ArduPilot log: {error}").format(error=error)
        raise CalibrationError(msg) from error


def _log_messages(mlog: Any, messages: list[str], progress_callback: Callable[[int], None] | None) -> Iterator[Any]:  # noqa: ANN401
    """Deliver the wanted messages of an open pymavlink log, reporting the progress of the reading."""
    if any(mtype not in mlog.name_to_id for mtype in messages):
        raise CalibrationError(_("The log file has no usable IMU data"))
    total_msgs = sum(mlog.counts[mlog.name_to_id[mtype]] for mtype in messages)
    logging.info("Found %d messages", total_msgs)

    report_progress = _make_progress_reporter(total_msgs, progress_callback)
    while (msg := mlog.recv_match(type=messages)) is not None:
        report_progress()
        yield msg


def _read_log(logfile: str, tclr: bool, progress_callback: Callable[[int], None] | None) -> _LogContents:
    """Read the IMU samples and the parameters of a log, raising CalibrationError if it has no usable data."""
    mlog = _open_log(logfile, progress_callback)
    try:
        contents = _LogInterpreter(tclr).read(_log_messages(mlog, _select_messages(tclr), progress_callback))
    finally:
        close_log(mlog)

    # the filter and the fit need at least two samples of each sensor
    data = contents.data
    if not data.IMUs() or any(len(sensor[imu]["T"]) < 2 for sensor in (data.accel, data.gyro) for imu in data.IMUs()):
        raise CalibrationError(_("The log file has no usable IMU data"))

    return contents


def _check_finite_samples(data: IMUData) -> None:
    """Raise CalibrationError if a sample is not a finite number: the fit would write a calibration nobody can read."""
    for sensor in (data.accel, data.gyro):
        for imu in data.IMUs():
            if not all(np.isfinite(values).all() for values in sensor[imu].values()):
                raise CalibrationError(_("The log file has IMU samples that are not valid numbers"))


def _written_temperature(temperature: float) -> float:
    """The temperature as the results file will say it."""
    return float(format(temperature, _TEMPERATURE_FORMAT))


def _check_enough_temperatures(data: IMUData) -> None:
    """
    Raise CalibrationError if a sensor has too few different temperatures, or too narrow a range, for the fit.

    The range is the one the results file will state, once TMIN and TMAX are rounded. The log analysis reads it from
    there, so a log whose range rounds to less than the minimum would produce a calibration that it rejects.
    """
    for sensor in (data.accel, data.gyro):
        for imu in data.IMUs():
            temperatures = sensor[imu]["T"]
            if len(np.unique(temperatures)) <= POLY_ORDER:
                raise CalibrationError(_("The log file does not have enough different temperatures to calibrate the IMU"))
            # rounded again, because the difference of two rounded temperatures can be 9.999999999999998
            span = round(_written_temperature(np.amax(temperatures)) - _written_temperature(np.amin(temperatures)), 1)
            if span < MIN_TEMPERATURE_SPAN:
                error = _(
                    "The log file covers only {span:.1f} C of temperature, the IMU calibration needs at least {minimum:.0f} C"
                )
                raise CalibrationError(error.format(span=span, minimum=MIN_TEMPERATURE_SPAN))


def _draw_and_show_figures(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    data: IMUData,
    c: Coefficients,
    clog: Coefficients,
    figpath: str | None,
    log_parm: bool,
    progress_callback: Callable[[int], None] | None,
    show_figures: Callable[[list[Figure]], None] | None,
) -> tuple[str, ...]:
    """Draw, save and show the figures. A failure here is a warning: the results file is already written."""
    try:
        num_imus = len(data.IMUs())
        new_figure = _select_figure_factory(show_figures)
        gyro_figure = generate_tempcal_gyro_figures(figpath, data, c, clog, num_imus, log_parm, new_figure)

        _report_progress(progress_callback, PROGRESS_GYRO_FIGURES)

        accel_figure = generate_tempcal_accel_figures(figpath, data, c, clog, num_imus, log_parm, new_figure)

        _report_progress(progress_callback, PROGRESS_DONE)

        if show_figures:
            show_figures([gyro_figure, accel_figure])
        else:
            plt.show()
    except Exception as error:  # pylint: disable=broad-exception-caught
        # whatever fails here, for example a window the GUI cannot open, never invalidates the results
        logging.exception("The graphs of the calibration failed")
        msg = _("The results were written but the graphs could not be drawn, saved or shown: {error}")
        return (msg.format(error=error),)
    return ()


def _calibrate(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    logfile: str,
    outfile: str,
    no_graph: bool,
    figpath: str | None,
    progress_callback: Callable[[int], None] | None,
    show_figures: Callable[[list[Figure]], None] | None,
    options: FitOptions,
) -> CalibrationResult:
    logging.info("Processing log %s", logfile)
    contents = _read_log(logfile, options.tclr, progress_callback)
    data, c = contents.data, contents.coefficients

    logging.info(
        "Loaded %d accel and %d gyro samples",
        sum(len(data.accel[imu]["T"]) for imu in data.IMUs()),
        sum(len(data.gyro[imu]["T"]) for imu in data.IMUs()),
    )

    _report_progress(progress_callback, PROGRESS_DATA_READ)
    _check_finite_samples(data)
    if not options.tclr:
        data.filter(2)  # apply moving average filter with 2s width
    _check_enough_temperatures(data)

    c, clog = generate_calibration_file(outfile, progress_callback, data, c, options.online)

    if no_graph:
        return CalibrationResult(warnings=contents.warnings)
    figure_warnings = _draw_and_show_figures(data, c, clog, figpath, options.log_parm, progress_callback, show_figures)
    return CalibrationResult(warnings=contents.warnings + figure_warnings)


def IMUfit(  # noqa: N802 # pylint: disable=too-many-arguments
    logfile: str,
    outfile: str,
    *,
    no_graph: bool = False,
    figpath: str | None = None,
    progress_callback: Callable[[int], None] | None = None,
    show_figures: Callable[[list[Figure]], None] | None = None,
    options: FitOptions | None = None,
) -> CalibrationResult:
    """
    Find IMU calibration parameters from a log file and write them to outfile.

    A GUI passes show_figures to display the figures in its own windows.

    Raises CalibrationError, and only that, when the calibration cannot be done: the log or a file cannot be used,
    the log is damaged, or its data cannot be fitted. The message is translated. The results file is then untouched
    and no file is left open. Errors in the code itself are not converted.

    Returns a CalibrationResult once the results file is written. Problems with the figures, which come after the
    file, are in its warnings and do not raise.
    """
    try:
        return _calibrate(logfile, outfile, no_graph, figpath, progress_callback, show_figures, options or FitOptions())
    except CalibrationError:
        raise
    except (KeyError, IndexError, AttributeError, OverflowError, ZeroDivisionError, ValueError) as error:
        # what a damaged log makes the reading and the fit raise
        msg = _("The log file could not be processed: {error}").format(error=f"{type(error).__name__}: {error}")
        raise CalibrationError(msg) from error
    except OSError as error:
        raise CalibrationError(_("A file of the calibration could not be used: {error}").format(error=error)) from error


def _make_fit_reporter(callback: Callable[[int], None] | None, num_fits: int) -> Callable[[], None]:
    """Report the start of the fit and return a callable to be called after each of the num_fits fits."""
    if callback is None:
        return lambda: None

    progress = PROGRESS_FIT
    step = int(PROGRESS_FIT_SPAN / num_fits)
    callback(progress)

    def report() -> None:
        nonlocal progress
        progress += step
        callback(progress)

    return report


def _accel_offset(data: IMUData, clog: Coefficients, imu: int, axis: str, online: bool) -> float:
    """Accelerometer value at the calibration temperature, or the mean value if the log does not have one."""
    if online or imu in clog.atcal:
        return data.accel_at_temp(imu, axis, clog.atcal[imu])
    return float(np.mean(data.accel[imu][axis]))


def _fit_imu(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    data: IMUData, c: Coefficients, clog: Coefficients, imu: int, online: bool, report_fit: Callable[[], None]
) -> None:
    """Fit the temperature polynomials of one IMU into c."""
    c.set_tmin(imu, np.amin(data.accel[imu]["T"]))
    c.set_tmax(imu, np.amax(data.accel[imu]["T"]))

    for axis in AXES:
        polyfit = OnlineIMUfit().polyfit if online else np.polyfit
        offset = _accel_offset(data, clog, imu, axis, online)
        c.set_accel_poly(imu, axis, polyfit(data.accel[imu]["T"] - TEMP_REF, data.accel[imu][axis] - offset, POLY_ORDER))
        c.set_gyro_poly(imu, axis, polyfit(data.gyro[imu]["T"] - TEMP_REF, data.gyro[imu][axis], POLY_ORDER))
        report_fit()


def generate_calibration_file(
    outfile: str, progress_callback: Callable[[int], None] | None, data: IMUData, c: Coefficients, online: bool
) -> tuple[Coefficients, Coefficients]:
    clog = c
    c = Coefficients()

    report_fit = _make_fit_reporter(progress_callback, len(data.IMUs()) * len(AXES))

    def write_parameters(calfile: IO[str]) -> None:
        for imu in data.IMUs():
            _fit_imu(data, c, clog, imu, online, report_fit)
            params = c.param_string(imu)
            print(params)  # noqa: T201
            calfile.write(params)

    safe_write(outfile, write_parameters)

    logging.info("Calibration written to %s", outfile)
    return c, clog


def _has_log_parm(clog: Coefficients, imu: int) -> bool:
    """Whether the log had temperature calibration parameters enabled for this IMU."""
    if np.isclose(clog.enable[imu], 0.0, rtol=1e-09, atol=1e-09):
        logging.info("IMU[%d] disabled in log params", imu)
        return False
    return True


def _gyro_lines(
    data: IMUData, c: Coefficients, clog: Coefficients, log_parm: bool, imu: int
) -> Generator[tuple[str, np.ndarray], None, None]:
    """Label and values, in deg/s, of each gyroscope line of one IMU."""
    gyro = data.gyro[imu]
    scale = math.degrees(1)
    for axis in AXES:
        yield f"Uncorrected {axis}", gyro[axis] * scale
    for axis in AXES:
        correction = np.poly1d(c.gcoef[imu][axis])(gyro["T"] - TEMP_REF)
        yield f"Corrected {axis}", (gyro[axis] - correction) * scale
    if log_parm and _has_log_parm(clog, imu):
        for axis in AXES:
            poly = np.poly1d(clog.gcoef[imu][axis])
            correction = poly(gyro["T"] - TEMP_REF) - poly(clog.gtcal[imu] - TEMP_REF) + clog.gofs[imu][axis]
            yield f"Corrected {axis} (log parm)", (gyro[axis] - correction) * scale


def _accel_lines(
    data: IMUData, c: Coefficients, clog: Coefficients, log_parm: bool, imu: int
) -> Generator[tuple[str, np.ndarray], None, None]:
    """Label and values, in m/s^2, of each accelerometer line of one IMU."""
    accel = data.accel[imu]
    offsets = {axis: data.accel_at_temp(imu, axis, clog.atcal.get(imu, TEMP_REF)) for axis in AXES}
    for axis in AXES:
        yield f"Uncorrected {axis}", accel[axis] - offsets[axis]
    for axis in AXES:
        correction = np.poly1d(c.acoef[imu][axis])(accel["T"] - TEMP_REF)
        yield f"Corrected {axis}", (accel[axis] - offsets[axis]) - correction
    if log_parm and _has_log_parm(clog, imu):
        for axis in AXES:
            poly = np.poly1d(clog.acoef[imu][axis])
            offset = data.accel_at_temp(imu, axis, clog.atcal[imu])
            correction = poly(accel["T"] - TEMP_REF) - poly(clog.atcal[imu] - TEMP_REF)
            yield f"Corrected {axis} (log parm)", (accel[axis] - offset) - correction


def _draw_figure(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    samples: dict[int, dict[str, np.ndarray]],
    lines: Callable[[int], Iterable[tuple[str, np.ndarray]]],
    title: str,
    num_imus: int,
    new_figure: Callable[[], Figure] | None,
    filepath: str | None,
) -> Figure:
    """Draw one subplot per IMU with its lines and temperature, and save the figure if filepath is given."""
    figure = (new_figure or plt.figure)()
    axs = figure.subplots(num_imus, 1, sharex=True)
    if num_imus == 1:
        axs = [axs]

    # one subplot per IMU, by position: the IMU numbers of a log can have gaps
    for ax, (imu, imu_samples) in zip(axs, samples.items(), strict=True):
        for label, values in lines(imu):
            ax.plot(imu_samples["time"], values, label=label)
        ax2 = ax.twinx()
        ax2.plot(imu_samples["time"], imu_samples["T"], label="Temperature(C)", color="black")
        ax2.legend(loc="upper right")
        ax.legend(loc="upper left")
        ax.set_title(f"IMU[{imu}] {title}")

    if filepath:
        figure.savefig(filepath)
    return figure


def generate_tempcal_gyro_figures(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    figpath: str | None,
    data: IMUData,
    c: Coefficients,
    clog: Coefficients,
    num_imus: int,
    log_parm: bool,
    new_figure: Callable[[], Figure] | None = None,
) -> Figure:
    filepath = os.path.join(figpath, "tempcal_gyro.png") if figpath else None
    lines = partial(_gyro_lines, data, c, clog, log_parm)
    return _draw_figure(data.gyro, lines, "Gyro (deg/s)", num_imus, new_figure, filepath)


def generate_tempcal_accel_figures(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    figpath: str | None,
    data: IMUData,
    c: Coefficients,
    clog: Coefficients,
    num_imus: int,
    log_parm: bool,
    new_figure: Callable[[], Figure] | None = None,
) -> Figure:
    filepath = os.path.join(figpath, "tempcal_acc.png") if figpath else None
    lines = partial(_accel_lines, data, c, clog, log_parm)
    return _draw_figure(data.accel, lines, "Accel (m/s^2)", num_imus, new_figure, filepath)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--outfile", default="tcal.parm", help="set output file")
    parser.add_argument("--no-graph", action="store_true", default=False, help="disable graph display")
    parser.add_argument(
        "--log-parm", action="store_true", default=False, help="show corrections using coefficients from log file"
    )
    parser.add_argument("--online", action="store_true", default=False, help="use online polynomial fitting")
    parser.add_argument(
        "--tclr", action="store_true", default=False, help="use TCLR messages from log instead of IMU messages"
    )
    parser.add_argument("log", metavar="LOG")

    args = parser.parse_args()

    logging.basicConfig(level="INFO", format="%(asctime)s - %(levelname)s - %(message)s")
    try:
        result = IMUfit(
            args.log,
            args.outfile,
            no_graph=args.no_graph,
            options=FitOptions(log_parm=args.log_parm, online=args.online, tclr=args.tclr),
        )
    except CalibrationError as e:
        logging.critical("%s", e)
        sys.exit(1)
    for warning in result.warnings:
        logging.warning("%s", warning)


if __name__ == "__main__":
    main()
