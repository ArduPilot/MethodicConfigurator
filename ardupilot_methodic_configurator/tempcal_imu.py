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
import traceback
from argparse import ArgumentParser
from collections import defaultdict, deque
from collections.abc import Callable, Generator, Iterable, Iterator
from dataclasses import dataclass
from functools import partial
from tempfile import TemporaryDirectory
from typing import IO, Any

import numpy as np
from matplotlib import pyplot as plt
from matplotlib.figure import Figure
from pymavlink import DFReader, mavutil
from pymavlink.rotmat import Vector3

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_bin_log import close_log
from ardupilot_methodic_configurator.backend_safe_file_io import safe_write
from ardupilot_methodic_configurator.data_model_imu_calibration_parameters import (
    AXES,
    IMU_CALIBRATION_PARAMETERS,
    ImuCalibrationParameters,
    ImuSensor,
)
from ardupilot_methodic_configurator.data_model_imu_temperature_calibration import (
    POLY_ORDER,
    SCALE_FACTOR,
    SUPPORTED_IMUS,
    TEMP_REF,
    CalibrationError,
    Coefficients,
    IMUData,
    fit_temperature_calibration,
)
from ardupilot_methodic_configurator.data_model_par_dict import (
    ParamFileError,
    ParDict,
    read_param_file_lines,
    split_param_file_row,
)

__all__ = ["CalibrationError", "CalibrationResult", "FitOptions", "IMUfit"]

_GYRO_GRAPH = "tempcal_gyro.png"
_ACCEL_GRAPH = "tempcal_acc.png"


@dataclass(frozen=True)
class FitOptions:
    """Options for fitting and plotting the calibration."""

    log_parm: bool = False  # show the corrections that the log already holds
    online: bool = False  # fit like the online learning of ArduPilot
    tclr: bool = False  # read the TCLR messages of the log instead of the IMU messages


@dataclass(frozen=True)
class CalibrationResult:
    """What a finished calibration tells the caller. The results file has been written."""

    warnings: tuple[str, ...] = ()  # translated texts about problems that do not invalidate the results


_COMPLETION = re.compile(r"^TCAL\[(\d+)\]: completed calibration\b")
_AXIS_NAMES = frozenset(AXES)
_IMU_SENSORS: tuple[ImuSensor, ...] = ("ACC", "GYR")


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
            callback(100 + new_pct)
            state["pct"] = new_pct

    return report


# Recognize malformed IMU 0 records so the interpreter can report them instead of storing them.
_LOGGED_IMU_PARAMETERS = (ImuCalibrationParameters(0), *IMU_CALIBRATION_PARAMETERS)
_ENABLE_IMU_INDEX = {names.tcal("ENABLE"): names.instance - 1 for names in _LOGGED_IMU_PARAMETERS}


def _onboard_calibration_names(imu: int) -> tuple[str, ...]:
    """Parameters the firmware uses to correct the samples of an IMU with an enabled calibration."""
    names = IMU_CALIBRATION_PARAMETERS[imu]
    return (
        names.tcal("TMIN"),
        names.tcal("TMAX"),
        *(
            names.tcal(f"{sensor}{order}_{axis}")
            for sensor in _IMU_SENSORS
            for order in range(1, POLY_ORDER + 1)
            for axis in AXES
        ),
    )


def _startup_calibration_parameters(imu: int) -> dict[str, bool]:
    """Track unlogged parameters and whether each is mandatory for undoing the correction."""
    names = IMU_CALIBRATION_PARAMETERS[imu]
    return (
        dict.fromkeys(_onboard_calibration_names(imu), True)
        | dict.fromkeys((names.calibration_temperature(sensor) for sensor in _IMU_SENSORS), False)
        | dict.fromkeys((names.accel_scale(axis) for axis in AXES), False)
    )


def _store_scaled_coefficient(store: Callable[[float], None], value: float) -> None:
    store(value / SCALE_FACTOR)


