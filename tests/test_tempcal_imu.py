#!/usr/bin/env python3

"""
Tests for the tempcal_imu.py file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# pylint: disable=too-many-lines

import gc
import struct
import unittest
from array import array
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from matplotlib import pyplot as plt
from matplotlib.figure import Figure
from pymavlink import DFReader, dfindexer
from pymavlink.rotmat import Vector3

from ardupilot_methodic_configurator.backend_bin_log import close_log
from ardupilot_methodic_configurator.data_model_imu_calibration_parameters import AXES, MIN_TEMPERATURE_SPAN
from ardupilot_methodic_configurator.data_model_imu_temperature_calibration import (
    POLY_ORDER,
    SCALE_FACTOR,
    SUPPORTED_IMUS,
    CalibrationError,
    Coefficients,
    IMUData,
    constrain,
    fit_temperature_calibration,
)
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.log_analysis.data_model_availability_imu import ImuLogAnalysis
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.tempcal_imu import (
    CalibrationResult,
    FitOptions,
    IMUfit,
    _draw_figure,
    _LogInterpreter,
    _open_log,
    generate_tempcal_accel_figures,
    generate_tempcal_gyro_figures,
    main,
)


class TestCoefficients(unittest.TestCase):
    """Test the Coefficients class."""

    def setUp(self) -> None:
        """Set up test fixtures."""
        self.c = Coefficients()

    def test_initial_values(self) -> None:
        """Test initial values are correctly set."""
        assert self.c.enable == [0] * SUPPORTED_IMUS
        assert len(self.c.tmin) == len(self.c.tmax) == SUPPORTED_IMUS
        assert np.isnan(self.c.tmin).all()
        assert np.isnan(self.c.tmax).all()
        assert not self.c.acoef
        assert not self.c.gcoef

    def test_set_accel_poly(self) -> None:
        """Test setting accel polynomial coefficients."""
        # When setting values for first time
        self.c.set_accel_poly(0, "X", [1.0, 0.1, 0.01, 0.001])
        assert 0 in self.c.acoef
        assert "X" in self.c.acoef[0]
        assert self.c.acoef[0]["X"] == [1.0, 0.1, 0.01, 0.001]

        # Update existing values
        self.c.set_accel_poly(0, "X", [2.0, 0.2, 0.02, 0.002])
        assert self.c.acoef[0]["X"] == [2.0, 0.2, 0.02, 0.002]

        values = [1.0, 2.0, 3.0, 4.0]
        self.c.set_accel_poly(0, "X", values)
        assert self.c.acoef[0]["X"] == values

        # Test adding another axis
        values2 = [5.0, 6.0, 7.0, 8.0]
        self.c.set_accel_poly(0, "Y", values2)
        assert self.c.acoef[0]["Y"] == values2

        # Test adding another IMU
        values3 = [9.0, 10.0, 11.0, 12.0]
        self.c.set_accel_poly(1, "X", values3)
        assert self.c.acoef[1]["X"] == values3

    def test_set_gyro_poly(self) -> None:
        """Test setting gyro polynomial coefficients."""
        values = [1.0, 2.0, 3.0, 4.0]
        self.c.set_gyro_poly(0, "X", values)
        assert self.c.gcoef[0]["X"] == values

        self.c.set_gyro_poly(0, "X", [0.1, 0.01, 0.001, 0.0001])
        assert 0 in self.c.gcoef
        assert "X" in self.c.gcoef[0]
        assert self.c.gcoef[0]["X"] == [0.1, 0.01, 0.001, 0.0001]

    def test_set_tmin_tmax(self) -> None:
        """Test setting temperature min and max values."""
        self.c.set_tmin(0, 20.0)
        self.c.set_tmax(0, 40.0)
        assert self.c.tmin[0] == 20.0
        assert self.c.tmax[0] == 40.0

    def test_correction(self) -> None:
        """Test the correction calculation."""
        # Setup
        self.c.set_enable(0, 1)
        self.c.set_tmin(0, 20.0)
        self.c.set_tmax(0, 40.0)
        # Using different polynomial coefficients that will definitely produce non-zero results
        self.c.set_accel_poly(0, "X", [0.0, 0.0, 1.0, 0.0])  # This creates a simple linear function

        # Test correction with temperature in range
        coeff = self.c.acoef[0]
        correction = self.c.correction(coeff, 0, 30.0, "X", 35.0)
        assert correction != 0.0

        # Test with disabled IMU
        self.c.set_enable(0, 0)
        correction = self.c.correction(coeff, 0, 30.0, "X", 35.0)
        assert correction == 0.0

        # Test with out of range cal_temp
        self.c.set_enable(0, 1)
        correction = self.c.correction(coeff, 0, 30.0, "X", -90.0)
        assert correction == 0.0

        # Test with missing axis
        correction = self.c.correction(coeff, 0, 30.0, "Z", 35.0)
        assert correction == 0.0

        # Re-enable and test with out of range temperature
        self.c.set_enable(0, 1)
        # Test with temperature out of range (should be constrained)
        correction_constrained = self.c.correction(coeff, 0, 15.0, "X", 35.0)
        assert correction_constrained != 0.0

    def test_param_string(self) -> None:
        """Test generating parameter string."""
        # Setup
        self.c.set_tmin(0, 20.0)
        self.c.set_tmax(0, 40.0)
        self.c.set_accel_poly(0, "X", [1.0, 0.1, 0.01, 0.001])
        self.c.set_accel_poly(0, "Y", [2.0, 0.2, 0.02, 0.002])
        self.c.set_accel_poly(0, "Z", [3.0, 0.3, 0.03, 0.003])
        self.c.set_gyro_poly(0, "X", [4.0, 0.4, 0.04, 0.004])
        self.c.set_gyro_poly(0, "Y", [5.0, 0.5, 0.05, 0.005])
        self.c.set_gyro_poly(0, "Z", [6.0, 0.6, 0.06, 0.006])

        # Test
        param_str = self.c.param_string(0)

        # Verify
        assert "INS_TCAL1_ENABLE 1" in param_str
        assert "INS_TCAL1_TMIN 20.0" in param_str
        assert "INS_TCAL1_TMAX 40.0" in param_str
        for p in range(POLY_ORDER):
            for axis in AXES:
                assert f"INS_TCAL1_ACC{p + 1}_{axis}" in param_str
                assert f"INS_TCAL1_GYR{p + 1}_{axis}" in param_str


class TestIMUData(unittest.TestCase):
    """Test the IMUData class."""

    def setUp(self) -> None:
        """Set up test fixtures."""
        self.data = IMUData()

    def test_add_accel(self) -> None:
        """Test adding acceleration data."""
        self.data.add_accel(0, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
        self.data.add_accel(0, 26.0, 2.0, Vector3(1.1, 2.1, 3.1))

        # Verify data was added correctly
        assert len(self.data.accel[0]["T"]) == 2
        assert len(self.data.accel[0]["X"]) == 2
        assert len(self.data.accel[0]["time"]) == 2
        assert self.data.accel[0]["T"][0] == 25.0
        assert self.data.accel[0]["X"][1] == 1.1
        assert self.data.accel[0]["time"][1] == 2.0

    def test_add_gyro(self) -> None:
        """Test adding gyro data."""
        self.data.add_gyro(0, 25.0, 1.0, Vector3(0.1, 0.2, 0.3))
        self.data.add_gyro(0, 26.0, 2.0, Vector3(0.11, 0.21, 0.31))

        # Verify data was added correctly
        assert len(self.data.gyro[0]["T"]) == 2
        assert len(self.data.gyro[0]["X"]) == 2
        assert self.data.gyro[0]["Y"][1] == 0.21

    def test_imus(self) -> None:
        """Test getting IMU list."""
        # Add data for IMU 0
        self.data.add_accel(0, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
        self.data.add_gyro(0, 25.0, 1.0, Vector3(0.1, 0.2, 0.3))

        # Add data for IMU 1
        self.data.add_accel(1, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
        self.data.add_gyro(1, 25.0, 1.0, Vector3(0.1, 0.2, 0.3))

        # Test getting IMU list
        imus = self.data.IMUs()
        assert len(imus) == 2
        assert 0 in imus
        assert 1 in imus

        # Test mismatched data
        del self.data.gyro[1]
        with pytest.raises(CalibrationError, match="different IMUs"):
            self.data.IMUs()

    def test_moving_average(self) -> None:
        """Test moving average filter."""
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = self.data.moving_average(data, 3)
        # Expected: [2.0, 3.0, 4.0]
        np.testing.assert_array_equal(result, np.array([2.0, 3.0, 4.0]))

    def test_accel_at_temp(self) -> None:
        """Test getting acceleration at a specific temperature."""
        # Add data points with increasing temperatures
        self.data.add_accel(0, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
        self.data.add_accel(0, 30.0, 2.0, Vector3(1.5, 2.5, 3.5))
        self.data.add_accel(0, 35.0, 3.0, Vector3(2.0, 3.0, 4.0))

        # Test exact temperature match
        value = self.data.accel_at_temp(0, "X", 30.0)
        assert value == 1.5

        # Test interpolation between temperatures
        value = self.data.accel_at_temp(0, "X", 27.5)
        assert value == 1.25  # Linear interpolation between 1.0 and 1.5

        # Test below minimum temperature
        value = self.data.accel_at_temp(0, "X", 20.0)
        assert value == 1.0  # Should return first value

        # Test above maximum temperature
        value = self.data.accel_at_temp(0, "X", 40.0)
        assert value == 2.0  # Should return last value
        # Test above maximum temperature
        value = self.data.accel_at_temp(0, "X", 40.0)
        assert value == 2.0  # Should return last value

    def test_accel_at_temp_duplicate_temperature_does_not_crash(self) -> None:
        """
        Bug fix: ZeroDivisionError when two consecutive temperature readings are identical.

        If IMU sensor stalls, T[i] == T[i+1], causing division by zero in interpolation.
        Fixed by checking delta_t == 0.0 and returning the current value instead.
        """
        self.data.add_accel(0, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
        self.data.add_accel(0, 25.0, 2.0, Vector3(1.5, 2.5, 3.5))  # duplicate temperature
        self.data.add_accel(0, 30.0, 3.0, Vector3(2.0, 3.0, 4.0))

        value = self.data.accel_at_temp(0, "X", 25.0)

        assert isinstance(value, float)

    def test_gyro_at_temp_duplicate_temperature_does_not_crash(self) -> None:
        """
        Bug fix: ZeroDivisionError when two consecutive temperature readings are identical.

        If IMU sensor stalls, T[i] == T[i+1], causing division by zero in interpolation.
        Fixed by checking delta_t == 0.0 and returning the current value instead.
        """
        self.data.add_gyro(0, 25.0, 1.0, Vector3(0.1, 0.2, 0.3))
        self.data.add_gyro(0, 25.0, 2.0, Vector3(0.15, 0.25, 0.35))  # duplicate temperature
        self.data.add_gyro(0, 30.0, 3.0, Vector3(0.2, 0.3, 0.4))

        value = self.data.gyro_at_temp(0, "X", 25.0)

        assert isinstance(value, float)


class TestUtilityFunctions(unittest.TestCase):
    """Test utility functions."""

    def test_constrain(self) -> None:
        """Test the constrain function."""
        # Test within bounds
        assert constrain(5.0, 0.0, 10.0) == 5.0

        # Test below minimum
        assert constrain(-5.0, 0.0, 10.0) == 0.0

        # Test above maximum
        assert constrain(15.0, 0.0, 10.0) == 10.0


def test_offline_fit_produces_validated_parameter_rows() -> None:
    """
    A fit produces the rows needed by the publisher.

    GIVEN: Paired sensor samples over a sufficient temperature span
    WHEN: The samples are fitted
    THEN: The enabled result contains both sensors' coefficients and the temperature limits
    """
    data = IMUData()
    for t in range(20, 41):
        data.add_accel(0, t, t * 2.0, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t * 2.0, Vector3(t * 0.01, t * 0.02, t * 0.03))

    fit = fit_temperature_calibration(data, Coefficients())
    values = {name: float(value) for name, value in (line.split() for line in fit.parameter_blocks[0].splitlines())}
    assert values["INS_TCAL1_ENABLE"] == 1
    assert values["INS_TCAL1_TMIN"] == 20
    assert values["INS_TCAL1_TMAX"] == 40
    for axis, slope in zip(AXES, (0.1, 0.2, 0.3), strict=True):
        assert values[f"INS_TCAL1_ACC1_{axis}"] == pytest.approx(slope * 1e6)
        assert values[f"INS_TCAL1_GYR1_{axis}"] == pytest.approx(slope * 1e5)


def test_figures_for_a_gui_do_not_create_pyplot_windows(tmp_path: Path) -> None:
    """
    A GUI gets figures that it can show in its own windows.

    GIVEN: Calibration data and a directory for the exported plots
    WHEN: The figures are generated
    THEN: Both are returned and saved without opening any pyplot windows
    """
    data = IMUData()
    for t in range(20, 41):
        data.add_accel(0, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))
    clog = Coefficients()
    c = fit_temperature_calibration(data, clog).coefficients
    existing_figures = plt.get_fignums()

    gyro = generate_tempcal_gyro_figures(str(tmp_path), data, c, clog, 1, log_parm=False)
    accel = generate_tempcal_accel_figures(str(tmp_path), data, c, clog, 1, log_parm=False)

    assert isinstance(gyro, Figure)
    assert isinstance(accel, Figure)
    assert plt.get_fignums() == existing_figures
    assert (tmp_path / "tempcal_gyro.png").exists()
    assert (tmp_path / "tempcal_acc.png").exists()


def test_imufit_writes_parameters_from_a_log(tmp_path) -> None:
    """
    A log with IMU samples produces calibration parameters and reports progress.

    GIVEN: A log with temperature dependent IMU samples
    WHEN: The calibration runs without graphs
    THEN: The parameters of that IMU are written and the progress reaches the fit
    """
    messages = [
        SimpleNamespace(
            get_type=lambda: "IMU",
            I=0,
            T=20 + t / 10,
            TimeUS=t * 100000,
            AccX=t * 0.001,
            AccY=t * 0.002,
            AccZ=t * 0.003,
            GyrX=t * 0.0001,
            GyrY=t * 0.0002,
            GyrZ=t * 0.0003,
        )
        for t in range(200)
    ]
    queue = iter(messages)
    log = SimpleNamespace(
        recv_match=lambda **_kwargs: next(queue, None),
        counts={0: 0, 1: len(messages)},
        name_to_id={"PARM": 0, "IMU": 1},
        close=lambda: None,
    )
    outfile = tmp_path / "results.param"
    progress: list[int] = []

    with patch("ardupilot_methodic_configurator.tempcal_imu._open_log", return_value=log):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True, progress_callback=progress.append)

    content = outfile.read_text(encoding="utf-8")
    assert "INS_TCAL1_ENABLE 1" in content
    params = ParDict.from_file(str(outfile))
    for axis, expected in zip(AXES, (1000.0, 2000.0, 3000.0), strict=True):
        assert params[f"INS_TCAL1_GYR1_{axis}"].value == pytest.approx(expected)
    assert 200 in progress
    assert 210 in progress


def test_failed_calibration_keeps_previous_results_file(tmp_path) -> None:
    """
    A failed fit does not damage the existing results file.

    GIVEN: A results file from an earlier calibration
    WHEN: The polynomial fit fails
    THEN: The file keeps its content and no temporary file is left behind
    """
    outfile = tmp_path / "results.param"
    outfile.write_text("INS_TCAL1_ENABLE 1\n", encoding="utf-8")
    with (
        _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)),
        patch("numpy.polyfit", side_effect=ValueError("fit failed")),
        pytest.raises(CalibrationError, match="fit failed"),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert outfile.read_text(encoding="utf-8") == "INS_TCAL1_ENABLE 1\n"
    assert list(tmp_path.iterdir()) == [outfile]


def test_generate_tempcal_figures_without_figpath() -> None:
    """Test generating temperature calibration figures without figpath parameter."""
    # Create test data
    data = IMUData()
    for t in range(20, 41):
        data.add_accel(0, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))

    # Create coefficients
    c = Coefficients()
    c.set_enable(0, 1)
    c.set_tmin(0, 20.0)
    c.set_tmax(0, 40.0)

    # Add polynomial coefficients
    for axis in AXES:
        c.set_accel_poly(0, axis, [0.001, 0.01, 0.1, 1.0])
        c.set_gyro_poly(0, axis, [0.0001, 0.001, 0.01, 0.1])

    with patch.object(Figure, "savefig") as mock_savefig:
        generate_tempcal_gyro_figures(None, data, c, c, 1, log_parm=False)
        generate_tempcal_accel_figures(None, data, c, c, 1, log_parm=False)

    mock_savefig.assert_not_called()


def test_generate_tempcal_figures_with_log_parm() -> None:
    """Test generating temperature calibration figures with log_parm=True."""
    # Create test data
    data = IMUData()
    for t in range(20, 41):
        data.add_accel(0, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))

    # Create coefficients
    c = Coefficients()
    c.set_enable(0, 1)
    c.set_tmin(0, 20.0)
    c.set_tmax(0, 40.0)

    # Add polynomial coefficients
    for axis in AXES:
        c.set_accel_poly(0, axis, [0.001, 0.01, 0.1, 1.0])
        c.set_gyro_poly(0, axis, [0.0001, 0.001, 0.01, 0.1])

    # Create log coefficients with different values
    clog = Coefficients()
    clog.set_enable(0, 1)
    clog.set_tmin(0, 20.0)
    clog.set_tmax(0, 40.0)
    clog.set_gyro_tcal(0, 30.0)
    clog.set_accel_tcal(0, 30.0)

    # Add different polynomial coefficients for log
    for axis in AXES:
        clog.set_accel_poly(0, axis, [0.002, 0.02, 0.2, 2.0])
        clog.set_gyro_poly(0, axis, [0.0002, 0.002, 0.02, 0.2])
        clog.set_aoffset(0, axis, 1.0)
        clog.set_goffset(0, axis, 0.1)

    gyro = generate_tempcal_gyro_figures(None, data, c, clog, 1, log_parm=True)
    accel = generate_tempcal_accel_figures(None, data, c, clog, 1, log_parm=True)
    for figure in (gyro, accel):
        assert len(figure.axes[0].lines) == 3 * len(AXES)  # Raw, offline and onboard for each axis.


def _imu_learning_log(learning_result: str) -> SimpleNamespace:
    def parameter(name: str, value: float, default: float | None = None) -> SimpleNamespace:
        message = SimpleNamespace(Name=name, Value=value, get_type=lambda: "PARM")
        if default is not None:
            message.Default = default
        return message

    samples = [
        SimpleNamespace(
            I=0,
            T=temp,
            TimeUS=index * 1_000_000,
            AccX=1.1 * (temp - 35),
            AccY=0,
            AccZ=-9.8,
            GyrX=temp - 35,
            GyrY=0,
            GyrZ=0,
            get_type=lambda: "IMU",
        )
        for index, temp in enumerate(range(25, 46))
    ]
    coefficient_names = [f"INS_TCAL1_{sensor}1_X" for sensor in ("ACC", "GYR")]
    startup_default = None if learning_result == "legacy partial" else 0.0
    startup = [
        parameter("INS_TCAL1_ENABLE", 2),
        parameter("INS_GYROFFS_X", 5),
        parameter("INS_GYR1_CALTEMP", 24),
        parameter("INS_ACCSCAL_X", 1.1),
        parameter("INS_TCAL1_TMIN", 20, startup_default),
        parameter("INS_TCAL1_TMAX", 40 if learning_result == "completed" else 60, startup_default),
        *(parameter(name, 0.1 * SCALE_FACTOR, startup_default) for name in coefficient_names),
    ]
    update_default = None if startup_default is None else float("nan")
    coefficients = [parameter(name, 0.5 * SCALE_FACTOR, update_default) for name in coefficient_names]
    tmin = parameter("INS_TCAL1_TMIN", 30, update_default)
    partial_save = [*coefficients, tmin, parameter("INS_TCAL1_TMAX", 40, update_default)]
    enabled = parameter("INS_TCAL1_ENABLE", 1, update_default)
    completion = SimpleNamespace(Message="TCAL[1]: completed calibration tmin=30.0 tmax=40.0", get_type=lambda: "MSG")
    updates = {
        "interrupted": [],
        "manual stop": [enabled],
        "accel only": coefficients[:1],
        "partial": partial_save,
        "legacy partial": partial_save,
        "completed": [completion, *coefficients, tmin, enabled],
        "truncated second save": [
            *partial_save,
            parameter(coefficient_names[0], 0.8 * SCALE_FACTOR, update_default),
            parameter("INS_TCAL1_TMIN", 31, update_default),
        ],
    }[learning_result]
    status_count = sum(message.get_type() == "MSG" for message in updates)
    messages = iter([*startup, *samples, *updates])
    return SimpleNamespace(
        counts=[len(startup) + len(updates) - status_count, len(samples), status_count],
        name_to_id={"PARM": 0, "IMU": 1, "MSG": 2},
        recv_match=lambda **kwargs: next((msg for msg in messages if msg.get_type() in kwargs["type"]), None),
        close=lambda: None,
    )


def _assert_tempcal_comparison(figures: list[Figure], accel_slope: float, *, saved: bool) -> None:
    assert len(figures) == 2
    # A two-second moving average puts the samples from 25 to 45 °C at half-degree midpoints.
    temperature = np.arange(25.5, 45.0)
    learned_temperature = np.clip(temperature, 30, 40)
    onboard = (np.degrees(0.5 * (learned_temperature - 30)), 0.55 * (learned_temperature - 35))
    offline = (np.degrees(temperature - 25.5), 1.1 * accel_slope * (temperature - 35))
    for figure, offline_correction, onboard_correction in zip(figures, offline, onboard, strict=True):
        lines = {line.get_label(): line for line in figure.axes[0].get_lines()}
        raw = np.asarray(lines["Uncorrected X"].get_ydata(), dtype=np.float64)
        offline_line = lines["Offline fit (X)"]
        assert offline_line.get_linestyle() == "-"
        np.testing.assert_allclose(
            np.asarray(offline_line.get_ydata(), dtype=np.float64),
            raw - np.asarray(offline_correction, dtype=np.float64),
            atol=1e-10,
        )
        if saved:
            onboard_line = lines["ArduPilot onboard fit (X)"]
            assert onboard_line.get_linestyle() == "--"
            np.testing.assert_allclose(
                np.asarray(onboard_line.get_ydata(), dtype=np.float64),
                raw - np.asarray(onboard_correction, dtype=np.float64),
            )
        else:
            assert "ArduPilot onboard fit (X)" not in lines


@pytest.mark.parametrize(
    "learning_result",
    ["interrupted", "manual stop", "accel only", "partial", "legacy partial", "completed", "truncated second save"],
)
def test_imu_learning_log_compares_offline_fit_with_saved_onboard_fit(tmp_path: Path, learning_result: str) -> None:
    """Plot the saved onboard fit when available while fitting the uncorrected IMU samples."""
    shown: list[list[Figure]] = []
    outfile = tmp_path / "tcal.param"
    with patch("ardupilot_methodic_configurator.tempcal_imu._open_log", return_value=_imu_learning_log(learning_result)):
        result = IMUfit(
            "learning.bin", str(outfile), options=FitOptions(log_parm=True), figpath=str(tmp_path), show_figures=shown.append
        )

    assert not result.warnings
    assert (tmp_path / "tempcal_gyro.png").is_file()
    assert (tmp_path / "tempcal_acc.png").is_file()
    accel_slope = ParDict.from_file(str(outfile))["INS_TCAL1_ACC1_X"].value / SCALE_FACTOR
    assert accel_slope == pytest.approx(1.0)
    _assert_tempcal_comparison(
        shown[0], accel_slope, saved=learning_result not in ("interrupted", "manual stop", "accel only")
    )


def test_generate_tempcal_figures_multiple_imus() -> None:
    """Test generating temperature calibration figures with multiple IMUs."""
    # Create test data for two IMUs
    data = IMUData()
    for imu in [0, 1]:
        for t in range(20, 41):
            data.add_accel(imu, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
            data.add_gyro(imu, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))

    # Create coefficients for both IMUs
    c = Coefficients()
    for imu in [0, 1]:
        c.set_enable(imu, 1)
        c.set_tmin(imu, 20.0)
        c.set_tmax(imu, 40.0)

        # Add polynomial coefficients
        for axis in AXES:
            c.set_accel_poly(imu, axis, [0.001, 0.01, 0.1, 1.0])
            c.set_gyro_poly(imu, axis, [0.0001, 0.001, 0.01, 0.1])

    gyro = generate_tempcal_gyro_figures(None, data, c, c, 2, log_parm=False)
    accel = generate_tempcal_accel_figures(None, data, c, c, 2, log_parm=False)
    for figure in (gyro, accel):
        assert len(figure.axes) == 4  # One sensor axis and one temperature axis per IMU.


@pytest.mark.parametrize(
    ("message_types", "samples"),
    [
        ({"PARM": 0}, 0),  # no IMU message in the log
        ({"PARM": 0, "IMU": 1}, 0),
        ({"PARM": 0, "IMU": 1}, 1),  # too few samples to filter and fit
    ],
)
def test_log_without_usable_imu_data_is_reported_and_closed(tmp_path, message_types, samples) -> None:
    """
    An unusable log gives a readable error.

    GIVEN: A log without enough IMU data to calibrate from
    WHEN: The calibration runs
    THEN: It raises an error that explains the problem
    AND: The log is closed and no results file is written
    """
    message = SimpleNamespace(get_type=lambda: "IMU", I=0, T=20.0, TimeUS=0, AccX=0, AccY=0, AccZ=0, GyrX=0, GyrY=0, GyrZ=0)
    queue = iter([message] * samples)
    closed: list[bool] = []
    log = SimpleNamespace(
        recv_match=lambda **_kwargs: next(queue, None),
        counts={0: 0, 1: samples},
        name_to_id=message_types,
        close=lambda: closed.append(True),
    )
    outfile = tmp_path / "results.param"

    with (
        patch("ardupilot_methodic_configurator.tempcal_imu._open_log", return_value=log),
        pytest.raises(CalibrationError, match="no usable IMU data"),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert closed == [True]
    assert not outfile.exists()


def _imu_messages(
    temperature: Callable[[int], float],
    acc_x: Callable[[int], float] = lambda _t: 0.0,
    time_us: Callable[[int], int] = lambda t: t * 100000,
    imu: int = 0,
) -> list[SimpleNamespace]:
    """Build 200 IMU messages of one IMU, 10 per second, with the given temperature and X acceleration."""
    return [
        SimpleNamespace(
            get_type=lambda: "IMU",
            I=imu,
            T=temperature(t),
            TimeUS=time_us(t),
            AccX=acc_x(t),
            AccY=0.0,
            AccZ=0.0,
            GyrX=0.0,
            GyrY=0.0,
            GyrZ=0.0,
        )
        for t in range(200)
    ]


def _reading(messages: list[SimpleNamespace]):  # noqa: ANN202
    """Make the calibration read these messages instead of a log: the interpreter is the interface under test."""
    return patch(
        "ardupilot_methodic_configurator.tempcal_imu._read_log", return_value=_LogInterpreter(tclr=False).read(messages)
    )


@pytest.mark.parametrize(
    ("temperature", "message"),
    [
        pytest.param(lambda _t: 25.0, "different temperatures", id="constant"),
        pytest.param(lambda t: 25.0 + 0.001 * (t % 7), "needs at least 10 C", id="only-sensor-noise"),
        pytest.param(lambda t: 25.0 + 0.045 * t, "needs at least 10 C", id="drift-of-nine-degrees"),
        # 10.0 degrees in the log, but the 2 s filter that the fit uses trims the range to about 9.5
        pytest.param(lambda t: 25.0 + 10.0 * t / 199, "needs at least 10 C", id="ten-degrees-before-the-filter"),
    ],
)
def test_log_with_too_little_temperature_variation_is_rejected_before_writing_results(tmp_path, temperature, message) -> None:
    """
    A fit that cannot be determined never replaces the results.

    GIVEN: A log whose temperature never changes, or only by sensor noise or a few degrees
    WHEN: The calibration runs
    THEN: It raises an error that explains the problem and, for a short range, the range that is needed
    AND: No results file is written
    """
    outfile = tmp_path / "results.param"

    with (
        _reading(_imu_messages(temperature)),
        pytest.raises(CalibrationError, match=message),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert not outfile.exists()


def test_log_with_a_sample_that_is_not_a_number_is_rejected_before_writing_results(tmp_path) -> None:
    """
    One invalid sample never replaces a good results file with one that cannot be read.

    GIVEN: A log whose temperature is fine but with one acceleration sample that is not a number
    AND: A results file from an earlier calibration
    WHEN: The calibration runs
    THEN: It raises an error that explains the problem
    AND: The earlier results file is untouched
    """
    outfile = tmp_path / "results.param"
    outfile.write_text("INS_TCAL1_ENABLE 1\n", encoding="utf-8")
    log = _imu_messages(lambda t: 20.0 + 0.1 * t, acc_x=lambda t: float("nan") if t == 50 else 0.0)

    with (
        _reading(log),
        pytest.raises(CalibrationError, match="not valid numbers"),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert outfile.read_text(encoding="utf-8") == "INS_TCAL1_ENABLE 1\n"


@pytest.mark.parametrize(
    ("span", "is_enough"),
    [
        pytest.param(MIN_TEMPERATURE_SPAN - 0.5, False, id="just-below"),
        pytest.param(MIN_TEMPERATURE_SPAN + 0.5, True, id="just-above"),
    ],
)
def test_temperature_range_is_checked_against_the_minimum_on_both_sides(span, *, is_enough) -> None:
    """
    The limit lets a log that covers enough temperature through and stops one that does not.

    GIVEN: Samples of one IMU whose temperature covers a little less, or a little more, than the minimum
    WHEN: The temperatures are checked
    THEN: The log is accepted only when it covers the minimum
    """
    data = IMUData()
    for i in range(50):
        data.add_accel(0, 20.0 + span * i / 49, i * 2.0, Vector3(0.0, 0.0, 0.0))
        data.add_gyro(0, 20.0 + span * i / 49, i * 2.0, Vector3(0.0, 0.0, 0.0))

    if is_enough:
        fit_temperature_calibration(data, Coefficients())
    else:
        with pytest.raises(CalibrationError, match="needs at least"):
            fit_temperature_calibration(data, Coefficients())


@pytest.mark.parametrize(
    ("lowest", "highest", "is_enough"),
    [
        # 4.45 is written as 4.5 and 14.45 as 14.4: the file would say 9.9 although the log covers exactly 10.0
        pytest.param(4.45, 14.45, False, id="rounds-to-9.9"),
        pytest.param(4.5, 14.5, True, id="exactly-10.0"),
        # 16.4 - 6.4 is 9.999999999999998 in floating point, and must not be refused for that
        pytest.param(6.4, 16.4, True, id="floating-point-noise"),
        # written as 20.0 and 30.0, so the file says 10.0, which the log analysis accepts
        pytest.param(20.0, 29.968, True, id="rounds-up-to-10.0"),
    ],
)
def test_temperature_range_is_checked_as_the_results_file_will_state_it(lowest, highest, *, is_enough) -> None:
    """
    A log is accepted when the range written to the results file reaches the minimum, and only then.

    GIVEN: Samples whose lowest and highest temperature round, as TMIN and TMAX are written, to a given range
    WHEN: The temperatures are checked
    THEN: The log is accepted if that written range reaches the minimum, and refused otherwise
    AND: A refusal states the written range
    """
    data = IMUData()
    for i, temperature in enumerate(np.linspace(lowest, highest, 50)):
        data.add_accel(0, float(temperature), i * 2.0, Vector3(0.0, 0.0, 0.0))
        data.add_gyro(0, float(temperature), i * 2.0, Vector3(0.0, 0.0, 0.0))

    if is_enough:
        fit_temperature_calibration(data, Coefficients())
    else:
        with pytest.raises(CalibrationError, match=r"covers only 9\.9 C"):
            fit_temperature_calibration(data, Coefficients())


def test_range_that_is_accepted_is_the_range_that_the_results_file_states(tmp_path) -> None:
    """
    What the calibration accepts is what the log analysis will accept afterwards.

    GIVEN: A log that can be calibrated
    WHEN: The calibration runs
    THEN: TMIN and TMAX in the results file are a range that reaches the minimum
    """
    outfile = tmp_path / "results.param"
    log = _imu_messages(lambda t: 25.0 + 0.0603 * t)

    with _reading(log):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    written = dict(
        line.split() for line in outfile.read_text(encoding="utf-8").splitlines() if "_TMIN" in line or "_TMAX" in line
    )
    assert round(float(written["INS_TCAL1_TMAX"]) - float(written["INS_TCAL1_TMIN"]), 1) >= MIN_TEMPERATURE_SPAN


@pytest.mark.parametrize(("imu", "device_id"), [(0, "INS_ACC_ID"), (3, "INS4_ACC_ID"), (4, "INS5_ACC_ID")])
def test_log_analysis_accepts_persisted_calibrations_at_the_minimum(tmp_path: Path, imu: int, device_id: str) -> None:
    """
    Log analysis recognizes the calibration produced for each IMU.

    GIVEN: Samples spanning ten degrees for a legacy or auxiliary IMU
    WHEN: The saved calibration parameters are read back as firmware floats and analyzed
    THEN: The IMU is recognized and the minimum span is accepted
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    samples = [_imu(imu, -16.4 + i * 2, i * 2.0) for i in range(6)]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])
    IMUfit(str(logfile), str(outfile), no_graph=True)

    parameters = {name: float(np.float32(par.value)) for name, par in ParDict.from_file(str(outfile)).items()}
    parameters[device_id] = 1.0
    context = LogAnalysisContext(parameters=parameters, configuration_steps={})
    outcomes = ImuLogAnalysis(LogData(), context).check_temperature_calibration()

    assert len(outcomes) == 1
    assert outcomes[0].value == pytest.approx(MIN_TEMPERATURE_SPAN)
    assert f"IMU {imu + 1}" in outcomes[0].message
    assert "meets the minimum" in outcomes[0].message


