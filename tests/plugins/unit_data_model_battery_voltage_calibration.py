#!/usr/bin/env python3

"""
Unit tests for the battery monitor plugin's voltage calibration.

These tests cover the guards that refuse or flag a calibration,
and staging the result in the configuration step's parameter table.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Iterator
from itertools import count
from math import nan
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.internationalization import translations_in_every_language
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import (
    FRESH_READING_WAIT_S,
    BatteryMonitorDataModel,
    FlightControllerValuesChangedError,
    VoltageCalibrationProposal,
    format_voltage,
)

# pylint: disable=redefined-outer-name

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "ardupilot_methodic_configurator"
MODEL_MODULE = "ardupilot_methodic_configurator.plugins.data_model_battery_monitor"

# A time long after the test clock's first checks, for tests that control the post-upload wait
T0 = 1_000_000.0


def answer_reads(fc: FlightController, read: Callable[[str], float | None]) -> None:
    """Make fetch_param() answer with read(), writing the cache like the real backend does."""

    def fetch_param(name: str, timeout: int = 5) -> float | None:  # noqa: ARG001 # pylint: disable=unused-argument
        value = read(name)
        if value is not None:
            fc.fc_parameters[name] = float(value)
        return value

    cast("MagicMock", fc.fetch_param).side_effect = fetch_param


@pytest.fixture(autouse=True)
def readings_settle_between_checks() -> Iterator[None]:
    """
    Let the post-upload wait for a fresh reading pass between any two checks.

    Every check records the voltage parameters and the first one starts the wait; tests that need the wait
    patch time_monotonic themselves.
    """
    clock = count(start=0.0, step=10.0)
    with patch(f"{MODEL_MODULE}.time_monotonic", side_effect=lambda: next(clock)):
        yield


@pytest.fixture
def flight_controller() -> MagicMock:
    """A connected FC with an analog voltage-and-current monitor reporting 12.00 V with BATT_VOLT_MULT 10.1."""
    fc = MagicMock(spec=FlightController)
    fc.master = MagicMock()
    fc.fc_parameters = {"BATT_MONITOR": 4, "BATT_VOLT_MULT": 10.1, "BATT_OPTIONS": 0}
    fc.is_battery_monitoring_enabled.return_value = True
    fc.request_periodic_battery_status.return_value = (True, "")
    fc.get_battery_statuses.return_value = ({0: (12.0, 1.5)}, "")
    answer_reads(fc, fc.fc_parameters.get)
    return fc


@pytest.fixture
def parameter_editor() -> MagicMock:
    """A parameter editor whose current step holds BATT_VOLT_MULT with the FC's value."""
    editor = MagicMock()
    editor.current_step_parameters = {
        "BATT_VOLT_MULT": ArduPilotParameter(
            "BATT_VOLT_MULT", Par(10.1, "From the power module datasheet"), metadata={}, fc_value=10.1
        ),
    }
    return editor


@pytest.fixture
def model(flight_controller: MagicMock, parameter_editor: MagicMock) -> BatteryMonitorDataModel:
    """A battery monitor model able to calibrate battery 1."""
    return BatteryMonitorDataModel(flight_controller, parameter_editor)