def _logged_parameter_stores(coefficients: Coefficients, *, tclr: bool) -> dict[str, tuple[int, Callable[[float], None]]]:
    """Map firmware parameter names to their zero-based IMU and the corresponding store."""
    stores: dict[str, tuple[int, Callable[[float], None]]] = {}
    sensor_stores: tuple[
        tuple[
            ImuSensor, Callable[[int, float], None], Callable[[int, str, float], None], Callable[[int, str, int, float], None]
        ],
        ...,
    ] = (
        ("ACC", coefficients.set_accel_tcal, coefficients.set_aoffset, coefficients.set_acoeff),
        ("GYR", coefficients.set_gyro_tcal, coefficients.set_goffset, coefficients.set_gcoeff),
    )
    for names in _LOGGED_IMU_PARAMETERS:
        imu = names.instance - 1
        stores[names.tcal("TMIN")] = (imu, partial(coefficients.set_tmin, imu))
        stores[names.tcal("TMAX")] = (imu, partial(coefficients.set_tmax, imu))
        if not tclr:
            for axis in AXES:
                stores[names.accel_scale(axis)] = (imu, partial(coefficients.set_accel_scale, imu, axis))
        for sensor, set_caltemp, set_offset, set_coeff in sensor_stores:
            stores[names.calibration_temperature(sensor)] = (imu, partial(set_caltemp, imu))
            for axis in AXES:
                offset_name = names.offset(sensor, axis)
                stores[offset_name] = (imu, partial(set_offset, imu, axis))
                if names.instance == 1:
                    stores[offset_name.replace("OFFS_", "1OFFS_")] = stores[offset_name]
                for order in range(1, POLY_ORDER + 1):
                    store = partial(set_coeff, imu, axis, order)
                    stores[names.tcal(f"{sensor}{order}_{axis}")] = (imu, partial(_store_scaled_coefficient, store))
    return stores


@dataclass(frozen=True)
class _LogContents:
    """What the calibration needs from a log: the samples, the parameters and what was left out."""

    data: IMUData
    coefficients: Coefficients
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ImuSample:
    """Unrotated samples and the orientation known when they were recorded."""

    temp: float
    time: float
    acc: Vector3
    gyr: Vector3
    orientation: int | None