def test_log_whose_samples_have_no_time_between_them_is_rejected_before_writing_results(tmp_path) -> None:
    """
    A log with a stopped clock gets an explanation, not a traceback.

    GIVEN: A log whose samples all have the same time
    WHEN: The calibration runs
    THEN: It raises an error that explains the problem
    AND: No results file is written
    """
    outfile = tmp_path / "results.param"
    log = _imu_messages(lambda t: 20.0 + 0.1 * t, time_us=lambda _t: 5)

    with (
        _reading(log),
        pytest.raises(CalibrationError, match="without any time between them"),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert not outfile.exists()


def test_log_without_the_first_imu_is_calibrated(tmp_path) -> None:
    """
    A log does not need IMU 0 to be calibrated.

    GIVEN: A log with samples of IMU 1 only, covering enough temperature
    WHEN: The calibration runs
    THEN: The results file is written
    """
    outfile = tmp_path / "results.param"
    log = _imu_messages(lambda t: 20.0 + 0.1 * t, imu=1)

    with _reading(log):
        IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=True)

    assert "INS_TCAL2_ENABLE" in outfile.read_text(encoding="utf-8")


def _parm(name: str, value: float | str) -> SimpleNamespace:
    return SimpleNamespace(get_type=lambda: "PARM", Name=name, Value=value)