class TestCalibrationAvailability:
    """Calibration is offered only for analog monitors whose multiplier is editable in this step."""

    @pytest.mark.parametrize("monitor", [3, 4, 25, 28])
    def test_analog_monitors_can_be_calibrated(self, model: BatteryMonitorDataModel, monitor: int) -> None:
        """
        Analog voltage monitors scale a pin voltage by BATT_VOLT_MULT.

        GIVEN: BATT_MONITOR is an analog voltage type
        WHEN: The model is asked whether calibration applies
        THEN: No reason is returned
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = monitor
        assert model.get_voltage_calibration_unavailable_reason(0) == ""

    @pytest.mark.parametrize("monitor", [5, 7, 8, 9, 21])
    def test_monitors_without_multiplier_explain_why_calibration_does_not_apply(
        self, model: BatteryMonitorDataModel, monitor: int
    ) -> None:
        """
        Monitors without a voltage multiplier cannot be calibrated here.

        GIVEN: BATT_MONITOR is a type such as DroneCAN or I2C
        WHEN: The model is asked whether calibration applies
        THEN: The reason names the monitor type and the types that can be calibrated
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = monitor
        reason = model.get_voltage_calibration_unavailable_reason(0)
        assert f"BATT_MONITOR is {monitor}" in reason
        assert "no voltage multiplier" in reason
        assert "3, 4, 25 and 28" in reason

    def test_current_only_monitor_has_no_voltage_to_calibrate(self, model: BatteryMonitorDataModel) -> None:
        """
        Analog current-only monitors have a VOLT_MULT parameter but measure no voltage.

        GIVEN: BATT_MONITOR is 31, Analog Current Only
        WHEN: The model is asked whether calibration applies
        THEN: The reason says it measures current only
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = 31
        assert "measures current only" in model.get_voltage_calibration_unavailable_reason(0)

    def test_resistance_compensated_voltage_cannot_be_calibrated(self, model: BatteryMonitorDataModel) -> None:
        """
        With BATT_OPTIONS bit 6 the reported voltage includes resistance compensation.

        GIVEN: BATT_OPTIONS has bit 6 set, alone or with other bits
        WHEN: The model is asked whether calibration applies
        THEN: The reason asks the user to clear bit 6 first, and other bits do not block calibration
        """
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 64 + 1
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert "Bit 6 of BATT_OPTIONS" in model.get_voltage_calibration_unavailable_reason(0)
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 1
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 1.0):
            assert "Bit 6" not in model.get_voltage_calibration_unavailable_reason(0)
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 1.0 + FRESH_READING_WAIT_S):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""

    def test_clearing_resting_voltage_bit_waits_for_a_new_reading(self, model: BatteryMonitorDataModel) -> None:
        """
        Readings sent while bit 6 was set are resistance-compensated and must not be used.

        GIVEN: BATT_OPTIONS bit 6 was set when calibration was first checked
        WHEN: The bit is cleared on the FC
        THEN: Calibration waits for a reading taken without it
        """
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 64
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert "Bit 6 of BATT_OPTIONS" in model.get_voltage_calibration_unavailable_reason(0)
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            assert "Waiting for a voltage reading" in model.get_voltage_calibration_unavailable_reason(0)

    def test_first_look_at_another_battery_after_an_upload_waits(self, model: BatteryMonitorDataModel) -> None:
        """
        Every enabled battery is tracked, not only the one selected.

        GIVEN: Two analog batteries, and battery 1 was checked before an upload
        WHEN: BATT2_VOLT_MULT changes on the FC and battery 2 is checked for the first time
        THEN: Calibration of battery 2 waits for a new reading
        """
        model.flight_controller.fc_parameters.update({"BATT2_MONITOR": 3, "BATT2_VOLT_MULT": 11.0})
        model.parameter_editor.current_step_parameters["BATT2_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT2_VOLT_MULT", Par(11.0), metadata={}, fc_value=11.0
        )
        model.get_voltage_calibration_unavailable_reason(1)  # first look, settled long before T0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""
        model.flight_controller.fc_parameters["BATT2_VOLT_MULT"] = 11.5
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            assert "Waiting for a voltage reading" in model.get_voltage_calibration_unavailable_reason(1)

    def test_voltage_change_is_remembered_when_the_step_is_reloaded(
        self, flight_controller: MagicMock, parameter_editor: MagicMock
    ) -> None:
        """
        Reloading the step creates a new model, which must not forget a multiplier change seconds ago.

        GIVEN: A model saw BATT_VOLT_MULT before an upload
        WHEN: The multiplier changes and the step is reloaded with a new model at once
        THEN: The new model still waits for a fresh reading
        """
        first = BatteryMonitorDataModel(flight_controller, parameter_editor)
        first.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert first.get_voltage_calibration_unavailable_reason(0) == ""
        flight_controller.fc_parameters["BATT_VOLT_MULT"] = 10.3525
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            reloaded = BatteryMonitorDataModel(flight_controller, parameter_editor)
            assert "Waiting for a voltage reading" in reloaded.get_voltage_calibration_unavailable_reason(0)

    def test_first_look_waits_for_a_fresh_reading(self, model: BatteryMonitorDataModel) -> None:
        """
        A change made just before the plugin first looks cannot be told apart, so the first look also waits.

        GIVEN: The model has never seen this flight controller's voltage parameters
        WHEN: Calibration is first checked, and again three seconds later
        THEN: It waits at first, then becomes available
        """
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            reason = model.get_voltage_calibration_unavailable_reason(0)
            assert "Waiting for a voltage reading" in reason
            assert "changed" not in reason  # nothing is known to have changed on a first look
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + FRESH_READING_WAIT_S):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""

    def test_zero_multiplier_cannot_be_calibrated(self, model: BatteryMonitorDataModel) -> None:
        """
        A multiplier of zero makes the FC report no voltage, so no reading will ever arrive.

        GIVEN: BATT_VOLT_MULT is 0 on the FC, the AD7091R5 default
        WHEN: The model is asked whether calibration applies
        THEN: The reason says to set the multiplier from the sensor's documentation first
        """
        model.flight_controller.fc_parameters.update({"BATT_MONITOR": 28, "BATT_VOLT_MULT": 0.0})
        reason = model.get_voltage_calibration_unavailable_reason(0)
        assert "BATT_VOLT_MULT is 0 on the flight controller" in reason
        assert "documentation" in reason

    @pytest.mark.parametrize(
        ("name", "fc_value", "new_value"),
        [
            ("BATT_VLT_OFFSET", 0.0, "0.3"),
            ("BATT_VOLT_PIN", 2, "13"),
            ("BATT_MONITOR", 4, "28"),
            ("BATT_I2C_BUS", 0, "1"),
        ],
    )
    def test_pending_voltage_pin_or_offset_change_must_be_uploaded_first(
        self, model: BatteryMonitorDataModel, name: str, fc_value: float, new_value: str
    ) -> None:
        """
        The reading uses the FC's sensor settings; a different staged value would be uploaded with the new multiplier.

        GIVEN: The table also holds the battery's monitor type, I2C bus, voltage pin or offset
        WHEN: Its new value differs from the FC, and then matches it
        THEN: Calibration asks to upload it first, and is allowed once it matches
        """
        model.flight_controller.fc_parameters[name] = fc_value
        parameter = ArduPilotParameter(name, Par(fc_value), metadata={}, fc_value=fc_value)
        model.parameter_editor.current_step_parameters[name] = parameter  # type: ignore[union-attr]
        assert model.get_voltage_calibration_unavailable_reason(0) == ""

        parameter.set_new_value(new_value)
        reason = model.get_voltage_calibration_unavailable_reason(0)
        assert name in reason
        assert "Upload it first" in reason

    @pytest.mark.parametrize("name", ["BATT_VLT_OFFSET", "BATT_VOLT_PIN", "BATT_MONITOR"])
    def test_sensor_setting_without_fc_value_must_be_uploaded_first(self, model: BatteryMonitorDataModel, name: str) -> None:
        """
        A row the download did not include cannot be compared with the FC, so its file value may differ unnoticed.

        GIVEN: The table holds the battery's monitor type, voltage pin or offset, but has no FC value for it
        WHEN: The model is asked whether calibration is available
        THEN: The reason names the row and asks to upload it or download the parameters again
        """
        model.parameter_editor.current_step_parameters[name] = ArduPilotParameter(  # type: ignore[union-attr]
            name, Par(0.3), metadata={}, fc_value=None
        )
        reason = model.get_voltage_calibration_unavailable_reason(0)
        assert name in reason
        assert "no flight controller value" in reason

    def test_readings_from_before_an_upload_are_not_used(self, model: BatteryMonitorDataModel) -> None:
        """
        A reading scaled with the old multiplier must not be paired with the uploaded one.

        GIVEN: Calibration is available
        WHEN: BATT_VOLT_MULT changes on the FC after an upload
        THEN: Calibration waits until every cached reading is newer than the change
        """
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""
        model.flight_controller.fc_parameters["BATT_VOLT_MULT"] = 10.3525
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            assert "Waiting for a voltage reading" in model.get_voltage_calibration_unavailable_reason(0)
            with pytest.raises(ValueError, match="Waiting for a voltage reading"):
                model.propose_voltage_multiplier(0, 12.3)
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5 + FRESH_READING_WAIT_S):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""

    def test_disabled_monitor_cannot_be_calibrated(self, model: BatteryMonitorDataModel) -> None:
        """
        Disabled monitor cannot be calibrated.

        GIVEN: BATT_MONITOR is 0
        WHEN: The model is asked whether calibration applies
        THEN: The reason says monitoring is disabled.
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = 0
        assert "disabled" in model.get_voltage_calibration_unavailable_reason(0)

    def test_disconnected_fc_cannot_be_calibrated(self, model: BatteryMonitorDataModel, flight_controller: MagicMock) -> None:
        """
        Disconnected FC cannot be calibrated.

        GIVEN: No FC is connected
        WHEN: The model is asked whether calibration applies
        THEN: The reason asks the user to connect.
        """
        flight_controller.master = None
        assert "Connect" in model.get_voltage_calibration_unavailable_reason(0)

    def test_missing_fc_multiplier_is_reported(self, model: BatteryMonitorDataModel) -> None:
        """
        Missing fc multiplier is reported.

        GIVEN: The FC has no BATT_VOLT_MULT parameter
        WHEN: The model is asked whether calibration applies
        THEN: The reason names the missing parameter.
        """
        del model.flight_controller.fc_parameters["BATT_VOLT_MULT"]
        assert "has no BATT_VOLT_MULT" in model.get_voltage_calibration_unavailable_reason(0)

    def test_multiplier_missing_from_step_table_is_reported(self, model: BatteryMonitorDataModel) -> None:
        """
        Multiplier missing from step table is reported.

        GIVEN: The step's parameter table does not contain BATT_VOLT_MULT
        WHEN: The model is asked whether calibration applies
        THEN: The reason asks the user to add it to the table.
        """
        model.parameter_editor.current_step_parameters.clear()  # type: ignore[union-attr]
        assert "not in this step's parameter table" in model.get_voltage_calibration_unavailable_reason(0)

    def test_model_without_parameter_editor_cannot_calibrate(self, flight_controller: MagicMock) -> None:
        """
        Model without parameter editor cannot calibrate.

        GIVEN: A model created without a parameter editor
        WHEN: The model is asked whether calibration applies
        THEN: A reason is returned instead of an error.
        """
        assert BatteryMonitorDataModel(flight_controller).get_voltage_calibration_unavailable_reason(0)

    def test_forced_multiplier_is_not_editable(self, model: BatteryMonitorDataModel) -> None:
        """
        Forced multiplier is not editable.

        GIVEN: BATT_VOLT_MULT is forced by the configuration step
        WHEN: The model is asked whether calibration applies
        THEN: The reason says it is not editable.
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_VOLT_MULT", Par(10.1), fc_value=10.1, forced_par=Par(10.1)
        )
        assert "not editable" in model.get_voltage_calibration_unavailable_reason(0)

    def test_second_battery_uses_its_own_parameters(self, model: BatteryMonitorDataModel) -> None:
        """
        Second battery uses its own parameters.

        GIVEN: BATT2 is a DroneCAN monitor and battery 1 is analog
        WHEN: The model is asked about battery 2
        THEN: The reason refers to BATT2_MONITOR, and the multiplier name is BATT2_VOLT_MULT.
        """
        model.flight_controller.fc_parameters["BATT2_MONITOR"] = 8
        assert "BATT2_MONITOR is 8" in model.get_voltage_calibration_unavailable_reason(1)
        assert model.get_voltage_multiplier_parameter_name(1) == "BATT2_VOLT_MULT"


class TestFreshReadingAfterLiveRead:
    """A live read of the voltage parameters starts the wait for a fresh reading only if a value really changed."""

    def test_float32_value_from_a_live_read_does_not_start_a_new_wait(self, model: BatteryMonitorDataModel) -> None:
        """
        A live read stores the exact float32 the FC sends, which differs slightly from the downloaded text value.

        GIVEN: Calibration is available with BATT_VOLT_MULT 10.1 from the download
        WHEN: A live read replaces it with the float32 value 10.100000381469727
        THEN: Calibration stays available without another wait for a fresh reading
        """
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""
        model.flight_controller.fc_parameters["BATT_VOLT_MULT"] = 10.100000381469727
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""

    def test_parameter_appearing_on_the_fc_still_waits(self, model: BatteryMonitorDataModel) -> None:
        """
        A value missing before and present now is a change, whatever its value.

        GIVEN: Calibration is available and BATT_VLT_OFFSET was not in the download
        WHEN: BATT_VLT_OFFSET appears on the FC
        THEN: Calibration waits for a fresh reading
        """
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            assert model.get_voltage_calibration_unavailable_reason(0) == ""
        model.flight_controller.fc_parameters["BATT_VLT_OFFSET"] = 0.0
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + 0.5):
            assert "Waiting for a voltage reading" in model.get_voltage_calibration_unavailable_reason(0)


class TestMonitorSpecificGuards:
    """Calibration availability for monitor types and options that need special handling."""

    def test_i2c_bus_without_fc_value_does_not_block_calibration(self, model: BatteryMonitorDataModel) -> None:
        """
        The AD7091R5 uses a fixed bus and has no I2C bus parameter, although the step adds that row for I2C sensors.

        GIVEN: An AD7091R5 monitor, and a BATT_I2C_BUS row that the FC has no value for
        WHEN: The model is asked whether calibration is available
        THEN: Calibration is available
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = 28
        model.parameter_editor.current_step_parameters["BATT_I2C_BUS"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_I2C_BUS", Par(0), metadata={}, fc_value=None
        )
        assert model.get_voltage_calibration_unavailable_reason(0) == ""

    def test_internal_use_only_battery_cannot_be_calibrated(self, model: BatteryMonitorDataModel) -> None:
        """
        The FC sends no BATTERY_STATUS for a battery reserved for internal use, so no reading will arrive.

        GIVEN: Bit 8 of BATT_OPTIONS is set on the FC
        WHEN: The model is asked whether calibration applies
        THEN: The reason names the bit, instead of waiting for a reading
        """
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 1 << 8
        reason = model.get_voltage_calibration_unavailable_reason(0)
        assert "Bit 8 of BATT_OPTIONS" in reason
        assert "internal use only" in reason