class _LogInterpreter:  # pylint: disable=too-few-public-methods, too-many-instance-attributes
    """
    Turn the messages of a log into IMU samples and onboard calibration parameters.

    It does not know where the messages come from: a pymavlink log or a list of messages are the same to it.
    The interpreter applies the capture rules for each message and skips unsupported IMU instances.
    """

    def __init__(self, tclr: bool) -> None:
        self._tclr = tclr
        self.data = IMUData()
        self.coefficients = Coefficients()
        self._parameter_stores = _logged_parameter_stores(self.coefficients, tclr=tclr)
        self._saved = Coefficients()
        self._pending_fits: set[int] = set()
        self._finished_learning: set[int] = set()
        self._orientation: int | None = None
        self._initial_orientation = 0
        self._logged_enable = [0.0] * SUPPORTED_IMUS
        self._seen_enable: set[int] = set()
        self._stop_capture = [False] * SUPPORTED_IMUS
        self._ignored_imus: set[int] = set()
        self._startup_parameters = [_startup_calibration_parameters(imu) for imu in range(SUPPORTED_IMUS)]
        self._tclr_samples: list[tuple[int, int, float, float, Vector3]] = []
        # A buffered IMU keeps samples and later parameter changes in log order.
        self._pending: defaultdict[int, deque[_ImuSample | Callable[[], None]]] = defaultdict(deque)

    def read(self, messages: Iterable[Any]) -> _LogContents:
        """Interpret all messages. Raises CalibrationError if a message makes the calibration impossible."""
        for msg in messages:
            msg_type = msg.get_type()
            if msg_type == "PARM":
                self._read_parameter(msg.Name, msg.Value, getattr(msg, "Default", None))
            elif msg_type == "MSG" and (match := _COMPLETION.match(msg.Message)):
                imu = int(match[1]) - 1
                if 0 <= imu < SUPPORTED_IMUS and self._logged_enable[imu] == 2 and not self._stop_capture[imu]:
                    self._finished_learning.add(imu)
            elif msg_type == "TCLR" and self._tclr:
                self._read_tclr_sample(msg)
            elif msg_type == "IMU" and not self._tclr:
                self._read_imu_sample(msg)
        if self._tclr:
            self._replay_tclr_samples()
        for imu in tuple(self._pending):
            param = next((name for name, required in self._startup_parameters[imu].items() if required), None)
            if param is not None:
                msg_text = _("The log needs {param} to undo the enabled onboard temperature calibration")
                raise CalibrationError(msg_text.format(param=param))
            self._replay_imu(imu)
        # Only after replay is it safe to replace the coefficients that undid earlier corrections.
        for imu, enable in enumerate(self.coefficients.enable):
            if enable == 2:
                self.coefficients.copy_fit(imu, self._saved)
            if not self._tclr:
                # IMU records already have the static gyro offset removed.
                self.coefficients.gofs[imu] = dict.fromkeys(AXES, 0.0)
        return _LogContents(self.data, self.coefficients, self._warnings())

    def _replay_imu(self, imu: int) -> None:
        pending = self._pending.pop(imu, None)
        while pending:
            entry = pending.popleft()
            if isinstance(entry, _ImuSample):
                self._add_imu_sample(imu, entry)
            else:
                entry()

    def _store_parameter(self, imu: int, store: Callable[[float], None], value: float) -> None:
        if pending := self._pending.get(imu):
            pending.append(partial(store, value))
        else:
            store(value)

    def _warnings(self) -> tuple[str, ...]:
        if not self._ignored_imus:
            return ()
        numbers = ", ".join(str(imu + 1) for imu in sorted(self._ignored_imus))
        msg = _("Skipped data from IMU {numbers}. This tool supports the first {supported} IMUs.")
        return (msg.format(numbers=numbers, supported=SUPPORTED_IMUS),)

    def _is_supported(self, imu: int) -> bool:
        """Say whether the IMU can be calibrated and remember the ones that cannot, to warn about them."""
        if 0 <= imu < SUPPORTED_IMUS:
            return True
        self._ignored_imus.add(imu)
        return False

    def _read_parameter(self, name: object, value: object, default: float | None) -> None:
        if not isinstance(name, str):
            raise CalibrationError(_("The PARM message has an invalid Name field"))
        name = name.replace("INS_ACC1SCAL_", "INS_ACCSCAL_", 1)
        is_orientation = name == "AHRS_ORIENTATION"
        if not is_orientation and name not in _ENABLE_IMU_INDEX and name not in self._parameter_stores:
            return
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise CalibrationError(_("The log has an invalid value for the {param} parameter").format(param=name))

        if is_orientation:
            self._read_orientation(value)
            return

        # build up the old coefficients so we can remove the impact of existing coefficients from the data
        if (imu := _ENABLE_IMU_INDEX.get(name)) is not None:
            if value not in (0, 1, 2):
                raise CalibrationError(_("The log has an invalid value for the {param} parameter").format(param=name))
            if self._is_supported(imu) and not self._stop_capture[imu]:
                self._seen_enable.add(imu)
                self._read_enable(imu, value)
            return

        imu, store = self._parameter_stores[name]
        if not self._is_supported(imu) or self._stop_capture[imu]:
            return
        startup = self._startup_parameters[imu]
        # Legacy logs lack Default, so only a repeated parameter indicates an update.
        is_update = name not in startup if default is None else math.isnan(default)
        if name in startup:
            store(value)
            del startup[name]
            if not startup and self._orientation is not None:
                self._replay_imu(imu)
        else:
            self._store_parameter(imu, store, value)
        if self._logged_enable[imu] == 2 and is_update:
            self._track_learning_update(imu, name)

    def _track_learning_update(self, imu: int, name: str) -> None:
        # The firmware writes TMAX after both polynomial sets and TMIN.
        names = IMU_CALIBRATION_PARAMETERS[imu]
        if name == names.tcal("TMAX") and imu in self._pending_fits:
            self._confirm_fit(imu)
            self._pending_fits.discard(imu)
        elif name.startswith((names.tcal("ACC"), names.tcal("GYR"))):
            self._pending_fits.add(imu)

    def _confirm_fit(self, imu: int) -> None:
        if pending := self._pending.get(imu):
            pending.append(partial(self._confirm_fit, imu))
        elif -100 < self.coefficients.tmin[imu] <= self.coefficients.tmax[imu]:
            self._saved.copy_fit(imu, self.coefficients)

    def _read_orientation(self, value: float) -> None:
        if value < 0 or value != int(value):
            raise CalibrationError(_("Invalid AHRS_ORIENTATION: {}").format(value))
        first_orientation = self._orientation is None
        self._orientation = int(value)
        logging.info("Using orientation %d", self._orientation)
        if first_orientation:
            self._initial_orientation = self._orientation
            for imu in tuple(self._pending):
                if not self._startup_parameters[imu]:
                    self._replay_imu(imu)

    def _read_enable(self, imu: int, value: float) -> None:
        """Keep capturing through a switch to learning, where the firmware supplies raw samples."""
        if value == 1 and self._logged_enable[imu] == 2:
            logging.info("TCAL[%d] enabled", imu)
            # Completion precedes the enable change, even when TMAX did not change.
            if imu in self._finished_learning:
                self._confirm_fit(imu)
            self._stop_capture[imu] = True
        elif value == 0 and self._logged_enable[imu] in (1, 2):
            logging.info("TCAL[%d] disabled", imu)
            self._stop_capture[imu] = True
        else:
            self._logged_enable[imu] = value
            self._store_parameter(imu, partial(self.coefficients.set_enable, imu), value)

    def _read_tclr_sample(self, msg: Any) -> None:  # noqa: ANN401
        imu = _sample_instance(msg.I)
        temp = _sample_number(msg.Temp, "Temp")
        time = _sample_number(msg.TimeUS, "TimeUS") * 1.0e-6
        if msg.SType in (0, 1):
            self._tclr_samples.append((imu, msg.SType, temp, time, Vector3(msg.X, msg.Y, msg.Z)))

    def _replay_tclr_samples(self) -> None:
        """Map ArduPilot's auxiliary TCLR IDs back to their INS4/INS5 parameter instances."""
        auxiliary_ids = sorted({imu for imu, *_ in self._tclr_samples if 4 <= imu <= 6})
        auxiliary_parameters = sorted(imu for imu in self._seen_enable if imu >= 3)
        if len(auxiliary_parameters) == len(auxiliary_ids):
            auxiliary_indices = dict(zip(auxiliary_ids, auxiliary_parameters, strict=True))
        else:
            auxiliary_indices = {imu: index for index, imu in enumerate(auxiliary_ids, start=3)}
        for logged_imu, sensor_type, temp, time, value in self._tclr_samples:
            imu = auxiliary_indices.get(logged_imu, logged_imu)
            if not self._is_supported(imu):
                continue
            if sensor_type == 0:
                self.data.add_accel(imu, temp, time, value)
            else:
                self.data.add_gyro(imu, temp, time, value)

    def _read_imu_sample(self, msg: Any) -> None:  # noqa: ANN401
        imu = _sample_instance(msg.I)
        if not self._is_supported(imu) or self._stop_capture[imu]:
            return

        temp = _sample_number(msg.T, "T")
        time = _sample_number(msg.TimeUS, "TimeUS") * 1.0e-6
        acc = Vector3(msg.AccX, msg.AccY, msg.AccZ)
        gyr = Vector3(msg.GyrX, msg.GyrY, msg.GyrZ)
        sample = _ImuSample(temp, time, acc, gyr, self._orientation)
        if imu in self._pending or (
            self._logged_enable[imu] == 1 and (self._startup_parameters[imu] or self._orientation is None)
        ):
            self._pending[imu].append(sample)
            return
        self._add_imu_sample(imu, sample)

    def _add_imu_sample(self, imu: int, sample: _ImuSample) -> None:
        temp, time, acc, gyr = sample.temp, sample.time, sample.acc, sample.gyr
        orientation = self._initial_orientation if sample.orientation is None else sample.orientation
        # invert the board orientation rotation. Corrections are in sensor frame
        if orientation != 0:
            acc = acc.rotate_by_inverse_id(orientation)
            gyr = gyr.rotate_by_inverse_id(orientation)
        if acc is None or gyr is None:
            raise CalibrationError(_("Invalid AHRS_ORIENTATION: {}").format(orientation))

        if self.coefficients.enable[imu] == 1:
            if self.coefficients.tmin[imu] > self.coefficients.tmax[imu]:
                names = IMU_CALIBRATION_PARAMETERS[imu]
                msg = _("The log has {tmin} greater than {tmax}")
                raise CalibrationError(msg.format(tmin=names.tcal("TMIN"), tmax=names.tcal("TMAX")))
            acc -= self.coefficients.correction_accel(imu, temp)
            gyr -= self.coefficients.correction_gyro(imu, temp)

        self.data.add_accel(imu, temp, time, acc)
        self.data.add_gyro(imu, temp, time, gyr)