def _onboard_coefficients(group: str, **values: float) -> list[SimpleNamespace]:
    """All the coefficients that the firmware logs for an enabled calibration, zero unless given."""
    names = [f"{sensor}{order}_{axis}" for sensor in ("ACC", "GYR") for order in range(1, POLY_ORDER + 1) for axis in AXES]
    return [_parm(f"{group}_{name}", values.get(name, 0)) for name in names]


def _imu(imu: int, temperature: float, time_s: float, acc: tuple[float, float, float] = (0.0, 0.0, 9.8)) -> SimpleNamespace:
    return SimpleNamespace(
        get_type=lambda: "IMU",
        I=imu,
        T=temperature,
        TimeUS=int(time_s * 1e6),
        AccX=acc[0],
        AccY=acc[1],
        AccZ=acc[2],
        GyrX=0.0,
        GyrY=0.0,
        GyrZ=0.0,
    )


def _tclr(imu: int, sensor_type: int, temperature: float, time_s: float) -> SimpleNamespace:
    return SimpleNamespace(
        get_type=lambda: "TCLR", I=imu, SType=sensor_type, Temp=temperature, TimeUS=int(time_s * 1e6), X=1.0, Y=2.0, Z=3.0
    )


def test_interpreter_keeps_the_samples_of_each_imu_and_ignores_other_messages() -> None:
    """
    The samples go to the IMU that sent them.

    GIVEN: Messages of IMU 0 and 2, and a message of another kind
    WHEN: They are interpreted
    THEN: The samples are kept per IMU, and nothing is left out
    """
    other = SimpleNamespace(get_type=lambda: "GPS")
    messages = [_imu(0, 20.0, 0.0), other, _imu(2, 21.0, 1.0), _imu(0, 22.0, 2.0)]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert contents.data.IMUs() == [0, 2]
    assert list(contents.data.accel[0]["T"]) == [20.0, 22.0]
    assert not contents.warnings


