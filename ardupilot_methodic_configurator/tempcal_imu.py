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
import sys
import traceback
from argparse import ArgumentParser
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
    """Options that only the command line uses."""

    log_parm: bool = False  # show the corrections that the log already holds
    online: bool = False  # fit like the online learning of ArduPilot
    tclr: bool = False  # read the TCLR messages of the log instead of the IMU messages


@dataclass(frozen=True)
class CalibrationResult:
    """What a finished calibration tells the caller. The results file has been written."""

    warnings: tuple[str, ...] = ()  # translated texts about problems that do not invalidate the results


_AXIS_NAMES = frozenset(AXES)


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


def _store_scaled_coefficient(store: Callable[[float], None], value: float) -> None:
    store(value / SCALE_FACTOR)


def _logged_parameter_stores(coefficients: Coefficients) -> dict[str, tuple[int, Callable[[float], None]]]:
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


class _LogInterpreter:  # pylint: disable=too-few-public-methods
    """
    Turn the messages of a log into IMU samples and onboard calibration parameters.

    It does not know where the messages come from: a pymavlink log or a list of messages are the same to it.
    The interpreter applies the capture rules for each message and skips unsupported IMU instances.
    """

    def __init__(self, tclr: bool) -> None:
        self._tclr = tclr
        self.data = IMUData()
        self.coefficients = Coefficients()
        self._parameter_stores = _logged_parameter_stores(self.coefficients)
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
        msg = _("Skipped data from IMU {numbers}. This tool supports the first {supported} IMUs.")
        return (msg.format(numbers=numbers, supported=SUPPORTED_IMUS),)

    def _is_supported(self, imu: int) -> bool:
        """Say whether the IMU can be calibrated and remember the ones that cannot, to warn about them."""
        if 0 <= imu < SUPPORTED_IMUS:
            return True
        self._ignored_imus.add(imu)
        return False

    def _read_parameter(self, name: object, value: float) -> None:
        if not isinstance(name, str):
            raise CalibrationError(_("The PARM message has an invalid Name field"))
        if name == "AHRS_ORIENTATION":
            if value < 0 or value != int(value):
                raise CalibrationError(_("Invalid AHRS_ORIENTATION: {}").format(value))
            self._orientation = int(value)
            logging.info("Using orientation %d", self._orientation)
            return

        # build up the old coefficients so we can remove the impact of existing coefficients from the data
        if (imu := _ENABLE_IMU_INDEX.get(name)) is not None:
            if self._is_supported(imu) and not self._stop_capture[imu]:
                self._read_enable(imu, value)
            return

        if entry := self._parameter_stores.get(name):
            imu, store = entry
            if self._is_supported(imu) and not self._stop_capture[imu]:
                store(value)

    def _read_enable(self, imu: int, value: float) -> None:
        """Track INS_TCALx_ENABLE and stop capturing an IMU when its onboard calibration changes state."""
        if value == 1 and self.coefficients.enable[imu] == 2:
            logging.info("TCAL[%d] enabled", imu)
            self._stop_capture[imu] = True
        elif value == 0 and self.coefficients.enable[imu] == 1:
            logging.info("TCAL[%d] disabled", imu)
            self._stop_capture[imu] = True
        else:
            self.coefficients.set_enable(imu, value)

    def _read_tclr_sample(self, msg: Any) -> None:  # noqa: ANN401
        imu = _sample_instance(msg.I)
        if not self._is_supported(imu):
            return
        temp = _sample_temperature(msg.Temp, "Temp")
        time = msg.TimeUS * 1.0e-6
        if msg.SType == 0:
            self.data.add_accel(imu, temp, time, Vector3(msg.X, msg.Y, msg.Z))
        elif msg.SType == 1:
            self.data.add_gyro(imu, temp, time, Vector3(msg.X, msg.Y, msg.Z))

    def _read_imu_sample(self, msg: Any) -> None:  # noqa: ANN401
        imu = _sample_instance(msg.I)
        if not self._is_supported(imu) or self._stop_capture[imu]:
            return

        temp = _sample_temperature(msg.T, "T")
        acc = Vector3(msg.AccX, msg.AccY, msg.AccZ)
        gyr = Vector3(msg.GyrX, msg.GyrY, msg.GyrZ)

        # invert the board orientation rotation. Corrections are in sensor frame
        if self._orientation != 0:
            acc = acc.rotate_by_inverse_id(self._orientation)
            gyr = gyr.rotate_by_inverse_id(self._orientation)
        if acc is None or gyr is None:
            raise CalibrationError(_("Invalid AHRS_ORIENTATION: {}").format(self._orientation))

        if self.coefficients.enable[imu] == 1:
            for name, value in (("TMIN", self.coefficients.tmin[imu]), ("TMAX", self.coefficients.tmax[imu])):
                if not math.isfinite(value):
                    msg_text = _("The log needs {param} to undo the enabled onboard temperature calibration")
                    raise CalibrationError(msg_text.format(param=IMU_CALIBRATION_PARAMETERS[imu].tcal(name)))
            acc -= self.coefficients.correction_accel(imu, temp)
            gyr -= self.coefficients.correction_gyro(imu, temp)

        time = msg.TimeUS * 1.0e-6
        self.data.add_accel(imu, temp, time, acc)
        self.data.add_gyro(imu, temp, time, gyr)


def _sample_instance(value: object) -> int:
    if not isinstance(value, int):
        raise CalibrationError(_("The IMU message has an invalid {field} field").format(field="I"))
    return value


