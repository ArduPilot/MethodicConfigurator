#!/usr/bin/env python3

"""
Tests for the tempcal_imu.py file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# pylint: disable=too-many-lines

import os
import struct
import tempfile
import unittest
from collections.abc import Callable, Generator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from matplotlib import pyplot as plt
from matplotlib.figure import Figure
from pymavlink import DFReader
from pymavlink.rotmat import Vector3

from ardupilot_methodic_configurator.backend_bin_log import close_log
from ardupilot_methodic_configurator.log_analysis.data_model_availability_imu import _TCAL_MIN_REQUIRED_SPREAD
from ardupilot_methodic_configurator.tempcal_imu import (
    AXES,
    MIN_TEMPERATURE_SPAN,
    POLY_ORDER,
    PROGRESS_DONE,
    CalibrationError,
    CalibrationResult,
    Coefficients,
    FitOptions,
    IMUData,
    IMUfit,
    _check_enough_temperatures,
    _draw_figure,
    _LogInterpreter,
    _open_log,
    constrain,
    generate_calibration_file,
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
        assert self.c.enable == [0, 0, 0]
        assert self.c.tmin == [-100, -100, -100]
        assert self.c.tmax == [-100, -100, -100]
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


@pytest.fixture
def temp_output_file() -> Generator[str, None, None]:
    """Fixture to create a temporary output file."""
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        pass
    # closed before use: Windows cannot replace a file that is still open
    yield tmp.name
    # Clean up after test
    if os.path.exists(tmp.name):
        os.unlink(tmp.name)


def test_generate_calibration_file(temp_output_file) -> None:  # pylint: disable=redefined-outer-name
    """Test generating calibration file."""
    # Create mock IMUData
    data = IMUData()

    # Add some test data
    for t in range(20, 41):  # Temperature range 20-40
        data.add_accel(0, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))

    # Create initial coefficients
    c = Coefficients()

    # Call function
    _new_c, _clog = generate_calibration_file(temp_output_file, None, data, c, online=False)

    # Check file was created
    assert os.path.exists(temp_output_file)

    # Check file content
    with open(temp_output_file, encoding="utf-8") as f:
        content = f.read()
        # Check basic params are present
        assert "INS_TCAL1_ENABLE 1" in content
        assert "INS_TCAL1_TMIN 20.0" in content
        assert "INS_TCAL1_TMAX 40.0" in content
        # Check coefficients are present
        for p in range(POLY_ORDER):
            for axis in AXES:
                assert f"INS_TCAL1_ACC{p + 1}_{axis}" in content
                assert f"INS_TCAL1_GYR{p + 1}_{axis}" in content


def test_figures_for_a_gui_do_not_create_pyplot_windows(tmp_path) -> None:
    """
    A GUI gets figures that it can show in its own windows.

    GIVEN: Calibration data and a figure factory that does not use pyplot
    WHEN: The figures are generated
    THEN: Both are returned and saved, and pyplot manages no window
    """
    data = IMUData()
    for t in range(20, 41):
        data.add_accel(0, t, t - 19, Vector3(t * 0.1, t * 0.2, t * 0.3))
        data.add_gyro(0, t, t - 19, Vector3(t * 0.01, t * 0.02, t * 0.03))
    c, clog = generate_calibration_file(str(tmp_path / "results.param"), None, data, Coefficients(), online=False)
    plt.close("all")

    gyro = generate_tempcal_gyro_figures(str(tmp_path), data, c, clog, 1, log_parm=False, new_figure=Figure)
    accel = generate_tempcal_accel_figures(str(tmp_path), data, c, clog, 1, log_parm=False, new_figure=Figure)

    assert isinstance(gyro, Figure)
    assert isinstance(accel, Figure)
    assert not plt.get_fignums()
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
    assert "INS_TCAL1_GYR3_Z" in content
    assert 200 in progress
    assert 210 in progress


def test_progress_only_goes_forward_and_ends_when_the_figures_are_shown(tmp_path) -> None:
    """
    A progress bar can trust what the calibration reports.

    GIVEN: A log that can be calibrated and a GUI that shows the figures
    WHEN: The calibration runs and reports its progress
    THEN: The reported values never go back
    AND: The last one is PROGRESS_DONE, which tells the GUI that the calibration is finished
    AND: Nothing is reported above it
    """
    progress: list[int] = []

    with _reading(_imu_messages(lambda t: 20.0 + 0.1 * t)):
        IMUfit(
            str(tmp_path / "log.bin"),
            str(tmp_path / "results.param"),
            progress_callback=progress.append,
            show_figures=lambda _figures: None,
        )

    assert progress == sorted(progress)
    assert progress[-1] == PROGRESS_DONE
    assert PROGRESS_DONE not in progress[:-1]
    assert max(progress) == PROGRESS_DONE


def test_failed_calibration_keeps_previous_results_file(tmp_path) -> None:
    """
    A failed fit does not damage the existing results file.

    GIVEN: A results file from an earlier calibration
    WHEN: The polynomial fit fails
    THEN: The file keeps its content and no temporary file is left behind
    """
    outfile = tmp_path / "results.param"
    outfile.write_text("INS_TCAL1_ENABLE 1\n", encoding="utf-8")
    data = IMUData()
    data.add_accel(0, 25.0, 1.0, Vector3(1.0, 2.0, 3.0))
    data.add_gyro(0, 25.0, 1.0, Vector3(0.1, 0.2, 0.3))

    with patch("numpy.polyfit", side_effect=ValueError("fit failed")), pytest.raises(ValueError, match="fit failed"):
        generate_calibration_file(str(outfile), None, data, Coefficients(), online=False)

    assert outfile.read_text(encoding="utf-8") == "INS_TCAL1_ENABLE 1\n"
    assert list(tmp_path.iterdir()) == [outfile]


@patch("matplotlib.pyplot.show")
def test_generate_tempcal_figures_without_figpath(mock_show) -> None:  # noqa: ARG001 # pylint: disable=unused-argument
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

    # Test generating figures without figpath (should not call savefig)
    with patch("matplotlib.pyplot.savefig") as mock_savefig:
        generate_tempcal_gyro_figures(None, data, c, c, 1, log_parm=False)
        generate_tempcal_accel_figures(None, data, c, c, 1, log_parm=False)

        # Check savefig was not called
        assert mock_savefig.call_count == 0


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

    # Test generating figures with log_parm=True
    with patch("matplotlib.pyplot.savefig"), patch("matplotlib.pyplot.show"):
        generate_tempcal_gyro_figures(None, data, c, clog, 1, log_parm=True)
        generate_tempcal_accel_figures(None, data, c, clog, 1, log_parm=True)
        # No assertions needed - just verifying it doesn't crash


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

    # Test generating figures with multiple IMUs
    with patch("matplotlib.pyplot.savefig"), patch("matplotlib.pyplot.show"):
        generate_tempcal_gyro_figures(None, data, c, c, 2, log_parm=False)
        generate_tempcal_accel_figures(None, data, c, c, 2, log_parm=False)
        # No assertions needed - just verifying it doesn't crash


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
        data.add_accel(0, 20.0 + span * i / 49, float(i), Vector3(0.0, 0.0, 0.0))
        data.add_gyro(0, 20.0 + span * i / 49, float(i), Vector3(0.0, 0.0, 0.0))

    if is_enough:
        _check_enough_temperatures(data)
    else:
        with pytest.raises(CalibrationError, match="needs at least"):
            _check_enough_temperatures(data)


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
        data.add_accel(0, float(temperature), float(i), Vector3(0.0, 0.0, 0.0))
        data.add_gyro(0, float(temperature), float(i), Vector3(0.0, 0.0, 0.0))

    if is_enough:
        _check_enough_temperatures(data)
    else:
        with pytest.raises(CalibrationError, match=r"covers only 9\.9 C"):
            _check_enough_temperatures(data)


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


def test_minimum_range_agrees_with_the_one_the_log_analysis_asks_for() -> None:
    """
    The calibration and the log analysis cannot disagree about how much temperature is enough.

    GIVEN: The minimum range of this module and the one of the log analysis of IMU temperature calibrations
    WHEN: They are compared
    THEN: They are equal
    """
    assert MIN_TEMPERATURE_SPAN == _TCAL_MIN_REQUIRED_SPREAD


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


def _parm(name: str, value: float) -> SimpleNamespace:
    return SimpleNamespace(get_type=lambda: "PARM", Name=name, Value=value)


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


def test_interpreter_ignores_a_fourth_imu_and_says_so_once() -> None:
    """
    The firmware has the parameters of three IMUs only, so a fourth is not calibrated.

    GIVEN: A log with samples and onboard calibration parameters of a fourth IMU, and of a fifth
    WHEN: It is interpreted
    THEN: Nothing of them is kept and no error is raised
    AND: One warning names them
    """
    messages = [
        _imu(0, 20.0, 0.0),
        _imu(3, 20.0, 0.0),
        _imu(3, 21.0, 1.0),
        _imu(4, 21.0, 1.0),
        _parm("INS_TCAL4_ENABLE", 1),
        _parm("INS_TCAL4_TMIN", 5),
    ]

    contents = _LogInterpreter(tclr=False).read(messages)

    assert contents.data.IMUs() == [0]
    assert contents.coefficients.enable == [0, 0, 0]
    assert len(contents.warnings) == 1
    assert "IMU 4, 5" in contents.warnings[0]


def test_interpreter_ignores_the_parameters_of_imu_zero_instead_of_wrapping_around() -> None:
    """
    A parameter name that does not exist in the firmware is not stored in the last IMU.

    GIVEN: A parameter named INS_TCAL0_ENABLE
    WHEN: It is interpreted
    THEN: No IMU gets it
    """
    contents = _LogInterpreter(tclr=False).read([_parm("INS_TCAL0_ENABLE", 1)])

    assert contents.coefficients.enable == [0, 0, 0]


def test_interpreter_removes_the_onboard_correction_only_while_it_is_enabled() -> None:
    """
    Samples taken with the onboard calibration on are corrected back to raw ones.

    GIVEN: An IMU with an onboard calibration that is enabled, and the same one disabled
    WHEN: A sample is interpreted
    THEN: The enabled one is corrected by the onboard polynomial and the disabled one is not
    """
    # the polynomial of the onboard correction, valid from 0 to 60 C
    parameters = [
        _parm("INS_TCAL1_ACC1_X", 1.0e6),
        _parm("INS_TCAL1_GYR1_X", 0.0),
        _parm("INS_TCAL1_TMIN", 0),
        _parm("INS_TCAL1_TMAX", 60),
    ]
    enabled = [_parm("INS_TCAL1_ENABLE", 1), *parameters, _imu(0, 36.0, 0.0, (1.0, 0.0, 0.0))]
    disabled = [_parm("INS_TCAL1_ENABLE", 0), *parameters, _imu(0, 36.0, 0.0, (1.0, 0.0, 0.0))]

    with_correction = _LogInterpreter(tclr=False).read(enabled)
    without_correction = _LogInterpreter(tclr=False).read(disabled)

    assert without_correction.data.accel[0]["X"][0] == pytest.approx(1.0)
    assert with_correction.data.accel[0]["X"][0] != pytest.approx(1.0)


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


def test_interpreter_refuses_an_orientation_that_does_not_exist() -> None:
    """
    An orientation that cannot be undone is a problem of the log, not of the code.

    GIVEN: A log with an AHRS_ORIENTATION that is not a rotation
    WHEN: A sample is interpreted
    THEN: It raises a CalibrationError that names the orientation
    """
    with pytest.raises(CalibrationError, match="Invalid AHRS_ORIENTATION: 250"):
        _LogInterpreter(tclr=False).read([_parm("AHRS_ORIENTATION", 250), _imu(0, 20.0, 0.0)])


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


@pytest.mark.parametrize("no_graph", [True, False])
def test_calibration_reports_the_imus_that_it_left_out(tmp_path, no_graph) -> None:
    """
    The caller learns which IMUs of the log were not calibrated.

    GIVEN: A log with a calibratable IMU and a fourth IMU
    WHEN: The calibration runs, with or without figures
    THEN: The results file has the first IMU only
    AND: The result warns about the fourth
    """
    outfile = tmp_path / "results.param"

    with _reading([*_imu_messages(lambda t: 20.0 + 0.1 * t), *_imu_messages(lambda t: 20.0 + 0.1 * t, imu=3)]):
        result = IMUfit(str(tmp_path / "log.bin"), str(outfile), no_graph=no_graph, show_figures=lambda _figures: None)

    assert "INS_TCAL1_ENABLE" in outfile.read_text(encoding="utf-8")
    assert "INS_TCAL4_ENABLE" not in outfile.read_text(encoding="utf-8")
    assert len(result.warnings) == 1
    assert "IMU 4" in result.warnings[0]


def _dataflash_log_without_gps(samples: int, imu_format: bytes = b"QB") -> bytes:
    """Build a minimal binary log holding IMU messages and no GPS message."""
    header = b"\xa3\x95"
    fmt_layout = "<BB4s16s64s"
    fmt_fmt = header + bytes([128]) + struct.pack(fmt_layout, 128, 89, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns")
    imu_fmt = header + bytes([128]) + struct.pack(fmt_layout, 129, 12, b"IMU", imu_format, b"TimeUS,I")
    imu = b"".join(header + bytes([129]) + struct.pack("<QB", 1000 * i, 0) for i in range(samples))
    return fmt_fmt + imu_fmt + imu


_PREVIOUS_RESULTS = "INS_TCAL1_ENABLE 1\n"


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


def test_log_is_closed_when_pymavlink_fails_to_open_it(tmp_path) -> None:
    """
    A failed opening leaves nothing open, so the log file can be moved or deleted afterwards.

    GIVEN: pymavlink opens the log file and then fails while reading its format descriptions
    WHEN: The log is opened
    THEN: The file and its memory map are closed
    AND: The failure is reported as a CalibrationError
    """
    file_handle, memory_map = MagicMock(), MagicMock()

    def open_then_fail(self, *_args, **_kwargs) -> None:
        self.filehandle, self.data_map = file_handle, memory_map
        msg = "Unsupported format char"
        raise Exception(msg)  # pylint: disable=broad-exception-raised  # the bare Exception that pymavlink raises

    with (
        patch.object(DFReader.DFReader_binary, "__init__", open_then_fail),
        pytest.raises(CalibrationError, match="damaged or is not an ArduPilot log"),
    ):
        _open_log(str(tmp_path / "log.bin"), None)

    file_handle.close.assert_called_once_with()
    memory_map.close.assert_called_once_with()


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
        result = IMUfit(str(tmp_path / "log.bin"), str(tmp_path / "results.param"), show_figures=shown.append)

    assert result == CalibrationResult()
    assert [len(figures) for figures in shown] == [2]
    assert (tmp_path / "results.param").exists()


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

    figure = _draw_figure(samples, lambda imu: [("X", samples[imu]["X"])], "Gyro", 2, Figure, None)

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