def _sample_instance(value: object) -> int:
    if not isinstance(value, int):
        raise CalibrationError(_("The IMU message has an invalid {field} field").format(field="I"))
    return value


def _sample_number(value: object, field: str) -> float:
    if not isinstance(value, (int, float)):
        raise CalibrationError(_("The IMU message has an invalid {field} field").format(field=field))
    return value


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
        except BaseException as error:
            # The fast indexer's failed frame retains memoryviews into the map. Release them before closing it,
            # while retaining the original exception and its stack. Close the file even if closing the map fails.
            if error.__traceback__ is not None:
                traceback.clear_frames(error.__traceback__)
            for name in ("data_map", "filehandle"):
                with contextlib.suppress(AttributeError, BufferError, OSError, ValueError):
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


def _read_log(logfile: str, tclr: bool, progress_callback: Callable[[int], None] | None, *, compare: bool) -> _LogContents:
    """Read the IMU samples and the parameters of a log and close its reader."""
    mlog = _open_log(logfile, progress_callback)
    try:
        messages = _select_messages(tclr)
        if compare and "MSG" in mlog.name_to_id:
            messages.append("MSG")
        contents = _LogInterpreter(tclr).read(_log_messages(mlog, messages, progress_callback))
    finally:
        close_log(mlog)

    return contents