def test_interpreter_ignores_unsupported_imus_and_says_so_once() -> None:
    """
    The user is warned when a log contains IMU instances beyond ArduPilot's calibration groups.

    GIVEN: A log with samples of IMUs 6 and 7
    WHEN: It is interpreted
    THEN: Nothing of them is kept and no error is raised
    AND: One warning names them
    """
    messages = [
        _imu(0, 20.0, 0.0),
        _imu(5, 20.0, 0.0),
        _imu(5, 21.0, 1.0),
        _imu(6, 21.0, 1.0),
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert contents.data.IMUs() == [0]
    assert contents.coefficients.enable == [0] * SUPPORTED_IMUS
    assert len(contents.warnings) == 1
    assert "IMU 6, 7" in contents.warnings[0]


def test_interpreter_ignores_the_parameters_of_imu_zero_instead_of_wrapping_around() -> None:
    """
    A parameter name that does not exist in the firmware is not stored in the last IMU.

    GIVEN: A parameter named INS_TCAL0_ENABLE
    WHEN: It is interpreted
    THEN: No IMU gets it
    """
    contents = _LogInterpreter(tclr=False).read([_parm("INS_TCAL0_ENABLE", 1)])

    assert contents.coefficients.enable == [0] * SUPPORTED_IMUS


def test_interpreter_removes_the_onboard_correction_only_while_it_is_enabled() -> None:
    """
    Samples taken with the onboard calibration on are corrected back to raw ones.

    GIVEN: An IMU with an onboard calibration that is enabled, and the same one disabled
    WHEN: A sample is interpreted
    THEN: The enabled one is corrected by the onboard polynomial and the disabled one is not
    """
    # the polynomial of the onboard correction, valid from 0 to 60 C
    parameters = [
        *_onboard_coefficients("INS_TCAL1", ACC1_X=1.0e6),
        _parm("INS_TCAL1_TMIN", 0),
        _parm("INS_TCAL1_TMAX", 60),
    ]
    enabled = [_parm("INS_TCAL1_ENABLE", 1), *parameters, _imu(0, 36.0, 0.0, (1.0, 0.0, 0.0))]
    disabled = [_parm("INS_TCAL1_ENABLE", 0), *parameters, _imu(0, 36.0, 0.0, (1.0, 0.0, 0.0))]

    with_correction = _LogInterpreter(tclr=False).read(enabled)
    without_correction = _LogInterpreter(tclr=False).read(disabled)

    assert without_correction.data.accel[0]["X"][0] == pytest.approx(1.0)
    assert with_correction.data.accel[0]["X"][0] != pytest.approx(1.0)


@pytest.mark.parametrize("scale_name", ["INS_ACCSCAL_X", "INS_ACC1SCAL_X"])
def test_imu_sample_uses_the_logged_accelerometer_scale_when_undoing_correction(scale_name: str) -> None:
    """Recover the drift in scaled IMU units even when the scale follows the sample."""
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 50),
        *_onboard_coefficients("INS_TCAL1", ACC1_X=SCALE_FACTOR),
        _parm("AHRS_ORIENTATION", 0),
        _parm("INS_ACC1_CALTEMP", 30),
        _parm("INS_GYR1_CALTEMP", 30),
        _imu(0, 40, 1),
        _parm(scale_name, 1.1),
    ]
    contents = _LogInterpreter(tclr=False).read(messages)
    assert contents.data.accel[0]["X"][0] == pytest.approx(11.0)


def test_interpreter_keeps_samples_interleaved_with_onboard_parameters() -> None:
    """
    Early samples can be recovered as soon as the onboard parameters are available.

    GIVEN: An enabled IMU with samples between its parameter rows and another IMU sampling alongside it
    WHEN: The log is interpreted
    THEN: Both sensors of each IMU retain their samples in time order, with the enabled correction undone
    """
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _imu(0, 35, 1),
        _imu(1, 21, 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 50),
        *_onboard_coefficients("INS_TCAL1", ACC1_X=1e6, GYR1_X=2e6)[:-1],
        _imu(0, 36, 2),
        _parm("INS_TCAL1_GYR3_Z", 0),
        _imu(0, 37, 3),
        _imu(1, 22, 3),
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert list(contents.data.accel[0]["time"]) == [1, 2, 3]
    assert list(contents.data.gyro[0]["time"]) == [1, 2, 3]
    assert contents.data.accel[0]["X"] == pytest.approx([0, 1, 2])
    assert contents.data.gyro[0]["X"] == pytest.approx([0, 2, 4])
    assert list(contents.data.accel[1]["T"]) == [21, 22]


def test_interpreter_waits_until_end_of_log_to_report_missing_onboard_parameters() -> None:
    """
    The missing parameter error accounts for parameter rows after the first sample.

    GIVEN: An enabled IMU whose TMIN arrives after a sample and whose TMAX never arrives
    WHEN: The log is interpreted
    THEN: The error identifies TMAX
    """
    messages = [_parm("INS_TCAL1_ENABLE", 1), _imu(0, 35, 1), _parm("INS_TCAL1_TMIN", 20)]

    with pytest.raises(CalibrationError, match="The log needs INS_TCAL1_TMAX"):
        _LogInterpreter(tclr=False).read(messages)


@pytest.mark.parametrize("last_parameter", ["AHRS_ORIENTATION", "INS_ACC1_CALTEMP", "INS_GYR1_CALTEMP"])
def test_held_imu_samples_use_late_orientation_and_calibration_temperatures(last_parameter: str) -> None:
    """
    Early and later samples from the same corrected IMU are restored consistently.

    GIVEN: A corrected IMU sample before the startup dump supplies orientation and one or both sensor baselines
    WHEN: The log is interpreted
    THEN: Both sensors of the early sample are rotated and corrected the same way as subsequent samples
    """
    context = {
        "AHRS_ORIENTATION": 4,
        "INS_ACC1_CALTEMP": 30,
        "INS_GYR1_CALTEMP": 32,
    }
    samples = [_imu(0, 40, time, (-1, -2, 3)) for time in (1, 2)]
    for sample in samples:
        sample.GyrX = -2
        sample.GyrY = -3
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 50),
        *_onboard_coefficients("INS_TCAL1", ACC1_X=1e6, GYR1_X=2e6),
        *(_parm(name, value) for name, value in context.items() if name != last_parameter),
        samples[0],
        _parm(last_parameter, context[last_parameter]),
        samples[1],
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert contents.data.accel[0]["X"] == pytest.approx([11, 11])
    assert contents.data.accel[0]["Y"] == pytest.approx([2, 2])
    assert contents.data.gyro[0]["X"] == pytest.approx([18, 18])
    assert contents.data.gyro[0]["Y"] == pytest.approx([3, 3])