class TestVoltageCalibrationProposal:
    """The proposal starts from the FC's multiplier and flags results that need confirmation."""

    def test_user_gets_before_and_after_values_from_live_reading(self, model: BatteryMonitorDataModel) -> None:
        """
        User gets before and after values from live reading.

        GIVEN: The FC reports 12.0 V with BATT_VOLT_MULT 10.1
        WHEN: The user enters a multimeter reading of 12.3 V
        THEN: The proposal shows 10.1 -> 10.3525 with no warnings.
        """
        proposal = model.propose_voltage_multiplier(0, 12.3)

        assert proposal.parameter_name == "BATT_VOLT_MULT"
        assert proposal.reported_voltage == 12.0
        assert proposal.old_value_text == "10.1"
        assert proposal.new_value_text == "10.3525"
        assert proposal.warnings == []

    @pytest.mark.parametrize(
        "failure", [None, TimeoutError("Timeout waiting for parameter BATT_VOLT_MULT"), OSError("serial port closed")]
    )
    def test_multiplier_that_cannot_be_read_from_fc_is_refused(
        self, model: BatteryMonitorDataModel, failure: Exception | None
    ) -> None:
        """
        The calibration base is read from the FC, so a failed read stops it.

        GIVEN: The FC does not answer a read of BATT_VOLT_MULT, or the link fails
        WHEN: A multiplier is proposed
        THEN: A ValueError asks to check the connection
        """
        model.flight_controller.fetch_param.side_effect = failure or (lambda name, timeout=5: None)  # type: ignore[attr-defined]  # noqa: ARG005
        with pytest.raises(ValueError, match="Could not read BATT_"):
            model.propose_voltage_multiplier(0, 12.3)

    def test_stale_downloaded_multiplier_is_not_used(self, model: BatteryMonitorDataModel) -> None:
        """
        After a failed readback the cached multiplier can be older than the FC's.

        GIVEN: The FC uses 10.5, but the last download says 10.1
        WHEN: A multiplier is proposed
        THEN: It is refused, the cache and the row's FC value are updated, and calibration waits for a new reading
        """
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        fc_parameters = model.flight_controller.fc_parameters
        answer_reads(model.flight_controller, lambda name: 10.5 if name == "BATT_VOLT_MULT" else fc_parameters[name])
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            model.get_voltage_calibration_unavailable_reason(0)
            with pytest.raises(ValueError, match=r"BATT_VOLT_MULT on the flight controller is 10\.5, not 10\.1"):
                model.propose_voltage_multiplier(0, 12.3)
            assert model.flight_controller.fc_parameters["BATT_VOLT_MULT"] == 10.5
            row = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
            assert row.is_different_from_fc  # the table's 10.1 is no longer hidden as equal to the FC
            assert "Waiting for a voltage reading" in model.get_voltage_calibration_unavailable_reason(0)

    @pytest.mark.parametrize(("name", "cached", "live"), [("BATT_VLT_OFFSET", 0.0, 0.3), ("BATT_VOLT_PIN", 2, 13)])
    def test_sensor_settings_changed_since_the_download_are_read_from_fc(
        self, model: BatteryMonitorDataModel, name: str, cached: float, live: float
    ) -> None:
        """
        After a failed readback the cached pin or offset can differ from what produced the reading.

        GIVEN: The last download and the table row agree, but the FC now uses another value
        WHEN: A multiplier is proposed
        THEN: It is refused, the cache is updated, and the message names the parameter
        """
        fc_parameters = model.flight_controller.fc_parameters
        fc_parameters[name] = cached
        row = ArduPilotParameter(name, Par(cached, ""), metadata={}, fc_value=cached)
        model.parameter_editor.current_step_parameters[name] = row  # type: ignore[union-attr]
        answer_reads(model.flight_controller, lambda parameter: live if parameter == name else fc_parameters[parameter])
        with pytest.raises(ValueError, match=f"{name} on the flight controller is {format_voltage(live)}"):
            model.propose_voltage_multiplier(0, 12.3)
        assert fc_parameters[name] == live
        # The row now holds the FC's value, so its stale table value must be uploaded before calibrating
        assert row._fc_value == live  # pylint: disable=protected-access
        assert "Upload it first" in model.get_voltage_calibration_unavailable_reason(0)

    def test_row_changed_before_a_failed_read_is_reported_as_changed(self, model: BatteryMonitorDataModel) -> None:
        """
        A row updated by an earlier read must still be refreshed in the table when a later read fails.

        GIVEN: The FC now uses BATT_VLT_OFFSET 0.3 instead of the downloaded 0.0, and then stops answering
        WHEN: A multiplier is proposed
        THEN: The refusal says the multiplier could not be read, and is the kind that refreshes the table
        AND: The offset's cache and row FC value hold the value read
        """
        fc_parameters = model.flight_controller.fc_parameters
        fc_parameters["BATT_VLT_OFFSET"] = 0.0
        row = ArduPilotParameter("BATT_VLT_OFFSET", Par(0.0), metadata={}, fc_value=0.0)
        model.parameter_editor.current_step_parameters["BATT_VLT_OFFSET"] = row  # type: ignore[union-attr]
        live = {"BATT_VLT_OFFSET": 0.3, "BATT_VOLT_MULT": None}
        answer_reads(model.flight_controller, lambda name: live[name] if name in live else fc_parameters[name])
        with pytest.raises(FlightControllerValuesChangedError, match="Could not read BATT_VOLT_MULT"):
            model.propose_voltage_multiplier(0, 12.3)
        assert fc_parameters["BATT_VLT_OFFSET"] == 0.3
        assert row.is_different_from_fc

    def test_options_missing_from_the_download_are_read_from_fc(self, model: BatteryMonitorDataModel) -> None:
        """
        A missing BATT_OPTIONS would hide bit 6, so it is read even though the download lacks it.

        GIVEN: The last download has no BATT_OPTIONS, and the FC has bit 6 set
        WHEN: A multiplier is proposed
        THEN: It is refused, the value is stored, and once the wait is over the bit 6 reason is shown
        """
        fc_parameters = model.flight_controller.fc_parameters
        del fc_parameters["BATT_OPTIONS"]
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        answer_reads(model.flight_controller, lambda name: 64 if name == "BATT_OPTIONS" else fc_parameters[name])
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            with pytest.raises(FlightControllerValuesChangedError, match="BATT_OPTIONS was missing from the last download"):
                model.propose_voltage_multiplier(0, 12.3)
            assert fc_parameters["BATT_OPTIONS"] == 64
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + FRESH_READING_WAIT_S):
            assert "Bit 6 of BATT_OPTIONS" in model.get_voltage_calibration_unavailable_reason(0)

    def test_small_live_difference_updates_the_rows_fc_value(self, model: BatteryMonitorDataModel) -> None:
        """
        A difference within tolerance does not stop calibration, but the row must still hold what the FC has.

        GIVEN: The FC holds a multiplier within tolerance of the downloaded 10.1
        WHEN: A multiplier is proposed
        THEN: The proposal is made, and the cache and the row's FC value hold the value read
        """
        live = 10.1 + 1e-7
        fc_parameters = model.flight_controller.fc_parameters
        answer_reads(model.flight_controller, lambda name: live if name == "BATT_VOLT_MULT" else fc_parameters[name])
        model.propose_voltage_multiplier(0, 12.3)
        assert fc_parameters["BATT_VOLT_MULT"] == live
        row = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        assert row._fc_value == live  # pylint: disable=protected-access

    def test_options_changed_since_the_download_are_read_from_fc(self, model: BatteryMonitorDataModel) -> None:
        """
        After a failed readback the cached BATT_OPTIONS can miss a bit 6 that was just uploaded.

        GIVEN: The last download says BATT_OPTIONS is 0, but the FC now has bit 6 set
        WHEN: A multiplier is proposed
        THEN: It is refused, and once the wait is over the bit 6 reason is shown
        """
        model.flight_controller.fc_parameters["BATT_OPTIONS"] = 0
        model.get_voltage_calibration_unavailable_reason(0)  # first look, settled long before T0
        live_values = {"BATT_VOLT_MULT": 10.1, "BATT_OPTIONS": 64}
        answer_reads(model.flight_controller, lambda name: live_values.get(name, 4))
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0):
            model.get_voltage_calibration_unavailable_reason(0)
            with pytest.raises(ValueError, match="BATT_OPTIONS on the flight controller is 64, not 0"):
                model.propose_voltage_multiplier(0, 12.3)
        with patch(f"{MODEL_MODULE}.time_monotonic", return_value=T0 + FRESH_READING_WAIT_S):
            assert "Bit 6 of BATT_OPTIONS" in model.get_voltage_calibration_unavailable_reason(0)

    def test_large_ratio_change_needs_confirmation(self, model: BatteryMonitorDataModel) -> None:
        """
        Large ratio change needs confirmation.

        GIVEN: The FC reports 12.0 V
        WHEN: The user enters 16.0 V, a 33% difference
        THEN: The proposal carries a warning with the percentage.
        """
        proposal = model.propose_voltage_multiplier(0, 16.0)
        assert any("33%" in warning for warning in proposal.warnings)

    def test_result_outside_parameter_range_needs_confirmation(self, model: BatteryMonitorDataModel) -> None:
        """
        Result outside parameter range needs confirmation.

        GIVEN: BATT_VOLT_MULT has a documented maximum of 10.5
        WHEN: The calculated multiplier is above it
        THEN: The proposal warns about the maximum.
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_VOLT_MULT", Par(10.1), metadata={"min": 10.0, "max": 10.5}, fc_value=10.1
        )
        assert any("maximum" in warning for warning in model.propose_voltage_multiplier(0, 12.6).warnings)
        assert any("minimum" in warning for warning in model.propose_voltage_multiplier(0, 11.5).warnings)

    def test_unsaved_table_edit_is_flagged(self, model: BatteryMonitorDataModel) -> None:
        """
        Unsaved table edit is flagged.

        GIVEN: The table holds an unsaved BATT_VOLT_MULT of 11 while the FC still uses 10.1
        WHEN: The user calibrates
        THEN: The calculation uses the FC value and warns that the table value will be replaced.
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"].set_new_value("11")  # type: ignore[union-attr]

        proposal = model.propose_voltage_multiplier(0, 12.3)

        assert proposal.old_multiplier == 10.1
        assert any("differs from the flight controller" in warning for warning in proposal.warnings)

    @pytest.mark.parametrize(
        ("table", "measured"),
        [pytest.param(10.1005, 12.3, id="table equal to the FC"), pytest.param(10.3525, 12.301, id="repeat result kept")],
    )
    def test_table_value_that_staging_keeps_or_the_editor_shows_as_equal_is_not_flagged(
        self, model: BatteryMonitorDataModel, table: float, measured: float
    ) -> None:
        """
        The "replaces the table's value" warning appears only when the row differs and staging will replace it.

        GIVEN: The table holds a value the editor shows as equal to the FC's 10.1, or one an earlier calibration staged
        WHEN: The user calibrates and the result is within tolerance of the table value, or the row shows no difference
        THEN: The proposal does not warn that the table value differs from the FC and will be replaced
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_VOLT_MULT", Par(table), metadata={}, fc_value=10.1
        )

        proposal = model.propose_voltage_multiplier(0, measured)

        assert not any("differs from the flight controller" in warning for warning in proposal.warnings)

    @pytest.mark.parametrize(("staged", "expected"), [(64, ["bit 6"]), (256, ["bit 8"]), (320, ["bit 8", "bit 6"]), (1, [])])
    def test_staged_options_bit_that_stops_checking_is_flagged(
        self, model: BatteryMonitorDataModel, staged: int, expected: list[str]
    ) -> None:
        """
        A staged BATT_OPTIONS change that would stop the new multiplier from being checked is flagged.

        GIVEN: The table stages BATT_OPTIONS with bit 6 or 8 while the FC has 0
        WHEN: The user calibrates
        THEN: The proposal warns about each such bit, and about no other bit
        """
        options = ArduPilotParameter("BATT_OPTIONS", Par(0, ""), metadata={}, fc_value=0)
        options.set_new_value(str(staged))
        model.parameter_editor.current_step_parameters["BATT_OPTIONS"] = options  # type: ignore[union-attr]

        warnings = [w for w in model.propose_voltage_multiplier(0, 12.3).warnings if "BATT_OPTIONS" in w]

        assert [next(bit for bit in ("bit 6", "bit 8") if bit in w) for w in warnings] == expected

    @pytest.mark.parametrize("statuses", [None, {}, {0: (nan, 1.0)}, {1: (12.0, 1.0)}])
    def test_missing_telemetry_is_refused(self, model: BatteryMonitorDataModel, statuses: object) -> None:
        """
        Missing telemetry is refused.

        GIVEN: No voltage reading for battery 1
        WHEN: The user calibrates
        THEN: A ValueError asks the user to wait for the voltage.
        """
        model.flight_controller.get_battery_statuses.return_value = (statuses, "")  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match="No voltage reading"):
            model.propose_voltage_multiplier(0, 12.3)

    def test_missing_reading_explains_internal_use_only_option_read_from_fc(self, model: BatteryMonitorDataModel) -> None:
        """
        Bit 8 stops the FC sending a voltage, so a missing reading checks BATT_OPTIONS on the FC first.

        GIVEN: No voltage reading arrives, the last download says BATT_OPTIONS is 0, and the FC has bit 8 set
        WHEN: The user calibrates
        THEN: The bit 8 reason is shown instead of asking to wait, and the value read is stored
        """
        fc_parameters = model.flight_controller.fc_parameters
        model.flight_controller.get_battery_statuses.return_value = ({}, "")  # type: ignore[attr-defined]
        answer_reads(model.flight_controller, lambda name: 256 if name == "BATT_OPTIONS" else fc_parameters[name])
        with pytest.raises(FlightControllerValuesChangedError, match="Bit 8 of BATT_OPTIONS"):
            model.propose_voltage_multiplier(0, 12.3)
        assert fc_parameters["BATT_OPTIONS"] == 256

    def test_missing_reading_still_asks_to_wait_when_options_cannot_be_read(self, model: BatteryMonitorDataModel) -> None:
        """
        A failed BATT_OPTIONS read does not hide the missing reading.

        GIVEN: No voltage reading arrives, and the FC does not answer the BATT_OPTIONS read
        WHEN: The user calibrates
        THEN: The user is asked to wait for the voltage
        """
        model.flight_controller.get_battery_statuses.return_value = ({}, "")  # type: ignore[attr-defined]
        answer_reads(model.flight_controller, lambda _name: None)
        with pytest.raises(ValueError, match="No voltage reading"):
            model.propose_voltage_multiplier(0, 12.3)

    def test_near_zero_reported_voltage_is_refused(self, model: BatteryMonitorDataModel) -> None:
        """
        Near zero reported voltage is refused.

        GIVEN: The FC reports 0.2 V
        WHEN: The user calibrates
        THEN: A ValueError explains the reading is too low.
        """
        model.flight_controller.get_battery_statuses.return_value = ({0: (0.2, 0.0)}, "")  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match="too low"):
            model.propose_voltage_multiplier(0, 12.3)

    def test_unavailable_calibration_is_refused(self, model: BatteryMonitorDataModel) -> None:
        """
        Unavailable calibration is refused.

        GIVEN: A DroneCAN monitor
        WHEN: The user calibrates
        THEN: The unavailable reason is raised.
        """
        model.flight_controller.fc_parameters["BATT_MONITOR"] = 8
        with pytest.raises(ValueError, match="no voltage multiplier"):
            model.propose_voltage_multiplier(0, 12.3)


class TestApplyingVoltageCalibration:
    """Applying stages the value in the parameter table only."""

    def test_new_multiplier_is_staged_in_table_with_reason_and_not_uploaded(self, model: BatteryMonitorDataModel) -> None:
        """
        New multiplier is staged in table with reason and not uploaded.

        GIVEN: A proposal of 10.1 -> 10.3525
        WHEN: The user applies it
        THEN: The table's new value and change reason are set, and nothing is sent to the FC.
        """
        proposal = model.propose_voltage_multiplier(0, 12.3)

        assert model.apply_voltage_calibration(proposal) is True

        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        assert parameter.get_new_value() == pytest.approx(10.3525)
        assert parameter.change_reason == "Calibrated: multimeter 12.3 V, flight controller reported 12 V with 10.1."
        model.flight_controller.set_param.assert_not_called()  # type: ignore[attr-defined]

    def test_note_typed_before_calibrating_keeps_only_the_latest_calibration(self, model: BatteryMonitorDataModel) -> None:
        """
        Recalibrating replaces the generated text but keeps the user's own notes, wherever they are.

        GIVEN: The user typed a note, calibrated, then added another note after the generated text
        WHEN: The user calibrates again before saving
        THEN: Both notes are kept and only the latest calibration details remain
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        parameter.set_change_reason("Power module replaced")
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "; checked twice")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason == (
            "Power module replaced; checked twice; Calibrated: multimeter 12.4 V, flight controller reported 12 V with 10.1."
        )

    def test_note_appended_without_separator_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        Only the generated calibration text is replaced, not the rest of its field.

        GIVEN: The user added " (Fluke 87)" right after the generated text of a calibration
        WHEN: The user calibrates again before saving
        THEN: The note is kept in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + " (Fluke 87)")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason == (
            "(Fluke 87); Calibrated: multimeter 12.4 V, flight controller reported 12 V with 10.1."
        )

    def test_note_typed_against_the_old_value_is_kept_whole(self, model: BatteryMonitorDataModel) -> None:
        """
        The generated numbers are matched exactly, so a note typed right after them keeps its first letter.

        GIVEN: The user typed "Extra check" straight after the generated old value, with no space
        WHEN: The user calibrates again before saving
        THEN: "Extra check" is kept whole in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "Extra check")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("Extra check; Calibrated: multimeter 12.4 V")

    def test_note_starting_with_digits_typed_against_the_old_value_is_kept_whole(self, model: BatteryMonitorDataModel) -> None:
        """
        Exactly the text generated last time is replaced, so digits typed right after it stay with the note.

        GIVEN: The user typed "2nd pass" straight after the generated old value, with no space
        WHEN: The user calibrates again before saving
        THEN: "2nd pass" is kept whole in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "2nd pass")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("2nd pass; Calibrated: multimeter 12.4 V")

    @pytest.mark.parametrize("saved_with_note", [False, True])
    def test_note_typed_against_a_saved_calibration_is_kept_whole(
        self, model: BatteryMonitorDataModel, saved_with_note: bool
    ) -> None:
        """
        The saved generated text ends with a full stop, so digits typed straight after it are not read as a number.

        GIVEN: The file's change reason is a calibration, and "2nd pass" follows it with no space, saved or not
        WHEN: The user calibrates
        THEN: "2nd pass" is kept whole in front of the new calibration details
        """
        saved = "Calibrated: multimeter 12.3 V, flight controller reported 12 V with 10.1."
        on_file = saved + "2nd pass" if saved_with_note else saved
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, on_file), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]
        if not saved_with_note:
            parameter.set_change_reason(saved + "2nd pass")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("2nd pass; Calibrated: multimeter 12.4 V")

    def test_note_saved_with_an_earlier_calibration_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        A saved reason is no longer an unsaved edit, but its notes must survive a new calibration.

        GIVEN: The file's change reason is "Fluke 87" followed by an earlier calibration, and it is not edited
        WHEN: The user calibrates again
        THEN: "Fluke 87" is kept and only the latest calibration details follow it
        """
        saved = "Fluke 87; Calibrated: multimeter 12.3 V, flight controller reported 12 V with 10.1."
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, saved), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("Fluke 87; Calibrated: multimeter 12.4 V")
        assert parameter.change_reason.count("Calibrated:") == 1

    @pytest.mark.parametrize(
        ("saved_prefix", "ui_language", "new_prefix", "later_details"),
        [
            ("Calibrated:", {"Calibrated:": "Kalibriert:"}, "Kalibriert:", ()),
            ("Kalibriert:", {}, "Calibrated:", ()),
            ("Kalibriert:", {}, "Calibrated:", ("Multimeter {measured} V, Flugsteuerung meldete {reported} V mit {old}.",)),
        ],
        ids=["saved_in_english", "saved_in_german", "saved_in_german_before_details_were_translated"],
    )
    def test_calibration_saved_in_one_language_is_recognised_in_another(
        self,
        model: BatteryMonitorDataModel,
        saved_prefix: str,
        ui_language: dict[str, str],
        new_prefix: str,
        later_details: tuple[str, ...],
    ) -> None:
        """
        A project saved with one UI language keeps its notes when recalibrated in another.

        GIVEN: A saved "Fluke 87" note and calibration in one language, maybe before the details text was translated
        WHEN: The calibration is applied with the UI in another language
        THEN: "Fluke 87" is kept, the saved calibration is removed and the new one follows the note
        """
        saved = f"Fluke 87; {saved_prefix} multimeter 12.3 V, flight controller reported 12 V with 10.1."
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, saved), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]
        proposal = model.propose_voltage_multiplier(0, 12.4)

        def shipped(msgid: str) -> tuple[str, ...]:
            return translations_in_every_language(msgid) + (later_details if msgid.startswith("multimeter") else ())

        with (
            patch(f"{MODEL_MODULE}._", side_effect=lambda text: ui_language.get(text, text)),
            patch(f"{MODEL_MODULE}.translations_in_every_language", side_effect=shipped),
        ):
            assert model.apply_voltage_calibration(proposal) is True

        assert parameter.change_reason.startswith(f"Fluke 87; {new_prefix} multimeter 12.4 V")
        assert parameter.change_reason.count(":") == 1

    def test_unsaved_typed_reason_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        A change reason the user typed but has not saved is not lost.

        GIVEN: The user edited BATT_VOLT_MULT's change reason without changing its value
        WHEN: The calibration is applied
        THEN: The typed reason is kept, followed by the calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        parameter.set_change_reason("Power module replaced")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3)) is True

        assert parameter.change_reason.startswith("Power module replaced; Calibrated: multimeter 12.3 V")

    def test_repeated_calibration_replaces_the_earlier_calibration_reason(self, model: BatteryMonitorDataModel) -> None:
        """
        Calibrating twice before saving keeps only the latest calibration details.

        GIVEN: A calibration was already applied but not saved
        WHEN: The user calibrates again with another reading
        THEN: The change reason describes only the new reading
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason == "Calibrated: multimeter 12.4 V, flight controller reported 12 V with 10.1."

    def test_table_value_text_shows_what_the_table_holds(self, model: BatteryMonitorDataModel) -> None:
        """
        The table's value is reported for messages, and an empty string for a row that is not there.

        GIVEN: BATT_VOLT_MULT is in the table, BATT2_VOLT_MULT is not
        WHEN: Their table values are requested
        THEN: The first gives its value and the second an empty string
        """
        assert model.get_table_value_text("BATT_VOLT_MULT") == "10.1"
        assert model.get_table_value_text("BATT2_VOLT_MULT") == ""

    def test_out_of_range_value_is_staged_after_confirmation(self, model: BatteryMonitorDataModel) -> None:
        """
        Out of range value is staged after confirmation.

        GIVEN: A confirmed proposal outside the documented range
        WHEN: The user applies it
        THEN: The value is staged anyway.
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_VOLT_MULT", Par(10.1), metadata={"min": 10.0, "max": 10.5}, fc_value=10.1
        )
        proposal = model.propose_voltage_multiplier(0, 12.6)
        assert model.apply_voltage_calibration(proposal) is True
        assert model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == pytest.approx(10.605)  # type: ignore[union-attr]

    def test_unchanged_value_is_reported(self, model: BatteryMonitorDataModel) -> None:
        """
        Unchanged value is reported.

        GIVEN: The multimeter agrees with the FC
        WHEN: The user applies the proposal
        THEN: False is returned because the value does not change.
        """
        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.0)) is False

    def test_apply_refuses_when_parameter_left_the_table(self, model: BatteryMonitorDataModel) -> None:
        """
        Apply refuses when parameter left the table.

        GIVEN: The table changed after the proposal was made
        WHEN: The user applies it
        THEN: A ValueError is raised.
        """
        proposal = VoltageCalibrationProposal(0, "BATT_VOLT_MULT", 12.3, 12.0, 10.1, 10.3525)
        model.parameter_editor.current_step_parameters.clear()  # type: ignore[union-attr]
        with pytest.raises(ValueError, match="not in this step"):
            model.apply_voltage_calibration(proposal)