def _remove_outdated_graphs(figpath: str) -> list[str]:
    warnings = []
    for name in (_GYRO_GRAPH, _ACCEL_GRAPH):
        try:
            os.unlink(os.path.join(figpath, name))
        except FileNotFoundError:
            pass
        except OSError as error:
            msg = _("Could not remove the outdated calibration graph {file}: {error}")
            warnings.append(msg.format(file=name, error=error))
    return warnings


def _publish_tempcal_graphs(figpath: str, figures: list[Figure]) -> None:
    """Render both plots before making either available for export."""
    names = (_GYRO_GRAPH, _ACCEL_GRAPH)
    with TemporaryDirectory(dir=figpath) as staging:
        for name, figure in zip(names, figures, strict=True):
            figure.savefig(os.path.join(staging, name))
        for name in names:
            os.replace(os.path.join(staging, name), os.path.join(figpath, name))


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
    warnings: list[str] = []
    published = False
    try:
        imus = data.IMUs()
        if log_parm:
            warnings.extend(filter(None, (_overlay_problem(clog, imu, gyro=gyro) for imu in imus for gyro in (True, False))))
        new_figure = _select_figure_factory(show_figures)
        figures = [generate_tempcal_gyro_figures(None, data, c, clog, len(imus), log_parm, new_figure)]
        _report_progress(progress_callback, 290)
        figures.append(generate_tempcal_accel_figures(None, data, c, clog, len(imus), log_parm, new_figure))
        if figpath:
            _publish_tempcal_graphs(figpath, figures)
        published = True
        _report_progress(progress_callback, 300)

        if show_figures:
            show_figures(figures)
        else:
            plt.show()
    except Exception as error:  # pylint: disable=broad-exception-caught
        # whatever fails here, for example a window the GUI cannot open, never invalidates the results
        logging.exception("The graphs of the calibration failed")
        msg = _("The results were written but the graphs could not be drawn, saved or shown: {error}")
        warnings.append(msg.format(error=error))
        if figpath and not published:
            warnings.extend(_remove_outdated_graphs(figpath))
    return tuple(warnings)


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
    contents = _read_log(logfile, options.tclr, progress_callback, compare=options.log_parm and not no_graph)
    data, c = contents.data, contents.coefficients

    logging.info(
        "Loaded %d accel and %d gyro samples",
        sum(len(data.accel[imu]["T"]) for imu in data.IMUs()),
        sum(len(data.gyro[imu]["T"]) for imu in data.IMUs()),
    )

    _report_progress(progress_callback, 210)
    fit = fit_temperature_calibration(data, c, tclr=options.tclr, online=options.online, progress_callback=progress_callback)
    warnings = contents.warnings + _write_calibration_parameters(outfile, fit.parameter_blocks, data.IMUs())

    if no_graph:
        return CalibrationResult(warnings=warnings)
    figure_warnings = _draw_and_show_figures(
        data, fit.coefficients, c, figpath, options.log_parm, progress_callback, show_figures
    )
    return CalibrationResult(warnings=warnings + figure_warnings)