def test_interpreter_uses_the_correction_in_effect_before_switching_to_learning() -> None:
    """
    Pending samples retain their correction when subsequent samples are already raw.

    GIVEN: Corrected samples await a missing startup baseline and the IMU switches to learning during the log
    WHEN: Samples on both sides of the transition are interpreted
    THEN: The enabled sample is corrected back to raw, and the learning sample is retained as recorded
    """
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 50),
        *_onboard_coefficients("INS_TCAL1", ACC1_X=1e6, GYR1_X=2e6),
        _imu(0, 40, 1),
        _parm("INS_TCAL1_ENABLE", 2),
        _parm("INS_TCAL1_ACC1_X", 10e6),
        _imu(0, 42, 2),
        _parm("INS_ACC1_CALTEMP", 30),
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert contents.data.accel[0]["X"] == pytest.approx([10, 0])
    assert list(contents.data.gyro[0]["time"]) == [1, 2]


def test_interpreter_rejects_missing_startup_calibration_after_capture_stops() -> None:
    """A post-transition row cannot stand in for a missing startup calibration value."""
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        # INS_TCAL1_TMAX is missing from the startup parameter dump.
        _imu(0, 40, 1),
        _parm("INS_TCAL1_ENABLE", 0),
        _parm("INS_TCAL1_TMAX", 50),
    ]

    with pytest.raises(CalibrationError, match="INS_TCAL1_TMAX"):
        _LogInterpreter(tclr=False).read(messages)


def test_interpreter_stops_capturing_an_imu_when_its_onboard_calibration_changes_state() -> None:
    """
    Samples from before and after the onboard calibration changed cannot be mixed.

    GIVEN: A log where the onboard calibration of IMU 0 is switched on after samples were taken
    WHEN: It is interpreted
    THEN: The later samples of IMU 0 are left out, and the other IMUs keep theirs
    """
    messages = [
        _parm("INS_TCAL1_ENABLE", 2),
        _imu(0, 20.0, 0.0),
        _imu(1, 20.0, 0.0),
        _parm("INS_TCAL1_ENABLE", 1),
        _imu(0, 21.0, 1.0),
        _imu(1, 21.0, 1.0),
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert len(contents.data.accel[0]["T"]) == 1
    assert len(contents.data.accel[1]["T"]) == 2


def test_interpreter_undoes_the_board_orientation() -> None:
    """
    The samples are in the frame of the sensor, as the onboard correction expects.

    GIVEN: A board that is rotated, and a sample
    WHEN: It is interpreted
    THEN: The sample is the one rotated back
    """
    expected = Vector3(1.0, 2.0, 3.0).rotate_by_inverse_id(4)
    contents = _LogInterpreter(tclr=False).read([_parm("AHRS_ORIENTATION", 4), _imu(0, 20.0, 0.0, (1.0, 2.0, 3.0))])

    assert contents.data.accel[0]["X"][0] == pytest.approx(expected.x)
    assert contents.data.accel[0]["Y"][0] == pytest.approx(expected.y)


@pytest.mark.parametrize("orientation", [-1, 0.5, 250])
def test_interpreter_refuses_an_orientation_that_does_not_exist(orientation: float) -> None:
    """
    An orientation that cannot be undone is a problem of the log, not of the code.

    GIVEN: A log with an AHRS_ORIENTATION that is not a rotation
    WHEN: A sample is interpreted
    THEN: It raises a CalibrationError that names the orientation
    """
    with pytest.raises(CalibrationError, match=f"Invalid AHRS_ORIENTATION: {orientation}"):
        _LogInterpreter(tclr=False).read([_parm("AHRS_ORIENTATION", orientation), _imu(0, 20.0, 0.0)])


def test_interpreter_reads_the_calibration_messages_only_in_tclr_mode() -> None:
    """
    The two kinds of log give samples in different messages.

    GIVEN: Calibration messages (TCLR) of accel and gyro, and IMU messages
    WHEN: They are interpreted in each mode
    THEN: TCLR mode keeps the TCLR samples of each sensor and ignores the IMU messages, and the normal mode the opposite
    """
    messages = [_tclr(0, 0, 20.0, 0.0), _tclr(0, 1, 21.0, 0.0), _tclr(0, 7, 22.0, 0.0), _imu(1, 20.0, 0.0)]

    tclr = _LogInterpreter(tclr=True).read(messages)
    normal = _LogInterpreter(tclr=False).read(messages)

    assert tclr.data.IMUs() == [0]
    assert list(tclr.data.accel[0]["T"]) == [20.0]
    assert list(tclr.data.gyro[0]["T"]) == [21.0]
    assert normal.data.IMUs() == [1]


@pytest.mark.parametrize(
    ("logged_instances", "expected_instances"),
    [((4,), (3,)), ((5, 6), (3, 4))],
)
def test_tclr_auxiliary_instances_match_their_ins_parameter_groups(
    logged_instances: tuple[int, ...], expected_instances: tuple[int, ...]
) -> None:
    """ArduPilot TCLR IDs for auxiliary IMUs are offset from INS4/INS5 parameter instances."""
    messages = [_tclr(instance, sensor, 20.0 + sensor, sensor) for instance in logged_instances for sensor in (0, 1)]

    contents = _LogInterpreter(tclr=True).read(messages)

    assert contents.data.IMUs() == list(expected_instances)


def test_tclr_auxiliary_calibration_writes_the_matching_parameter_group(tmp_path: Path) -> None:
    """The first auxiliary TCLR stream is calibrated using and saved to INS4 parameters."""
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    params = [
        _parm("INS4_TCAL_ENABLE", 1),
        _parm("INS4_TCAL_TMIN", 0),
        _parm("INS4_TCAL_TMAX", 65),
        *_onboard_coefficients("INS4_TCAL"),
    ]
    samples = [
        _tclr(4, sensor, temperature, i * 2.0 + sensor) for i, temperature in enumerate(range(20, 36, 3)) for sensor in (0, 1)
    ]
    _write_tempcal_log(logfile, [*params, *samples])

    IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(tclr=True))

    output = ParDict.from_file(str(outfile))
    assert output["INS4_TCAL_ENABLE"].value == 1
    assert "INS5_TCAL_ENABLE" not in output


@pytest.mark.parametrize("no_graph", [True, False])
def test_calibration_reports_the_imus_that_it_left_out(tmp_path, no_graph) -> None:
    """
    The caller learns which IMUs of the log were not calibrated.

    GIVEN: A log with a calibratable IMU and an unsupported sixth IMU
    WHEN: The calibration runs, with or without figures
    THEN: The results file has the first IMU only
    AND: The result warns about the sixth
    """
    outfile = tmp_path / "results.param"

    with _reading([*_imu_messages(lambda t: 20.0 + 0.1 * t), *_imu_messages(lambda t: 20.0 + 0.1 * t, imu=5)]):
        result = IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=no_graph, show_figures=lambda _figures: None)

    assert "INS_TCAL1_ENABLE" in outfile.read_text(encoding="utf-8")
    assert len(ParDict.from_file(str(outfile))) == 3 + 2 * POLY_ORDER * len(AXES)
    assert len(result.warnings) == 1
    assert "IMU 6" in result.warnings[0]


_DATAFLASH_HEADER = b"\xa3\x95"
_DATAFLASH_FORMAT_LAYOUT = struct.Struct("<BB4s16s64s")
_DATAFLASH_FORMAT_DEFINITION = (
    _DATAFLASH_HEADER + b"\x80" + _DATAFLASH_FORMAT_LAYOUT.pack(128, 89, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns")
)


def _dataflash_format(type_id: int, name: bytes, format_codes: bytes, columns: bytes, layout: struct.Struct) -> bytes:
    return _DATAFLASH_HEADER + b"\x80" + _DATAFLASH_FORMAT_LAYOUT.pack(type_id, layout.size + 3, name, format_codes, columns)


def _dataflash_log_without_gps(samples: int, imu_format: bytes = b"QB") -> bytes:
    """Build a minimal binary log holding IMU messages and no GPS message."""
    imu_fmt = _dataflash_format(129, b"IMU", imu_format, b"TimeUS,I", struct.Struct("<QB"))
    imu = b"".join(_DATAFLASH_HEADER + bytes([129]) + struct.pack("<QB", 1000 * i, 0) for i in range(samples))
    return _DATAFLASH_FORMAT_DEFINITION + imu_fmt + imu


def _write_tempcal_log(path: Path, messages: list[SimpleNamespace]) -> None:
    """Write calibration messages in the binary DataFlash format used by pymavlink."""
    formats = {
        "PARM": (129, b"QNff", b"TimeUS,Name,Value,Default", struct.Struct("<Q16sff")),
        "IMU": (130, b"QBfffffff", b"TimeUS,I,GyrX,GyrY,GyrZ,AccX,AccY,AccZ,T", struct.Struct("<QBfffffff")),
        "TCLR": (131, b"QBBffffI", b"TimeUS,I,SType,Temp,X,Y,Z,NSamp", struct.Struct("<QBBffffI")),
    }
    data = bytearray(_DATAFLASH_FORMAT_DEFINITION)
    for name, (type_id, format_codes, columns, layout) in formats.items():
        data.extend(_dataflash_format(type_id, name.encode(), format_codes, columns, layout))
    for message in messages:
        message_type = message.get_type()
        type_id, _, _, layout = formats[message_type]
        if message_type == "PARM":
            payload = layout.pack(0, message.Name.encode(), message.Value, 0)
        elif message_type == "TCLR":
            payload = layout.pack(message.TimeUS, message.I, message.SType, message.Temp, message.X, message.Y, message.Z, 1)
        else:
            payload = layout.pack(
                message.TimeUS,
                message.I,
                message.GyrX,
                message.GyrY,
                message.GyrZ,
                message.AccX,
                message.AccY,
                message.AccZ,
                message.T,
            )
        data.extend(_DATAFLASH_HEADER + bytes([type_id]) + payload)
    path.write_bytes(data)


_PREVIOUS_RESULTS = "INS_TCAL1_ENABLE 1\n"


def test_interleaved_startup_parameters_preserve_the_minimum_temperature_span(tmp_path: Path) -> None:
    """
    Early IMU samples can supply the cold end of a valid calibration.

    GIVEN: An enabled calibration log spanning exactly 10 C, with the coldest sample before the last coefficient
    WHEN: The user calibrates the log
    THEN: The entire temperature range is written to the results file
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    coefficients = _onboard_coefficients("INS_TCAL1")
    samples = [_imu(0, temp, i * 2.0) for i, temp in enumerate(range(20, 31, 2))]
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 50),
        *coefficients[:-1],
        samples[0],
        coefficients[-1],
        *samples[1:],
    ]
    _write_tempcal_log(logfile, messages)

    IMUfit(str(logfile), str(outfile), no_graph=True)

    params = ParDict.from_file(str(outfile))
    assert params["INS_TCAL1_TMIN"].value == 20
    assert params["INS_TCAL1_TMAX"].value == 30


def test_calibration_keeps_the_temperature_range_after_switching_to_learning(tmp_path: Path) -> None:
    """
    Switching to learning does not shorten a valid log.

    GIVEN: A binary log where onboard correction switches to learning before the log reaches a 10 C span
    WHEN: The user calibrates the log
    THEN: The calibration includes the hot end recorded in learning mode
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    samples = [_imu(0, temp, i * 2.0) for i, temp in enumerate(range(5, 46, 5))]
    messages = [
        _parm("AHRS_ORIENTATION", 0),
        _parm("INS_ACC1_CALTEMP", 35),
        _parm("INS_GYR1_CALTEMP", 35),
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 5),
        _parm("INS_TCAL1_TMAX", 45),
        *_onboard_coefficients("INS_TCAL1"),
        *samples[:2],
        _parm("INS_TCAL1_ENABLE", 2),
        *samples[2:],
    ]
    _write_tempcal_log(logfile, messages)

    IMUfit(str(logfile), str(outfile), no_graph=True)

    params = ParDict.from_file(str(outfile))
    assert params["INS_TCAL1_TMIN"].value == 5
    assert params["INS_TCAL1_TMAX"].value == 45