def _sample_temperature(value: object, field: str) -> float:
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


def _read_log(logfile: str, tclr: bool, progress_callback: Callable[[int], None] | None) -> _LogContents:
    """Read the IMU samples and the parameters of a log and close its reader."""
    mlog = _open_log(logfile, progress_callback)
    try:
        contents = _LogInterpreter(tclr).read(_log_messages(mlog, _select_messages(tclr), progress_callback))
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
    contents = _read_log(logfile, options.tclr, progress_callback)
    data, c = contents.data, contents.coefficients

    logging.info(
        "Loaded %d accel and %d gyro samples",
        sum(len(data.accel[imu]["T"]) for imu in data.IMUs()),
        sum(len(data.gyro[imu]["T"]) for imu in data.IMUs()),
    )

    _report_progress(progress_callback, 210)
    fit = fit_temperature_calibration(data, c, tclr=options.tclr, online=options.online, progress_callback=progress_callback)
    _write_calibration_parameters(outfile, fit.parameter_blocks)

    if no_graph:
        return CalibrationResult(warnings=contents.warnings)
    figure_warnings = _draw_and_show_figures(
        data, fit.coefficients, c, figpath, options.log_parm, progress_callback, show_figures
    )
    return CalibrationResult(warnings=contents.warnings + figure_warnings)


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


def _write_calibration_parameters(outfile: str, parameter_blocks: tuple[str, ...]) -> None:
    """Update the generated rows while preserving the original text of all other parameters."""
    replaced_names = {line.split(maxsplit=1)[0] for params in parameter_blocks for line in params.splitlines()}

    try:
        kept_rows, _kept_names = _validated_kept_rows(outfile, read_param_file_lines(outfile), replaced_names)
    except FileNotFoundError:
        kept_rows = []

    def write_parameters(calfile: IO[str]) -> None:
        calfile.writelines(kept_rows)
        calfile.writelines(parameter_blocks)

    for params in parameter_blocks:
        print(params)  # noqa: T201
    safe_write(outfile, write_parameters)

    logging.info("Calibration written to %s", outfile)


def _overlay_problem(clog: Coefficients, imu: int, *, gyro: bool) -> str:
    """Explain why an enabled log calibration cannot be plotted for this sensor."""
    if clog.enable[imu] == 0:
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


def _fit_temperature_delta(temperatures: np.ndarray, c: Coefficients, imu: int) -> np.ndarray:
    """Evaluate the fitted correction at the saved limits, when limits were set."""
    low, high = c.tmin[imu], c.tmax[imu]
    clipped: np.ndarray = np.clip(temperatures, -math.inf if math.isnan(low) else low, math.inf if math.isnan(high) else high)
    return clipped - TEMP_REF


def _gyro_lines(
    data: IMUData, c: Coefficients, clog: Coefficients, log_parm: bool, imu: int
) -> Generator[tuple[str, np.ndarray], None, None]:
    """Label and values, in deg/s, of each gyroscope line of one IMU."""
    gyro = data.gyro[imu]
    scale = math.degrees(1)
    for axis in AXES:
        yield _("Uncorrected {axis}").format(axis=axis), gyro[axis] * scale
    temp = _fit_temperature_delta(gyro["T"], c, imu)
    for axis in AXES:
        correction = np.poly1d(c.gcoef[imu][axis])(temp)
        yield _("Corrected {axis}").format(axis=axis), (gyro[axis] - correction) * scale
    if log_parm and clog.enable[imu] != 0 and not _overlay_problem(clog, imu, gyro=True):
        for axis in AXES:
            poly = np.poly1d(clog.gcoef[imu][axis])
            correction = poly(gyro["T"] - TEMP_REF) - poly(clog.gtcal[imu] - TEMP_REF) + clog.gofs[imu][axis]
            yield _("Corrected {axis} (log parameters)").format(axis=axis), (gyro[axis] - correction) * scale


def _accel_lines(
    data: IMUData, c: Coefficients, clog: Coefficients, log_parm: bool, imu: int
) -> Generator[tuple[str, np.ndarray], None, None]:
    """Label and values, in m/s^2, of each accelerometer line of one IMU."""
    accel = data.accel[imu]
    offsets = {axis: data.accel_at_temp(imu, axis, clog.atcal.get(imu, TEMP_REF)) for axis in AXES}
    for axis in AXES:
        yield _("Uncorrected {axis}").format(axis=axis), accel[axis] - offsets[axis]
    temp = _fit_temperature_delta(accel["T"], c, imu)
    for axis in AXES:
        correction = np.poly1d(c.acoef[imu][axis])(temp)
        yield _("Corrected {axis}").format(axis=axis), (accel[axis] - offsets[axis]) - correction
    if log_parm and clog.enable[imu] != 0 and not _overlay_problem(clog, imu, gyro=False):
        for axis in AXES:
            poly = np.poly1d(clog.acoef[imu][axis])
            offset = data.accel_at_temp(imu, axis, clog.atcal[imu])
            correction = poly(accel["T"] - TEMP_REF) - poly(clog.atcal[imu] - TEMP_REF)
            yield _("Corrected {axis} (log parameters)").format(axis=axis), (accel[axis] - offset) - correction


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
    lines = partial(_gyro_lines, data, c, clog, log_parm)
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
    lines = partial(_accel_lines, data, c, clog, log_parm)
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