def IMUfit(  # noqa: N802 # pylint: disable=invalid-name,too-many-arguments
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


def _offset_parameter_names(imu: int) -> set[str]:
    """Sensor offsets of an IMU and the temperatures they belong to. The accelerometer calibration sets them, not this fit."""
    names = IMU_CALIBRATION_PARAMETERS[imu]
    return {
        name
        for sensor in _IMU_SENSORS
        for name in (names.calibration_temperature(sensor), *(names.offset(sensor, axis) for axis in AXES))
    }


def _previous_rows(outfile: str) -> list[str]:
    """Read the rows of an earlier results file, if there is one."""
    try:
        return list(read_param_file_lines(outfile))
    except FileNotFoundError:
        return []
    except UnicodeError as error:
        msg = _("The previous results file {file} could not be read: {error}")
        raise CalibrationError(msg.format(file=outfile, error=error)) from error


def _validated_kept_rows(outfile: str, rows: Iterable[str], replaced_names: set[str]) -> tuple[list[str], set[str]]:
    """Keep the original text and validate it with its original line numbers."""
    kept_rows = []
    kept_names = set()
    for line_number, row in enumerate(rows, start=1):
        if parsed := split_param_file_row(row.strip().partition("#")[0]):
            name = parsed[0]
            if name in replaced_names:
                continue
            kept_names.add(name)
        kept_rows.append((line_number, row.rstrip("\n") + "\n"))

    try:
        ParDict.from_numbered_lines(outfile, kept_rows)
    except ParamFileError as error:
        raise CalibrationError(_("The calibration results could not be updated: {error}").format(error=error)) from error
    return [row for _, row in kept_rows], kept_names


def _write_calibration_parameters(outfile: str, parameter_blocks: tuple[str, ...], fitted_imus: list[int]) -> tuple[str, ...]:
    """
    Replace the rows of the fitted IMUs while preserving the original text of all other parameters.

    Earlier offsets and calibration temperatures of the fitted IMUs, for example from a vehicle template, are removed:
    uploading them would overwrite the ones that the flight controller measured.

    Returns a warning if calibration rows of IMUs that are not in the log are kept.
    """
    replaced_names = {line.split(maxsplit=1)[0] for params in parameter_blocks for line in params.splitlines()}
    for imu in fitted_imus:
        replaced_names |= _offset_parameter_names(imu)
    absent_imu_by_name = {
        name: imu + 1
        for imu, names in enumerate(IMU_CALIBRATION_PARAMETERS)
        if imu not in fitted_imus
        for name in (names.tcal("ENABLE"), *_onboard_calibration_names(imu), *_offset_parameter_names(imu))
    }

    kept_rows, kept_names = _validated_kept_rows(outfile, _previous_rows(outfile), replaced_names)
    kept_imus = {number for name, number in absent_imu_by_name.items() if name in kept_names}

    def write_parameters(calfile: IO[str]) -> None:
        calfile.writelines(kept_rows)
        calfile.writelines(parameter_blocks)

    for params in parameter_blocks:
        print(params)  # noqa: T201
    safe_write(outfile, write_parameters)

    logging.info("Calibration written to %s", outfile)

    if not kept_imus:
        return ()
    warning = _("The log has no data from IMU {numbers}. The results file keeps the earlier calibration parameters.")
    return (warning.format(numbers=", ".join(str(number) for number in sorted(kept_imus))),)


def _overlay_problem(clog: Coefficients, imu: int, *, gyro: bool) -> str:
    """Explain why an enabled log calibration cannot be plotted for this sensor."""
    # Confirmed learning saves can contain only the axes that changed.
    if clog.enable[imu] != 1:
        return ""
    if gyro:
        if not _AXIS_NAMES.issubset(clog.gofs.get(imu, {})):
            msg = _("Skipping the logged gyroscope correction for IMU {imu} because gyro offsets are missing")
            return msg.format(imu=imu + 1)
        if imu not in clog.gtcal or not _AXIS_NAMES.issubset(clog.gcoef.get(imu, {})):
            msg = _("Skipping the logged gyroscope correction for IMU {imu} because calibration parameters are missing")
            return msg.format(imu=imu + 1)
    elif imu not in clog.atcal or not _AXIS_NAMES.issubset(clog.acoef.get(imu, {})):
        msg = _("Skipping the logged accelerometer correction for IMU {imu} because calibration parameters are missing")
        return msg.format(imu=imu + 1)
    return ""


def _fit_correction(
    temperatures: np.ndarray, cal_temp: float, fit: Coefficients, imu: int, polynomial: np.ndarray | list[float]
) -> np.ndarray:
    """Compare samples to the calibration temperature within this fit's saved range."""
    low, high = fit.tmin[imu], fit.tmax[imu]
    if low <= high:
        temperatures = np.clip(temperatures, low, high)
        cal_temp = min(max(cal_temp, low), high)
    poly = np.poly1d(polynomial)
    return poly(temperatures - TEMP_REF) - poly(cal_temp - TEMP_REF)  # type: ignore[no-any-return]


def _sensor_lines(  # pylint: disable=too-many-arguments,too-many-locals
    data: IMUData, c: Coefficients, clog: Coefficients, log_parm: bool, imu: int, *, gyro: bool
) -> Generator[tuple[str, np.ndarray, str], None, None]:
    """Plot each fit against the same uncorrected samples, in deg/s or m/s^2."""
    samples = data.gyro[imu] if gyro else data.accel[imu]
    cal_temp = (clog.gtcal if gyro else clog.atcal).get(imu, TEMP_REF)
    units = math.degrees(1) if gyro else 1.0
    raw = {}
    for axis in AXES:
        baseline = 0.0 if gyro else data.accel_at_temp(imu, axis, cal_temp)
        raw[axis] = samples[axis] - baseline
        yield _("Uncorrected {axis}").format(axis=axis), raw[axis] * units, "-"

    fits = [(c, _("Offline fit ({axis})"), "-")]
    if log_parm and clog.enable[imu] != 0 and not _overlay_problem(clog, imu, gyro=gyro):
        fits.append((clog, _("ArduPilot onboard fit ({axis})"), "--"))
    for fit, label, style in fits:
        polynomials = (fit.gcoef if gyro else fit.acoef).get(imu, {})
        for axis, polynomial in polynomials.items():
            correction = _fit_correction(samples["T"], cal_temp, fit, imu, polynomial)
            if gyro:
                correction += clog.gofs.get(imu, {}).get(axis, 0.0)
            else:
                correction *= clog.accel_scale(imu, axis)
            yield label.format(axis=axis), (raw[axis] - correction) * units, style


def _draw_figure(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    samples: dict[int, dict[str, np.ndarray]],
    lines: Callable[[int], Iterable[tuple[str, np.ndarray, str]]],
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
        for label, values, style in lines(imu):
            ax.plot(imu_samples["time"], values, label=label, linestyle=style)
        ax2 = ax.twinx()
        ax2.plot(imu_samples["time"], imu_samples["T"], label=_("Temperature (°C)"), color="black")
        ax2.legend(loc="upper right")
        ax.legend(loc="upper left")
        ax.set_title(_("IMU[{imu}] {title}").format(imu=imu, title=title))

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
    filepath = os.path.join(figpath, _GYRO_GRAPH) if figpath else None
    lines = partial(_sensor_lines, data, c, clog, log_parm, gyro=True)
    return _draw_figure(data.gyro, lines, _("Gyro (deg/s)"), num_imus, new_figure, filepath)


def generate_tempcal_accel_figures(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    figpath: str | None,
    data: IMUData,
    c: Coefficients,
    clog: Coefficients,
    num_imus: int,
    log_parm: bool,
    new_figure: Callable[[], Figure] | None = None,
) -> Figure:
    filepath = os.path.join(figpath, _ACCEL_GRAPH) if figpath else None
    lines = partial(_sensor_lines, data, c, clog, log_parm, gyro=False)
    return _draw_figure(data.accel, lines, _("Accel (m/s^2)"), num_imus, new_figure, filepath)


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