def test_clustered_imu_temperatures_leave_the_previous_calibration_intact(tmp_path: Path) -> None:
    """
    Widely separated endpoints do not make a cubic fit reliable.

    GIVEN: A log with four distinct float32 temperatures grouped around two endpoints 10 C apart
    WHEN: The user calibrates the IMU
    THEN: The fit is rejected and the user's previous results are preserved
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")
    temperatures = [30.0, 30.000002, 40.0, 40.000004] * 10
    samples = [_imu(0, temperature, i * 2.0, (0.01 * (1 + i % 2), 0.0, 9.8)) for i, temperature in enumerate(temperatures)]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    with pytest.raises(CalibrationError, match="reliable polynomial fit"):
        IMUfit(str(logfile), str(outfile), no_graph=True)

    assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS


def test_firmware_coefficient_overflow_leaves_the_previous_calibration_intact(tmp_path: Path) -> None:
    """
    Every fitted coefficient must fit in the flight controller's parameter type.

    GIVEN: A log with finite but corrupt accelerometer readings at well-spaced temperatures
    WHEN: The user calibrates the IMU
    THEN: Coefficients that would overflow in the firmware are rejected before replacing the previous results
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")
    samples = [
        _imu(0, temperature, i * 2.0, (1e35 * (temperature - 35), 0.0, 9.8)) for i, temperature in enumerate(range(20, 36, 3))
    ]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    with pytest.raises(CalibrationError, match="firmware"):
        IMUfit(str(logfile), str(outfile), no_graph=True)

    assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS


def test_calibrating_one_imu_preserves_existing_rows_for_the_other_imus(tmp_path: Path) -> None:
    """
    A new calibration replaces only the rows it generated.

    GIVEN: A results file with an earlier calibration for IMU 1 and IMU 2, and a log containing only IMU 2
    WHEN: The user calibrates from the log
    THEN: IMU 1's exact coefficient and comment survive and IMU 2 gets a single updated result
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    previous_coefficient = "INS_TCAL1_ACC1_X,0.000000123 # Keep the existing coefficient"
    outfile.write_text(f"{_PREVIOUS_RESULTS}{previous_coefficient}\nINS_TCAL2_TMIN\N{NO-BREAK SPACE},5.0\n", encoding="utf-16")
    assert ParDict.from_file(str(outfile))["INS_TCAL2_TMIN"].value == 5
    samples = [_imu(1, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    result = IMUfit(str(logfile), str(outfile), no_graph=True)

    params = ParDict.from_file(str(outfile))
    assert len(result.warnings) == 1
    assert "no data from IMU 1." in result.warnings[0]
    assert previous_coefficient in outfile.read_text(encoding="utf-8").splitlines()
    assert params["INS_TCAL1_ENABLE"].value == 1
    assert params["INS_TCAL2_ENABLE"].value == 1
    assert params["INS_TCAL2_TMIN"].value == 20


@pytest.mark.parametrize("separator", [",", " ", "\t", "\N{NO-BREAK SPACE},"])
def test_calibration_does_not_keep_offsets_measured_on_another_vehicle(tmp_path: Path, separator: str) -> None:
    """
    Uploading the results must not overwrite what the flight controller measured.

    GIVEN: A results file created from a vehicle template, with calibration temperatures and offsets for IMU 1 and IMU 2
    WHEN: The user calibrates from a log that contains only IMU 1
    THEN: The offsets and calibration temperatures of IMU 1 are gone and the rows of IMU 2 are kept
    AND: The user is warned that IMU 2's rows remain
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    fitted = ["INS_ACC1_CALTEMP", "INS_GYR1_CALTEMP", "INS_ACCOFFS_X", "INS_GYROFFS_Z"]
    kept = ["INS_ACC2_CALTEMP", "INS_ACC2OFFS_X", "INS_TCAL2_ENABLE"]
    outfile.write_text("".join(f"{name}{separator}0\n" for name in (*fitted, *kept)), encoding="utf-8")
    samples = [_imu(0, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    result = IMUfit(str(logfile), str(outfile), no_graph=True)

    params = ParDict.from_file(str(outfile))
    assert not set(fitted) & params.keys()
    assert set(kept) <= params.keys()
    assert params["INS_TCAL1_ENABLE"].value == 1
    assert len(result.warnings) == 1
    assert "no data from IMU 2." in result.warnings[0]


def test_calibration_warns_about_each_absent_imu_with_kept_rows(tmp_path: Path) -> None:
    """
    Any retained calibration row for an absent IMU is relevant to the next upload.

    GIVEN: Absent IMUs with only a disabled enable flag, an offset, a calibration temperature or a coefficient
    WHEN: The user calibrates the IMU present in the log
    THEN: The results retain those rows and warn about each absent IMU
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    kept_rows = ["INS_TCAL2_ENABLE,0", "INS_GYR3OFFS_Z,0.1", "INS4_ACC_CALTEMP,25", "INS5_TCAL_ACC1_X,0.2"]
    outfile.write_text("\n".join(kept_rows) + "\n", encoding="utf-8")
    samples = [_imu(0, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    result = IMUfit(str(logfile), str(outfile), no_graph=True)

    assert set(kept_rows) <= set(outfile.read_text(encoding="utf-8").splitlines())
    assert len(result.warnings) == 1
    assert "no data from IMU 2, 3, 4, 5." in result.warnings[0]


@pytest.mark.parametrize(
    ("retained_rows", "diagnostic", "line"),
    [
        ("INS_TCAL2_ENABLE,0\nINS_TCAL2_ENABLE,1\n", "Duplicated parameter", 3),
        ("INS_ACC2_CALTEMP,nan\n", "Non-finite parameter value", 2),
    ],
)
def test_calibration_rejects_malformed_retained_parameters_before_replacing_results(
    tmp_path: Path, retained_rows: str, diagnostic: str, line: int
) -> None:
    """
    A new result file must remain loadable by the parameter editor.

    GIVEN: An earlier result file with a malformed row for an IMU absent from the log
    WHEN: The user calibrates the IMU present in the log
    THEN: The error identifies the original file and line and the file is untouched
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    content = (_PREVIOUS_RESULTS + retained_rows).encode("utf-8")
    outfile.write_bytes(content)
    samples = [_imu(0, temp, i * 2.0) for i, temp in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    with pytest.raises(CalibrationError, match=rf"{diagnostic}.*results\.param line {line}"):
        IMUfit(str(logfile), str(outfile), no_graph=True)

    assert outfile.read_bytes() == content


def test_calibration_replaces_malformed_rows_for_the_imu_it_fits(tmp_path: Path) -> None:
    """
    A new calibration can repair rows it replaces.

    GIVEN: An earlier result file with duplicate and non-finite rows for the IMU in the log
    WHEN: The user calibrates that IMU
    THEN: The file loads with the newly fitted results
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS + "INS_TCAL1_ENABLE,0\nINS_TCAL1_TMIN,nan\n", encoding="utf-8")
    samples = [_imu(0, temp, i * 2.0) for i, temp in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    IMUfit(str(logfile), str(outfile), no_graph=True)

    params = ParDict.from_file(str(outfile))
    assert params["INS_TCAL1_ENABLE"].value == 1
    assert params["INS_TCAL1_TMIN"].value == 20


def test_unreadable_previous_results_file_is_named_in_the_error(tmp_path: Path) -> None:
    """
    The user is pointed to the file that has the problem.

    GIVEN: A log that can be calibrated and a previous results file that is not valid text
    WHEN: The user calibrates the IMU
    THEN: The error names the results file instead of blaming the log, and the file is untouched
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    content = b"INS_TCAL1_ENABLE 1\n" + b"# \xff\xfe\xfa\n"
    outfile.write_bytes(content)
    samples = [_imu(0, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    with pytest.raises(CalibrationError, match=r"results\.param could not be read"):
        IMUfit(str(logfile), str(outfile), no_graph=True)

    assert outfile.read_bytes() == content


def test_calibration_reads_and_writes_the_firmware_parameter_names_for_auxiliary_imus(tmp_path: Path) -> None:
    """
    Auxiliary IMUs can be calibrated when the firmware exposes their parameter groups.

    GIVEN: A log with samples from IMUs 4 and 5, and an active onboard linear gyro correction for IMU 4
    WHEN: The log is calibrated
    THEN: Both auxiliary groups get results and IMU 4's original drift is recovered
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    parameters = [
        _parm("INS4_TCAL_ENABLE", 1),
        _parm("INS4_TCAL_TMIN", 0),
        _parm("INS4_TCAL_TMAX", 65),
        _parm("INS4_GYR_CALTEMP", 40),
        *_onboard_coefficients("INS4_TCAL", GYR1_X=10_000),
        _parm("INS5_TCAL_ENABLE", 2),
    ]
    samples = [_imu(imu, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3)) for imu in (3, 4)]
    _write_tempcal_log(logfile, [*parameters, *samples])

    result = IMUfit(str(logfile), str(outfile), no_graph=True)

    assert not result.warnings
    params = ParDict.from_file(str(outfile))
    assert params["INS4_TCAL_ENABLE"].value == params["INS5_TCAL_ENABLE"].value == 1
    assert params["INS4_TCAL_GYR1_X"].value == pytest.approx(10_000)
    assert "INS_TCAL4_ENABLE" not in params


@pytest.mark.parametrize(
    ("gyro_min", "expected_bounds"),
    [(34, None), (26.125, (26.2, 39.9))],
    ids=["overlap-too-small", "shared-bounds-rounded-inward"],
)
def test_tclr_calibration_requires_ten_degrees_where_both_sensors_have_data(
    tmp_path: Path, gyro_min: float, expected_bounds: tuple[float, float] | None
) -> None:
    """
    Both sensors must support the temperature range applied by the flight controller.

    GIVEN: Accelerometer and gyro fit samples that each span at least 10 C over differing ranges
    WHEN: The user runs the TCLR calibration
    THEN: A narrow overlap is rejected and a sufficient overlap is written as the common usable range
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")
    accel = np.linspace(20.0, 39.9375, 6)
    gyro = np.linspace(gyro_min, 48.0, 6)
    samples = [
        _tclr(0, sensor, temp, i * 2.0 + sensor)
        for i, pair in enumerate(zip(accel, gyro, strict=True))
        for sensor, temp in enumerate(pair)
    ]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    if expected_bounds is None:
        with pytest.raises(CalibrationError, match="overlap"):
            IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(tclr=True))
        assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS
    else:
        IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(tclr=True))
        params = ParDict.from_file(str(outfile))
        assert (params["INS_TCAL1_TMIN"].value, params["INS_TCAL1_TMAX"].value) == expected_bounds


def test_tclr_accepts_an_exact_ten_degree_overlap_logged_as_float32(tmp_path: Path) -> None:
    """
    The binary representation of a temperature must not cost a tenth of a degree.

    GIVEN: A log whose float32 temperatures go from 20.1 C to 30.1 C, which float32 stores slightly above both values
    WHEN: The user runs the TCLR calibration
    THEN: The calibration is accepted and states the logged limits
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    samples = [
        _tclr(0, sensor, temp, i * 2.0 + sensor)
        for i, temp in enumerate(np.linspace(20.1, 30.1, 6).tolist())
        for sensor in (0, 1)
    ]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(tclr=True))

    params = ParDict.from_file(str(outfile))
    assert (params["INS_TCAL1_TMIN"].value, params["INS_TCAL1_TMAX"].value) == (20.1, 30.1)


def test_tclr_plots_the_new_correction_within_the_saved_limits(tmp_path: Path) -> None:
    """
    The plots show the same correction outside the measured overlap as the flight controller.

    GIVEN: A TCLR log with linear drift and overlapping but different temperature ranges
    WHEN: The user plots the new calibration
    THEN: The accel correction stays at its lower limit and the gyro correction at its upper limit
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    shown: list[list[Figure]] = []
    samples = []
    for i, accel_temp in enumerate(range(20, 41, 4)):
        for sensor, temp in enumerate((accel_temp, accel_temp + 4)):
            sample = _tclr(0, sensor, temp, i * 2.0 + sensor)
            sample.X = temp - 35
            samples.append(sample)
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])

    IMUfit(str(logfile), str(outfile), show_figures=shown.append, options=FitOptions(tclr=True))

    for figure, outside, boundary in zip(shown[0], (-1, 0), (-2, 1), strict=True):
        lines = {line.get_label(): np.asarray(line.get_ydata(), dtype=float) for line in figure.axes[0].lines}
        correction = lines["Uncorrected X"] - lines["Offline fit (X)"]
        assert correction[outside] == pytest.approx(correction[boundary])


def test_tclr_reports_different_imu_instances_even_when_the_sensor_counts_match(tmp_path: Path) -> None:
    """
    TCLR calibration requires an accelerometer and a gyroscope for the same IMU.

    GIVEN: A log with equal sensor counts but accelerometer and gyroscope samples from different IMUs
    WHEN: The user calibrates the log
    THEN: The error explains the instance mismatch before writing any results
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    samples = [_tclr(sensor, sensor, temp, i * 2.0) for i, temp in enumerate((20.0, 35.0)) for sensor in (0, 1)]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])
    with pytest.raises(CalibrationError, match="different IMUs"):
        IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(tclr=True))
    assert not outfile.exists()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        pytest.param(b"", "damaged or is not an ArduPilot log|could not be processed", id="empty-file"),
        pytest.param(bytes(range(256)) * 16, "no usable IMU data", id="not-a-log"),
        pytest.param(
            _dataflash_log_without_gps(5, imu_format=b"QJ"), "damaged or is not an ArduPilot log", id="bad-format-character"
        ),
        pytest.param(None, "could not be used", id="missing-file"),
    ],
)
def test_damaged_log_is_reported_as_a_calibration_error_and_leaves_the_results_untouched(tmp_path, content, message) -> None:
    """
    Whatever is wrong with the log, the caller gets one kind of error and its old results are safe.

    GIVEN: A log that is empty, is not a log, has a damaged format description, or does not exist
    AND: A results file from an earlier calibration
    WHEN: The calibration runs
    THEN: It raises a CalibrationError with an explanation, and nothing else
    AND: The earlier results file is untouched
    """
    logfile = tmp_path / "log.bin"
    if content is not None:
        logfile.write_bytes(content)
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")

    with pytest.raises(CalibrationError, match=message) as error:
        IMUfit(str(logfile), str(outfile), no_graph=True)

    assert error.type is CalibrationError
    assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS


@pytest.mark.parametrize("fast_index", ["0", "1"])
def test_log_is_closed_when_pymavlink_fails_to_open_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_index: str
) -> None:
    """
    A failed opening leaves nothing open, so the log file can be moved or deleted afterwards.

    GIVEN: pymavlink opens the log file and then fails while reading its format descriptions
    WHEN: The log is opened
    THEN: The file and its memory map are closed
    AND: The failure is reported as a CalibrationError
    """
    if fast_index == "1" and not dfindexer.available:
        pytest.skip("pymavlink's native indexer is unavailable")
    monkeypatch.setenv("PYMAVLINK_FAST_INDEX", fast_index)
    path = tmp_path / "log.bin"
    path.write_bytes(_dataflash_log_without_gps(5, imu_format=b"QJ"))
    readers: list[DFReader.DFReader_binary] = []
    original_init = DFReader.DFReader_binary.__init__

    def remember_reader(reader: DFReader.DFReader_binary, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        readers.append(reader)
        original_init(reader, *args, **kwargs)

    monkeypatch.setattr(DFReader.DFReader_binary, "__init__", remember_reader)
    try:
        with pytest.raises(CalibrationError) as error:
            _open_log(str(path), None)
        assert readers[0].filehandle.closed
        assert readers[0].data_map.closed
        path.rename(path.with_suffix(".bad"))
        assert "Unsupported format char" in str(error.value)
    finally:
        readers.clear()
        gc.collect()  # Allow pytest to clean up on Windows even if the regression returns.


@pytest.mark.parametrize(("field", "value"), [("I", 0.0), ("T", "35"), ("TimeUS", "0")])
def test_interpreter_reports_malformed_sample_fields(field: str, value: float | str) -> None:
    """
    Bad IMU field types produce a calibration error with the field name.

    GIVEN: A decoded IMU sample with a malformed instance or temperature field
    WHEN: The log is interpreted
    THEN: The error identifies the field
    """
    sample = _imu(0, 35.0, 0)
    setattr(sample, field, value)
    with pytest.raises(CalibrationError, match=f"IMU message has an invalid {field} field"):
        _LogInterpreter(tclr=False).read([sample])


@pytest.mark.parametrize("name", ["AHRS_ORIENTATION", "INS_TCAL1_ENABLE", "INS_TCAL1_TMIN"])
def test_interpreter_reports_malformed_parameter_values(name: str) -> None:
    """
    A parameter whose value is not a number is reported by name.

    GIVEN: A log whose parameter format is damaged, so a value is text
    WHEN: The log is interpreted
    THEN: The error identifies the parameter, and parameters that the calibration does not use are ignored
    """
    interpreter = _LogInterpreter(tclr=False)
    interpreter.read([_parm("SCHED_LOOP_RATE", "text")])
    with pytest.raises(CalibrationError, match=f"invalid value for the {name} parameter"):
        interpreter.read([_parm(name, "text")])


def test_interpreter_reports_a_non_text_parameter_name() -> None:
    """
    Malformed parameter names produce a calibration error.

    GIVEN: A decoded PARM message whose Name field is an array
    WHEN: The log is interpreted
    THEN: The error identifies the Name field
    """
    message = SimpleNamespace(get_type=lambda: "PARM", Name=array("h", [1, 2]), Value=0)

    with pytest.raises(CalibrationError, match="PARM message has an invalid Name field"):
        _LogInterpreter(tclr=False).read([message])


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        ("INS_TCAL1_ENABLE", float("nan"), "INS_TCAL1_ENABLE"),
        ("INS_TCAL1_ENABLE", 0.5, "INS_TCAL1_ENABLE"),
        ("INS_TCAL1_TMIN", float("nan"), "INS_TCAL1_TMIN"),
        ("INS_TCAL1_TMIN", float("inf"), "INS_TCAL1_TMIN"),
        ("INS_TCAL1_TMIN", 65, "INS_TCAL1_TMIN.*INS_TCAL1_TMAX"),
    ],
)
def test_interpreter_rejects_invalid_values_after_a_valid_onboard_calibration(name: str, value: float, error: str) -> None:
    """
    A damaged parameter update cannot turn a valid onboard calibration into an invalid correction.

    GIVEN: Complete valid onboard parameters followed by a bad parameter row
    WHEN: A sample is interpreted
    THEN: The calibration error identifies the invalid parameter or temperature limits
    """
    messages = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 20),
        _parm("INS_TCAL1_TMAX", 60),
        *_onboard_coefficients("INS_TCAL1"),
        _parm(name, value),
        _imu(0, 35, 1),
    ]

    with pytest.raises(CalibrationError, match=error):
        _LogInterpreter(tclr=False).read(messages)


def test_two_logged_temperatures_cannot_gain_coverage_from_smoothing(tmp_path: Path) -> None:
    """
    The cubic fit needs raw temperature measurements across the span.

    GIVEN: A log recorded at 10 Hz with two temperature plateaus
    WHEN: The user calibrates the IMU
    THEN: The intermediate averages from smoothing cannot make the calibration pass
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")
    samples = [_imu(0, 20.0 if i < 50 else 40.0, i / 10) for i in range(100)]
    _write_tempcal_log(logfile, [_parm("AHRS_ORIENTATION", 0), *samples])
    with pytest.raises(CalibrationError, match="different temperatures"):
        IMUfit(str(logfile), str(outfile), no_graph=True)
    assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS


@pytest.mark.parametrize(
    ("mode", "parameters", "missing"),
    [
        ("undo", [("INS_TCAL1_TMIN", 0)], "INS_TCAL1_TMAX"),
        ("undo", [("INS_TCAL1_TMAX", 65)], "INS_TCAL1_TMIN"),
        ("undo", [("INS_TCAL1_TMIN", 0), ("INS_TCAL1_TMAX", 65)], "INS_TCAL1_ACC2_X"),
        ("online", [], "INS_ACC1_CALTEMP"),
    ],
)
def test_calibration_identifies_missing_required_log_parameters(
    tmp_path: Path, mode: str, parameters: list[tuple[str, float]], missing: str
) -> None:
    """
    Incomplete calibration parameters are diagnosed before fitting.

    GIVEN: A log missing a limit for an enabled correction, or the accelerometer baseline for an online fit
    WHEN: The user runs the calibration
    THEN: The missing parameter is named and previous results stay intact
    """
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    outfile.write_text(_PREVIOUS_RESULTS, encoding="utf-8")
    params = [
        _parm("INS_TCAL1_ENABLE", int(mode == "undo")),
        *(row for row in _onboard_coefficients("INS_TCAL1", GYR1_X=500) if row.Name != "INS_TCAL1_ACC2_X"),
        *(_parm(name, value) for name, value in parameters),
    ]
    samples = [_imu(0, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    _write_tempcal_log(logfile, [*params, *samples])
    with pytest.raises(CalibrationError, match=missing):
        IMUfit(str(logfile), str(outfile), no_graph=True, options=FitOptions(online=mode == "online"))
    assert outfile.read_text(encoding="utf-8") == _PREVIOUS_RESULTS


@pytest.mark.parametrize("tclr", [False, True])
def test_only_raw_tclr_samples_need_logged_gyro_offsets(tmp_path: Path, *, tclr: bool) -> None:
    """IMU records already have static offsets removed, while TCLR needs them for the overlay."""
    logfile = tmp_path / "bench.bin"
    outfile = tmp_path / "results.param"
    shown: list[list[Figure]] = []
    params = [
        _parm("INS_TCAL1_ENABLE", 1),
        _parm("INS_TCAL1_TMIN", 0),
        _parm("INS_TCAL1_TMAX", 65),
        _parm("INS_GYR1_CALTEMP", 25),
        _parm("INS_ACC1_CALTEMP", 25),
        *_onboard_coefficients("INS_TCAL1"),
    ]
    samples = [_imu(0, temperature, i * 2.0) for i, temperature in enumerate(range(20, 36, 3))]
    if tclr:
        samples = [_tclr(0, sensor, s.T, i * 2.0) for i, s in enumerate(samples) for sensor in (0, 1)]
    _write_tempcal_log(logfile, [*params, *samples])
    result = IMUfit(str(logfile), str(outfile), show_figures=shown.append, options=FitOptions(log_parm=True, tclr=tclr))
    assert [len(figures) for figures in shown] == [2]
    assert len(shown[0][0].axes[0].lines) == (6 if tclr else 9)
    assert len(shown[0][1].axes[0].lines) == 9
    assert any("gyro offsets" in warning for warning in result.warnings) == tclr


def test_failed_plot_save_leaves_no_stale_calibration_graphs(tmp_path: Path) -> None:
    """
    Graph exports cannot mix two different calibrations.

    GIVEN: Existing graphs and a new calibration whose second plot cannot be saved
    WHEN: The user runs the calibration
    THEN: Parameters are written, a warning is reported, and neither old graph can be exported
    """
    outfile = tmp_path / "results.param"
    plots = [tmp_path / name for name in ("tempcal_gyro.png", "tempcal_acc.png")]
    for plot in plots:
        plot.write_bytes(b"old")
    with (
        _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)),
        patch.object(Figure, "savefig", side_effect=[None, OSError("disk full")]),
    ):
        result = IMUfit(str(tmp_path / "log.bin"), str(outfile), figpath=str(tmp_path), show_figures=lambda _figures: None)
    assert outfile.is_file()
    assert result.warnings
    assert all(not plot.exists() for plot in plots)


@pytest.mark.parametrize(
    ("show_figures", "figpath"),
    [
        pytest.param(MagicMock(side_effect=RuntimeError("window failed")), None, id="window-cannot-be-opened"),
        pytest.param(lambda _figures: None, "missing-folder", id="graph-cannot-be-saved"),
    ],
)
def test_figure_problems_are_warnings_because_the_results_are_already_written(tmp_path, show_figures, figpath) -> None:
    """
    A problem with the graphs never invalidates a calibration that is already written.

    GIVEN: A log that can be calibrated and figures that cannot be shown, or saved
    WHEN: The calibration runs
    THEN: The results file is written
    AND: The result carries a warning that explains the problem, and nothing is raised
    """
    outfile = tmp_path / "results.param"
    log = _imu_messages(lambda t: 20.0 + 0.1 * t)

    with _reading(log):
        result = IMUfit(
            str(tmp_path / "log.bin"),
            str(outfile),
            figpath=str(tmp_path / figpath) if figpath else None,
            show_figures=show_figures,
        )

    assert "INS_TCAL1_ENABLE" in outfile.read_text(encoding="utf-8")
    assert len(result.warnings) == 1
    assert "could not be drawn, saved or shown" in result.warnings[0]


def test_command_line_shows_both_calibration_plots(tmp_path: Path) -> None:
    """Given a valid log, a calibration without a GUI displays both completed plots through pyplot."""
    with (
        _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)),
        patch.object(plt, "figure") as register,
        patch.object(plt, "show") as show,
    ):
        result = IMUfit(str(tmp_path / "log.bin"), str(tmp_path / "results.param"))

    assert result == CalibrationResult()
    gyro, accel = (call.args[0] for call in register.call_args_list)
    assert gyro.axes[0].get_title().endswith("Gyro (deg/s)")
    assert accel.axes[0].get_title().endswith("Accel (m/s^2)")
    show.assert_called_once_with()


def test_successful_calibration_shows_the_figures_and_has_no_warnings(tmp_path) -> None:
    """
    A calibration without problems tells the caller there is nothing to report.

    GIVEN: A log that can be calibrated
    WHEN: The calibration runs with a GUI that shows the figures
    THEN: The results file is written and the GUI receives the gyro and accel figures
    AND: The result has no warnings
    """
    shown: list[list[Figure]] = []

    with _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)):
        result = IMUfit(
            str(tmp_path / "log.bin"), str(tmp_path / "results.param"), figpath=str(tmp_path), show_figures=shown.append
        )

    assert result == CalibrationResult()
    assert [len(figures) for figures in shown] == [2]
    assert (tmp_path / "results.param").exists()
    assert (tmp_path / "tempcal_gyro.png").is_file()
    assert (tmp_path / "tempcal_acc.png").is_file()


def test_calibration_plots_translate_their_titles_and_legends(tmp_path: Path) -> None:
    """
    Results plots use the selected application language.

    GIVEN: The application can translate each plot label
    WHEN: The user displays the calibration results
    THEN: The title, sensor legend, and temperature legend are translated
    """
    labels = {
        "Gyro (deg/s)": "Gyroscope traduit",
        "Accel (m/s^2)": "Accéléromètre traduit",
        "Uncorrected {axis}": "Non corrigé {axis}",
        "Temperature (°C)": "Température (°C)",
    }
    shown: list[list[Figure]] = []
    with (
        _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)),
        patch("ardupilot_methodic_configurator.tempcal_imu._", side_effect=lambda text: labels.get(text, text)),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(tmp_path / "results.param"), show_figures=shown.append)
    gyro, accel = shown[0]
    assert gyro.axes[0].get_title().endswith(labels["Gyro (deg/s)"])
    assert accel.axes[0].get_title().endswith(labels["Accel (m/s^2)"])
    assert gyro.axes[0].lines[0].get_label() == "Non corrigé X"
    assert gyro.axes[1].lines[0].get_label() == labels["Temperature (°C)"]


def test_error_in_the_code_itself_is_not_disguised_as_a_damaged_log(tmp_path) -> None:
    """
    Only what a damaged log can cause becomes a CalibrationError.

    GIVEN: A bug that raises a TypeError while the log is read
    WHEN: The calibration runs
    THEN: The TypeError reaches the caller, so it gets noticed and fixed
    """
    with (
        patch("ardupilot_methodic_configurator.tempcal_imu._read_log", side_effect=TypeError("bug")),
        pytest.raises(TypeError, match="bug"),
    ):
        IMUfit(str(tmp_path / "log.bin"), str(tmp_path / "results.param"))


def test_options_of_the_command_line_cannot_be_passed_by_position(tmp_path) -> None:
    """
    Swapping two adjacent flags cannot go unnoticed.

    GIVEN: The old call style, with the flags after the file names
    WHEN: The calibration is called with them by position
    THEN: Python refuses the call
    """
    with pytest.raises(TypeError):
        IMUfit(str(tmp_path / "log.bin"), str(tmp_path / "results.param"), True, False)  # type: ignore[call-arg, arg-type]  # ty: ignore[too-many-positional-arguments]  # noqa: FBT003  # pylint: disable=too-many-function-args


def test_command_line_passes_its_options_and_reports_the_warnings(caplog) -> None:
    """
    The command line maps its flags to the options of the calibration and shows what it warns about.

    GIVEN: A command line with --online and --tclr, and a calibration that finishes with a warning
    WHEN: The command line tool runs
    THEN: The calibration receives those options
    AND: The warning is logged and the tool does not exit with an error
    """
    calibration = MagicMock(return_value=CalibrationResult(warnings=("graphs failed",)))

    with (
        patch("sys.argv", ["tempcal_imu.py", "--online", "--tclr", "--no-graph", "log.bin"]),
        patch("ardupilot_methodic_configurator.tempcal_imu.IMUfit", calibration),
        caplog.at_level("WARNING"),
    ):
        main()

    assert calibration.call_args.kwargs["options"] == FitOptions(log_parm=False, online=True, tclr=True)
    assert calibration.call_args.kwargs["no_graph"] is True
    assert "graphs failed" in caplog.text


def test_figures_are_drawn_for_imus_with_gaps_in_their_numbers() -> None:
    """
    The figure has one panel per IMU, whatever the IMU numbers are.

    GIVEN: A log with IMU 0 and IMU 2 only
    WHEN: The figure is drawn
    THEN: It has one panel for each of them, titled with its IMU number
    """
    time = np.arange(5.0)
    samples = {imu: {"time": time, "T": time + 20.0, "X": time} for imu in (0, 2)}

    figure = _draw_figure(samples, lambda imu: [("X", samples[imu]["X"], "-")], "Gyro", 2, Figure, None)

    titles = [ax.get_title() for ax in figure.get_axes() if ax.get_title()]
    assert titles == ["IMU[0] Gyro", "IMU[2] Gyro"]


def test_command_line_reports_an_unusable_log_without_a_traceback() -> None:
    """
    The command line tool exits cleanly on an unusable log.

    GIVEN: A log that cannot be calibrated from
    WHEN: The command line tool runs
    THEN: It exits with status 1
    """
    with (
        patch("sys.argv", ["tempcal_imu.py", "log.bin"]),
        patch("ardupilot_methodic_configurator.tempcal_imu.IMUfit", side_effect=CalibrationError("no data")),
        pytest.raises(SystemExit) as exit_info,
    ):
        main()

    assert exit_info.value.code == 1


def test_binary_log_without_gps_is_opened_without_reading_every_message(tmp_path) -> None:
    """
    The reading starts, with its progress, as soon as the log is indexed.

    GIVEN: A binary log without any GPS message, as recorded on a bench
    WHEN: The log is opened for calibration
    THEN: No message is parsed while opening it
    AND: All messages can then be read with their TimeUS
    """
    logfile = tmp_path / "bench.bin"
    logfile.write_bytes(_dataflash_log_without_gps(50))

    with patch.object(DFReader.DFReader_binary, "recv_msg", return_value=None) as recv_msg:
        close_log(_open_log(str(logfile), None))
    recv_msg.assert_not_called()

    log = _open_log(str(logfile), None)
    try:
        times = []
        while (message := log.recv_match(type=["IMU"])) is not None:
            times.append(message.TimeUS)
    finally:
        close_log(log)

    assert times == [1000 * i for i in range(50)]


if __name__ == "__main__":
    unittest.main()
