#!/usr/bin/env python3

"""
Behavior-driven tests for the control surface setup data model.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

# pylint: disable=too-many-lines

from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterValueUpdateStatus
from ardupilot_methodic_configurator.plugins.backend_servo_telemetry import ServoTelemetryBackend
from ardupilot_methodic_configurator.plugins.data_model_control_surface_setup import (
    MAV_MODE_FLAG_SAFETY_ARMED,
    ControlSurfaceSetupDataModel,
    ControlSurfaceSetupError,
    EndpointKind,
    PlaneMode,
    ServoChannel,
    StickAxis,
)

# pylint: disable=redefined-outer-name,protected-access


def _fc_parameters() -> dict[str, float]:
    return {
        "SERVO1_FUNCTION": 4,  # left aileron
        "SERVO2_FUNCTION": 19,  # elevator
        "SERVO3_FUNCTION": 70,  # throttle: not a control surface
        "SERVO4_FUNCTION": 21,  # rudder
        "SERVO5_FUNCTION": 4,  # right aileron on its own output
        "SERVO6_FUNCTION": 75,  # tilt front left
        "SERVO7_FUNCTION": 76,  # tilt front right
        "SERVO1_REVERSED": 0,
        "SERVO1_MIN": 1100,
        "SERVO1_TRIM": 1500,
        "SERVO1_MAX": 1900,
        "SERVO6_MIN": 1000,
        "SERVO6_MAX": 2000,
        "SERVO6_REVERSED": 0,
        "RCMAP_ROLL": 1,
        "RCMAP_PITCH": 2,
        "RCMAP_YAW": 4,
        "BATT_ARM_VOLT": 11.0,
        "Q_TILT_ENABLE": 1,
        "Q_TILT_MASK": 3,
        "Q_TILT_TYPE": 0,
        "KFF_RDDRMIX": 0.5,
    }


@pytest.fixture
def flight_controller() -> MagicMock:
    """A connected FC that accepts every request and echoes written parameters."""
    fc = MagicMock()
    fc.master = MagicMock()
    fc.master.message_hooks = []
    fc.fc_parameters = _fc_parameters()
    fc.fetch_param.side_effect = lambda name, *_args, **_kwargs: fc.fc_parameters.get(name)
    fc.set_param.return_value = (True, "")
    fc.set_flight_mode.return_value = (True, "")
    fc.request_servo_output_messages.return_value = (True, "")
    fc.is_battery_monitoring_enabled.return_value = True
    fc.request_periodic_battery_status.return_value = (True, "")
    fc.info = SimpleNamespace(system_id="1", component_id="1")
    return fc


def _fc_returns(flight_controller: MagicMock, value: float) -> None:
    """Make every fetch_param return ``value``."""
    flight_controller.fetch_param.side_effect = None
    flight_controller.fetch_param.return_value = value


def _battery(millivolts: int, battery_id: int = 0) -> SimpleNamespace:
    return SimpleNamespace(get_type=lambda: "BATTERY_STATUS", id=battery_id, voltages=[millivolts] + [65535] * 9)


def _heartbeat(custom_mode: int = 11, base_mode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(get_type=lambda: "HEARTBEAT", custom_mode=custom_mode, base_mode=base_mode)


class FakeClock:  # pylint: disable=too-few-public-methods
    """Monotonic clock the tests can advance."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    """A controllable clock for heartbeat freshness."""
    return FakeClock()


def _new_model(
    flight_controller: MagicMock, clock: FakeClock, editor: object = None, doc_dict: dict | None = None
) -> ControlSurfaceSetupDataModel:
    """A model that has received a disarmed RTL heartbeat and a 12.4 V battery reading from the flight controller."""
    filesystem = SimpleNamespace(doc_dict=doc_dict or {})
    model = ControlSurfaceSetupDataModel(flight_controller, filesystem, editor, clock=clock)  # type: ignore[arg-type]
    model._handle_message(_heartbeat())
    model._handle_message(_battery(12400))
    return model


@pytest.fixture
def model(flight_controller: MagicMock, clock: FakeClock) -> ControlSurfaceSetupDataModel:
    """A data model without a parameter editor (standalone use), with a fresh disarmed heartbeat."""
    return _new_model(flight_controller, clock, doc_dict={"Q_TILT_ENABLE": {"RebootRequired": True}})


def _editor() -> MagicMock:
    """A parameter editor that accepts every parameter into the current step."""
    editor = MagicMock()
    editor.current_step_parameters = {}

    def add(name: str) -> bool:
        editor.current_step_parameters[name] = MagicMock(change_reason="")
        return True

    editor.add_parameter_to_current_file.side_effect = add
    editor.update_parameter_value.return_value = SimpleNamespace(status=ParameterValueUpdateStatus.UPDATED)
    return editor


class TestChannelDiscovery:
    """The plugin only adjusts primary flight-control and tilt servos."""

    def test_user_sees_only_primary_flight_control_outputs(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN mixed servo functions WHEN listing surfaces THEN only aileron, elevator and rudder outputs appear."""
        channels = model.control_surface_channels()
        assert [(c.number, c.function) for c in channels] == [(1, 4), (2, 19), (4, 21), (5, 4)]

    def test_tilt_servos_are_listed_separately(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN tilt servo functions WHEN listing tilt servos THEN both front tilt outputs appear."""
        assert [c.number for c in model.tilt_servo_channels()] == [6, 7]

    def test_tilt_setup_requires_non_zero_mask(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN Q_TILT_MASK=0 WHEN checking tilt setup THEN the user is told to set the mask."""
        assert model.tilt_setup_problem() == ""
        model.flight_controller.fc_parameters["Q_TILT_MASK"] = 0
        assert "Q_TILT_MASK" in model.tilt_setup_problem()

    def test_non_tilt_rotor_is_detected(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN Q_TILT_ENABLE=0 WHEN checking THEN the plane is not treated as a tilt-rotor."""
        model.flight_controller.fc_parameters["Q_TILT_ENABLE"] = 0
        assert not model.is_tilt_rotor()


class TestBatteryCheck:
    """Servos need battery power above BATT_ARM_VOLT."""

    def test_voltage_above_arm_voltage_is_accepted(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN 12.4 V and BATT_ARM_VOLT 11 V WHEN checking THEN the check passes."""
        ok, message = model.battery_voltage_status()
        assert ok
        assert "12.40" in message

    def test_voltage_at_or_below_arm_voltage_is_rejected(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a voltage equal to BATT_ARM_VOLT WHEN checking THEN the check fails."""
        model._handle_message(_battery(11000))
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "BATT_ARM_VOLT" in message

    def test_disabled_battery_monitor_blocks_the_check(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN no battery monitor and no battery reported WHEN checking THEN the user is told to enable it."""
        flight_controller.is_battery_monitoring_enabled.return_value = False
        model = ControlSurfaceSetupDataModel(flight_controller, SimpleNamespace(doc_dict={}), clock=clock)  # type: ignore[arg-type]
        model._handle_message(_heartbeat())
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "disabled" in message

    def test_quiet_reported_battery_waits_instead_of_disabled(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """
        GIVEN the cache shows no battery monitor, but the FC reported a battery that has since gone quiet.

        WHEN checking THEN the check waits for telemetry, and the stream is requested for the reported battery.
        """
        flight_controller.is_battery_monitoring_enabled.return_value = False
        flight_controller.request_periodic_battery_status.reset_mock()
        clock.now += 4
        model._handle_message(_heartbeat())
        assert "Waiting" in model.battery_voltage_status()[1]
        clock.now += 5
        model._handle_message(_heartbeat())
        assert "Waiting" in model.battery_voltage_status()[1]
        flight_controller.request_periodic_battery_status.assert_called_once_with(500_000)

    def test_old_reading_waits_for_telemetry(self, model: ControlSurfaceSetupDataModel, clock: FakeClock) -> None:
        """GIVEN no BATTERY_STATUS for longer than the timeout WHEN checking THEN the check waits for telemetry."""
        clock.now += 4
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "Waiting" in message

    def test_other_battery_and_unknown_voltage_are_ignored(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a second-battery reading, then an unknown first-battery voltage WHEN checking THEN only the latter counts."""
        model._handle_message(_battery(9000, battery_id=1))
        assert model.battery_voltage_status()[0]
        model._handle_message(_battery(65535))
        assert not model.battery_voltage_status()[0]

    def test_battery_is_chosen_from_telemetry_not_the_cache(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """
        GIVEN the cache still says BATT_MONITOR=4, but the FC only sends BATTERY_STATUS id 1 (BATT2).

        WHEN checking THEN battery 1 is checked against BATT2_ARM_VOLT.
        """
        flight_controller.fc_parameters = {**flight_controller.fc_parameters, "BATT_MONITOR": 4, "BATT2_ARM_VOLT": 13.0}
        model = ControlSurfaceSetupDataModel(flight_controller, SimpleNamespace(doc_dict={}), clock=clock)  # type: ignore[arg-type]
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400, battery_id=1))
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "BATT2_ARM_VOLT" in message
        model._handle_message(_battery(13500, battery_id=1))
        ok, message = model.battery_voltage_status()
        assert ok
        assert "BATT2_ARM_VOLT 13.00V" in message

    def test_battery_reported_while_the_cache_has_no_monitor(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the cache shows no battery monitor WHEN the FC still reports a battery THEN that battery is checked."""
        flight_controller.is_battery_monitoring_enabled.return_value = False
        assert model.battery_voltage_status()[0]

    def test_lowest_reported_battery_is_checked(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN the FC reports batteries 0 and 1 WHEN checking THEN battery 0 is used until it goes quiet."""
        _fc_has(flight_controller, {"BATT2_ARM_VOLT": 8.0})
        model._handle_message(_battery(9000, battery_id=1))
        ok, message = model.battery_voltage_status()
        assert ok
        assert "BATT_ARM_VOLT 11.00V" in message
        clock.now += 2
        model._handle_message(_battery(9000, battery_id=1))
        clock.now += 2
        model._handle_message(_heartbeat())
        assert "9.00V (BATT2_ARM_VOLT 8.00V)" in model.battery_voltage_status()[1]

    def test_arm_voltage_missing_from_the_cache_is_read_from_the_fc(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN BATT2 was enabled after the cache was downloaded, so the cache has no BATT2_ARM_VOLT.

        WHEN battery 1 reports 12.4 V THEN it is checked against BATT2_ARM_VOLT 13 V read from the FC, and refused.
        """
        _fc_has(flight_controller, {"BATT2_ARM_VOLT": 13.0})
        model._handle_message(_battery(12400, battery_id=1))
        model._battery_readings.pop(0)
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "BATT2_ARM_VOLT (13.00V)" in message

    def test_arm_voltage_changed_elsewhere_is_read_once(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN BATT_ARM_VOLT raised to 12.5 V elsewhere WHEN checking twice THEN 12.4 V fails and it is read once."""
        _fc_has(flight_controller, {"BATT_ARM_VOLT": 12.5})
        flight_controller.fetch_param.reset_mock()
        assert not model.battery_voltage_status()[0]
        assert not model.battery_voltage_status()[0]
        flight_controller.fetch_param.assert_called_once_with("BATT_ARM_VOLT")

    def test_unreadable_arm_voltage_fails_the_check_and_is_retried_later(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN BATT_ARM_VOLT cannot be read WHEN checking THEN the check fails, and the read is retried after 5 s."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "Could not read BATT_ARM_VOLT" in message
        clock.now += 1
        model.battery_voltage_status()
        assert flight_controller.fetch_param.call_count == 1
        clock.now += 1.5
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400))
        clock.now += 2.5
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400))
        flight_controller.fetch_param.side_effect = None
        flight_controller.fetch_param.return_value = 11.0
        assert model.battery_voltage_status()[0]
        assert flight_controller.fetch_param.call_count == 2

    def test_reading_gone_stale_during_a_slow_arm_voltage_read_is_not_used(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """
        GIVEN reading BATT_ARM_VOLT takes 4 s, so the battery reading is then older than 3 s.

        WHEN checking THEN the check waits for a new reading, which then passes without another read.
        """

        def slow_fetch(name: str, *_args: object, **_kwargs: object) -> float | None:
            clock.now += 4
            value: float | None = flight_controller.fc_parameters.get(name)
            return value

        flight_controller.fetch_param.side_effect = slow_fetch
        ok, message = model.battery_voltage_status()
        assert not ok
        assert "Waiting" in message
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400))
        assert model.battery_voltage_status()[0]
        flight_controller.fetch_param.assert_called_once_with("BATT_ARM_VOLT")

    def test_failed_arm_voltage_read_is_retried_5_s_after_it_gave_up(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a BATT_ARM_VOLT read that times out after 5 s WHEN checking 1 s later THEN it is not read again yet."""

        def timeout(*_args: object, **_kwargs: object) -> float | None:
            clock.now += 5
            msg = "no reply"
            raise TimeoutError(msg)

        flight_controller.fetch_param.side_effect = timeout
        assert not model.battery_voltage_status()[0]
        clock.now += 1
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400))
        assert not model.battery_voltage_status()[0]
        assert flight_controller.fetch_param.call_count == 1
        clock.now += 4
        model._handle_message(_heartbeat())
        model._handle_message(_battery(12400))
        model.battery_voltage_status()
        assert flight_controller.fetch_param.call_count == 2

    def test_arm_voltage_is_not_read_without_a_heartbeat(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN no recent heartbeat WHEN checking THEN BATT_ARM_VOLT is not read, so a dead link does not block the window."""
        clock.now += 4
        model._handle_message(_battery(12400))
        assert not model.battery_voltage_status()[0]
        flight_controller.fetch_param.assert_not_called()

    def test_check_does_not_read_the_link(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """
        GIVEN the plugin's own reader supplies BATTERY_STATUS.

        WHEN checking the voltage THEN nothing is read from the link, so no queued HEARTBEAT is discarded.
        """
        flight_controller.master.recv_match.reset_mock()
        assert model.battery_voltage_status()[0]
        flight_controller.master.recv_match.assert_not_called()
        flight_controller.get_battery_statuses.assert_not_called()

    def test_silent_battery_stream_is_requested_again(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """
        GIVEN the FC rebooted and stopped sending BATTERY_STATUS.

        WHEN the voltage stays missing for 5 s THEN the stream is requested again, at most every 5 s.
        """
        clock.now += 4
        flight_controller.request_periodic_battery_status.reset_mock()
        model._handle_message(_heartbeat())
        assert not model.battery_voltage_status()[0]
        clock.now += 5
        model._handle_message(_heartbeat())
        assert not model.battery_voltage_status()[0]
        flight_controller.request_periodic_battery_status.assert_called_once()
        clock.now += 1
        model._handle_message(_heartbeat())
        model.battery_voltage_status()
        flight_controller.request_periodic_battery_status.assert_called_once()

    def test_reconnect_forgets_the_voltage(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a battery reading WHEN the link reconnects THEN the check waits for a new reading."""
        model._telemetry = MagicMock()
        model._telemetry.sync_connection.return_value = True
        model._telemetry.get_servo_telemetry.return_value = []
        model.poll_telemetry()
        assert not model.battery_voltage_status()[0]

    def test_battery_stream_is_requested_for_a_battery_seen_in_telemetry(self, flight_controller: MagicMock) -> None:
        """GIVEN the cache shows no battery monitor WHEN battery 1 was reported THEN BATTERY_STATUS is still requested."""
        flight_controller.is_battery_monitoring_enabled.return_value = False
        backend = ServoTelemetryBackend(flight_controller)
        backend.request_battery_stream()
        flight_controller.request_periodic_battery_status.assert_not_called()
        backend.request_battery_stream([1])
        flight_controller.request_periodic_battery_status.assert_called_once_with(500_000)

    def test_battery_stream_is_requested_with_the_servo_stream(self, flight_controller: MagicMock) -> None:
        """GIVEN two battery monitors WHEN the servo telemetry starts THEN BATTERY_STATUS is requested every 0.25 s."""
        flight_controller.fc_parameters = {**flight_controller.fc_parameters, "BATT_MONITOR": 4, "BATT2_MONITOR": 4}
        flight_controller.master.recv_match.return_value = None
        backend = ServoTelemetryBackend(flight_controller)
        list(backend.get_servo_telemetry())
        flight_controller.request_servo_output_messages.assert_called_once_with(100_000)
        flight_controller.request_periodic_battery_status.assert_called_once_with(250_000)


def _servo_output() -> SimpleNamespace:
    return SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=0, time_usec=None, servo1_raw=1500)


class TestServoStreamRetry:
    """SERVO_OUTPUT_RAW is requested again when it goes quiet, e.g. after an FC reboot."""

    @pytest.fixture
    def telemetry(self, model: ControlSurfaceSetupDataModel) -> MagicMock:
        """The model's telemetry reader, replaced by a mock that delivers what each test feeds it."""
        telemetry = MagicMock()
        telemetry.sync_connection.return_value = False
        model._telemetry = telemetry
        return telemetry

    @staticmethod
    def _poll_for(  # pylint: disable=too-many-arguments
        model: ControlSurfaceSetupDataModel,
        telemetry: MagicMock,
        clock: FakeClock,
        seconds: float,
        servo_period_s: float | None,
        *,
        base_mode: int = 0,
    ) -> None:
        """Poll every 0.1 s for ``seconds``, with a heartbeat each second and servo outputs every ``servo_period_s``."""
        next_servo = clock.now
        end = clock.now + seconds
        ticks = 0
        while clock.now < end:
            messages = [_heartbeat(base_mode=base_mode)] if ticks % 10 == 0 else []
            if servo_period_s is not None and clock.now >= next_servo:
                messages.append(_servo_output())
                next_servo += servo_period_s
            telemetry.get_servo_telemetry.return_value = messages
            model.poll_telemetry()
            clock.now += 0.1
            ticks += 1

    def test_full_rate_stream_is_left_alone(
        self, model: ControlSurfaceSetupDataModel, telemetry: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN SERVO_OUTPUT_RAW at 10 Hz WHEN polling for 20 s THEN the stream is not requested again."""
        self._poll_for(model, telemetry, clock, 20, servo_period_s=0.1)
        telemetry.request_servo_stream.assert_not_called()

    @pytest.mark.parametrize("servo_period_s", [1.0, None], ids=["SRx_RC_CHAN 1 Hz", "silent"])
    def test_slow_or_silent_stream_is_requested_every_5_s(
        self, model: ControlSurfaceSetupDataModel, telemetry: MagicMock, clock: FakeClock, servo_period_s: float | None
    ) -> None:
        """
        GIVEN the FC rebooted, so outputs come only at the SRx_RC_CHAN rate or not at all.

        WHEN polling for 12 s THEN the stream is requested again twice, once every 5 s.
        """
        self._poll_for(model, telemetry, clock, 12, servo_period_s=servo_period_s)
        assert telemetry.request_servo_stream.call_count == 2

    def test_no_request_without_a_disarmed_heartbeat(
        self, model: ControlSurfaceSetupDataModel, telemetry: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN an armed vehicle WHEN the servo outputs are silent THEN no stream request is sent."""
        self._poll_for(model, telemetry, clock, 12, servo_period_s=None, base_mode=MAV_MODE_FLAG_SAFETY_ARMED)
        telemetry.request_servo_stream.assert_not_called()

    def test_backend_requests_servo_outputs_at_10_hz(self, flight_controller: MagicMock) -> None:
        """GIVEN the servo telemetry backend WHEN the servo stream is requested again THEN 100 ms is asked for."""
        ServoTelemetryBackend(flight_controller).request_servo_stream()
        flight_controller.request_servo_output_messages.assert_called_once_with(100_000)
        flight_controller.request_periodic_battery_status.assert_not_called()


class TestFlightModes:
    """The plugin commands modes even if they are not configured in FLTMODEx."""

    def test_switching_mode_commands_the_fc_and_remembers_initial_mode(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the FC in RTL WHEN switching to FBWA then MANUAL and shutting down THEN RTL is restored."""
        model._current_mode = 11
        model.set_flight_mode(PlaneMode.FBWA)
        model.set_flight_mode(PlaneMode.MANUAL)
        assert model.current_mode_name() == "MANUAL"
        model.shutdown()
        assert [call.args[0] for call in flight_controller.set_flight_mode.call_args_list] == [5, 0, 11]

    def test_rejected_mode_change_is_reported(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN the FC refuses WHEN switching mode THEN a translated error is raised."""
        flight_controller.set_flight_mode.return_value = (False, "denied")
        with pytest.raises(ControlSurfaceSetupError, match="QSTABILIZE"):
            model.set_flight_mode(PlaneMode.QSTABILIZE)

    def test_heartbeat_and_servo_output_update_live_state(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN telemetry messages WHEN handled THEN mode and per-output PWM are available."""
        model._handle_message(_heartbeat(custom_mode=5))
        servo = SimpleNamespace(
            get_type=lambda: "SERVO_OUTPUT_RAW", port=0, **{f"servo{i}_raw": 1000 + i for i in range(1, 17)}
        )
        model._handle_message(servo)
        assert model.current_mode_name() == "FBWA"
        assert model.servo_pwm(2) == 1002
        port1 = SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=1, **{f"servo{i}_raw": 0 for i in range(1, 17)})
        port1.servo1_raw = 1600
        model._handle_message(port1)
        assert model.servo_pwm(17) == 1600

    def test_mode_is_restored_from_the_heartbeat_seen_before_the_first_switch(
        self, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN only a heartbeat reporting LOITER WHEN switching to MANUAL and closing THEN LOITER is restored."""
        model = ControlSurfaceSetupDataModel(flight_controller, SimpleNamespace(doc_dict={}), clock=clock)  # type: ignore[arg-type]
        model._handle_message(_heartbeat(custom_mode=12))
        model.set_flight_mode(PlaneMode.MANUAL)
        model.shutdown()
        assert [call.args[0] for call in flight_controller.set_flight_mode.call_args_list] == [0, 12]


class TestBenchCommandSafety:
    """Mode changes and live writes need a fresh heartbeat showing the vehicle disarmed."""

    def test_no_heartbeat_blocks_mode_changes_and_writes(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN no heartbeat yet WHEN switching mode or writing THEN nothing is sent and the user is told to wait."""
        model = ControlSurfaceSetupDataModel(flight_controller, SimpleNamespace(doc_dict={}), clock=clock)  # type: ignore[arg-type]
        assert "heartbeat" in model.bench_command_problem()
        with pytest.raises(ControlSurfaceSetupError, match="heartbeat"):
            model.set_flight_mode(PlaneMode.MANUAL)
        with pytest.raises(ControlSurfaceSetupError, match="heartbeat"):
            model.write_parameter("SERVO1_TRIM", 1500)
        flight_controller.set_flight_mode.assert_not_called()
        flight_controller.set_param.assert_not_called()

    @pytest.mark.parametrize(("age", "allowed"), [(3.0, True), (3.1, False)])
    def test_heartbeat_older_than_three_seconds_is_stale(
        self, model: ControlSurfaceSetupDataModel, clock: FakeClock, age: float, allowed: bool
    ) -> None:
        """GIVEN the last heartbeat is ``age`` seconds old THEN commands are allowed only up to 3 s."""
        clock.now += age
        assert (model.bench_command_problem() == "") is allowed

    def test_armed_vehicle_blocks_mode_changes_and_writes(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN a heartbeat with the armed flag WHEN switching mode or writing THEN both are refused."""
        model._handle_message(_heartbeat(base_mode=128 | 1))
        with pytest.raises(ControlSurfaceSetupError, match="armed"):
            model.set_flight_mode(PlaneMode.FBWA)
        with pytest.raises(ControlSurfaceSetupError, match="armed"):
            model.set_servo_reversed(ServoChannel(1, 4, "Aileron"), reversed_=True)
        flight_controller.set_flight_mode.assert_not_called()
        flight_controller.set_param.assert_not_called()

    def test_disarming_allows_commands_again(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN an armed heartbeat WHEN a disarmed heartbeat follows THEN commands are allowed."""
        model._handle_message(_heartbeat(base_mode=128))
        model._handle_message(_heartbeat(base_mode=0))
        assert model.bench_command_problem() == ""

    def test_reconnect_forgets_the_previous_heartbeat(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a new connection WHEN telemetry is polled THEN commands wait for the new controller's heartbeat."""
        model._telemetry = MagicMock()
        model._telemetry.sync_connection.return_value = True
        model._telemetry.get_servo_telemetry.return_value = []
        model.poll_telemetry()
        assert "heartbeat" in model.bench_command_problem()


class TestLiveAdjustments:
    """Edits are written to the FC immediately and validated first."""

    def test_reversing_a_servo_writes_it_live(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN aileron SERVO1 WHEN ticking Reversed THEN SERVO1_REVERSED=1 is sent and reflected."""
        channel = model.control_surface_channels()[0]
        model.set_servo_reversed(channel, reversed_=True)
        flight_controller.set_param.assert_called_with("SERVO1_REVERSED", 1.0)
        assert model.is_servo_reversed(channel)

    def test_rc_reversal_follows_rcmap(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN RCMAP_YAW=4 WHEN reversing yaw THEN RC4_REVERSED is written."""
        model.set_rc_reversed(StickAxis.YAW, reversed_=True)
        flight_controller.set_param.assert_called_with("RC4_REVERSED", 1.0)
        assert model.rc_reversed_parameters() == ["RC1_REVERSED", "RC2_REVERSED", "RC4_REVERSED"]

    def test_trim_outside_min_max_is_rejected(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN MIN=1100 WHEN setting TRIM=1050 THEN nothing is written and the user sees why."""
        channel = model.control_surface_channels()[0]
        with pytest.raises(ControlSurfaceSetupError, match="SERVO1_TRIM"):
            model.set_servo_endpoint(channel, EndpointKind.TRIM, 1050)
        flight_controller.set_param.assert_not_called()

    def test_out_of_range_pwm_is_rejected(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN the documented PWM range WHEN setting MAX=2500 THEN the range is reported."""
        channel = model.control_surface_channels()[0]
        assert "2200" in model.validate_servo_endpoint(channel, EndpointKind.MAX, 2500)

    @pytest.mark.parametrize(("trim", "warn"), [(1450, False), (1550, False), (1449, True), (1551, True)])
    def test_trim_warning_boundary(self, trim: int, warn: bool) -> None:
        """GIVEN a trim WHEN more than 50 µs from 1500 THEN mechanical adjustment is suggested."""
        assert ControlSurfaceSetupDataModel.trim_needs_mechanical_adjustment(trim) is warn

    def test_failed_write_raises(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN no connection WHEN writing THEN a connection error is raised."""
        flight_controller.master = None
        with pytest.raises(ControlSurfaceSetupError):
            model.write_parameter("SERVO1_TRIM", 1500)


class TestTiltRotor:
    """Tilt servo forward and hover end points depend on reversal and tilt type."""

    def test_non_reversed_servo_is_vertical_at_min(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a non-reversed continuous tilt servo THEN forward is MAX and hover is MIN."""
        channel = model.tilt_servo_channels()[0]
        assert model.tilt_endpoints(channel) == (EndpointKind.MAX, EndpointKind.MIN)

    def test_reversal_swaps_endpoints(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a reversed tilt servo THEN forward is MIN."""
        channel = model.tilt_servo_channels()[0]
        model.set_servo_reversed(channel, reversed_=True)
        assert model.tilt_endpoints(channel) == (EndpointKind.MIN, EndpointKind.MAX)

    def test_tilt_servo_has_no_trim_constraint(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a tilt servo WHEN MIN would exceed MAX THEN it is rejected, otherwise trim is ignored."""
        channel = model.tilt_servo_channels()[0]
        assert model.validate_servo_endpoint(channel, EndpointKind.MIN, 1200) == ""
        assert model.validate_servo_endpoint(channel, EndpointKind.MIN, 2000) != ""

    def test_tilt_servo_beyond_documented_range_is_written_with_a_warning(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN a tilt servo that needs SERVO6_MAX=2290 to reach the forward angle.

        WHEN the user sets it THEN the value is written and the user is warned, not stopped.
        """
        channel = model.tilt_servo_channels()[0]
        assert model.validate_servo_endpoint(channel, EndpointKind.MAX, 2290) == ""
        model.set_servo_endpoint(channel, EndpointKind.MAX, 2290)
        flight_controller.set_param.assert_called_with("SERVO6_MAX", 2290.0)
        warning = model.servo_endpoint_range_warning(channel, EndpointKind.MAX, 2290)
        assert "SERVO6_MAX" in warning
        assert "2200" in warning

    def test_tilt_servo_within_documented_range_has_no_warning(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a tilt servo end point inside the documented range THEN no warning is shown."""
        channel = model.tilt_servo_channels()[0]
        assert model.servo_endpoint_range_warning(channel, EndpointKind.MAX, 2000) == ""

    def test_control_surface_range_is_still_enforced(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN an aileron WHEN asking for a range warning THEN none is given because the range blocks instead."""
        channel = model.control_surface_channels()[0]
        assert model.servo_endpoint_range_warning(channel, EndpointKind.MAX, 2290) == ""
        assert model.validate_servo_endpoint(channel, EndpointKind.MAX, 2290) != ""

    def test_tilt_servo_rejects_non_positive_pwm(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a tilt servo WHEN a zero PWM is entered THEN it is rejected as a typing error."""
        channel = model.tilt_servo_channels()[0]
        assert "positive" in model.validate_servo_endpoint(channel, EndpointKind.MIN, 0)

    def test_vectored_yaw_uses_the_min_max_end_points_like_your_tri_tilt(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN vectored yaw with 15° yaw and fixed angles and a reversed tilt servo.

        WHEN listing end points THEN forward is MIN and hover MAX, and the bench yaw hint applies.
        """
        flight_controller.fc_parameters.update(
            {"Q_TILT_TYPE": 2, "Q_TILT_YAW_ANGLE": 15, "Q_TILT_FIX_ANGLE": 15, "SERVO6_REVERSED": 1}
        )
        channel = model.tilt_servo_channels()[0]
        assert model.tilt_endpoints(channel) == (EndpointKind.MIN, EndpointKind.MAX)
        assert model.is_vectored_yaw()
        assert "SERVO6_TRIM" not in model.tilt_parameters()

    @pytest.mark.parametrize(("reversed_", "forward"), [(0, EndpointKind.MIN), (1, EndpointKind.MAX)])
    def test_bicopter_hovers_at_trim(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, reversed_: int, forward: EndpointKind
    ) -> None:
        """GIVEN a bicopter tilt servo THEN hover is adjusted at TRIM and forward at MIN, or MAX when reversed."""
        flight_controller.fc_parameters.update({"Q_TILT_TYPE": 3, "SERVO6_REVERSED": reversed_})
        channel = model.tilt_servo_channels()[0]
        assert model.tilt_endpoints(channel) == (forward, EndpointKind.TRIM)

    def test_bicopter_trim_must_stay_between_min_and_max(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN a bicopter with SERVO6 MIN 1000 and MAX 2000 WHEN TRIM is set to 2100 THEN it is rejected."""
        flight_controller.fc_parameters.update({"Q_TILT_TYPE": 3, "SERVO6_TRIM": 1500})
        channel = model.tilt_servo_channels()[0]
        assert "SERVO6_TRIM" in model.validate_servo_endpoint(channel, EndpointKind.TRIM, 2100)
        assert model.validate_servo_endpoint(channel, EndpointKind.TRIM, 1450) == ""

    def test_bicopter_records_trim_with_the_tilt_end_points(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN a bicopter WHEN listing tilt parameters to record THEN TRIM is included."""
        flight_controller.fc_parameters["Q_TILT_TYPE"] = 3
        assert model.tilt_parameters() == [
            "SERVO6_REVERSED",
            "SERVO7_REVERSED",
            "SERVO6_MIN",
            "SERVO6_TRIM",
            "SERVO6_MAX",
            "SERVO7_MIN",
            "SERVO7_TRIM",
            "SERVO7_MAX",
        ]

    def test_only_tilt_settings_can_be_written(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a non tilt parameter WHEN set as tilt setting THEN it is refused."""
        with pytest.raises(ControlSurfaceSetupError):
            model.set_tilt_setting("Q_TILT_ENABLE", 0)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        assert model.tilt_type() == 2


class TestReadingBack:
    """Reading back fetches every value from the FC and stages all of them or none."""

    def test_verified_values_are_staged_with_a_reason(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN a live-written trim WHEN reading back THEN it is confirmed and added to the current step."""
        editor = _editor()
        model = _new_model(flight_controller, clock, editor)
        channel = ServoChannel(1, 4, "Aileron")
        model.set_servo_endpoint(channel, EndpointKind.TRIM, 1520)
        _fc_returns(flight_controller, 1520.0)

        result = model.read_and_stage_parameters(["SERVO1_TRIM"], "trimmed")

        assert result.success
        assert "Read 1 parameter(s) from the flight controller" in result.message()
        editor.update_parameter_value.assert_called_once_with("SERVO1_TRIM", "1520", include_range_check=False)
        editor.current_step_parameters["SERVO1_TRIM"].set_change_reason.assert_called_once_with("trimmed")

    def test_repeated_read_back_refreshes_the_current_fc_value(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """
        GIVEN a tilt angle already read back once into the current step.

        WHEN the user changes it again and reads back
        THEN the table's current FC value follows the new value, not the first one.
        """
        editor = _editor()
        model = _new_model(flight_controller, clock, editor)
        for angle in (20.0, 25.0):
            model.write_parameter("Q_TILT_YAW_ANGLE", angle)
            _fc_returns(flight_controller, angle)
            assert model.read_and_stage_parameters(["Q_TILT_YAW_ANGLE"], "tilt").success

        editor.add_parameter_to_current_file.assert_called_once_with("Q_TILT_YAW_ANGLE")
        parameter = editor.current_step_parameters["Q_TILT_YAW_ANGLE"]
        assert parameter.set_fc_value.call_args_list[-1].args == (25.0,)
        editor.update_parameter_value.assert_called_with("Q_TILT_YAW_ANGLE", "25", include_range_check=False)

    def test_untouched_value_is_read_fresh_from_the_fc(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN SERVO1_MIN changed on the FC since the download WHEN reading back THEN the FC's value is staged."""
        editor = _editor()
        model = _new_model(flight_controller, clock, editor)
        _fc_returns(flight_controller, 1050.0)

        result = model.read_and_stage_parameters(["SERVO1_MIN"], "checked")

        assert result.success
        flight_controller.fetch_param.assert_called_once_with("SERVO1_MIN")
        editor.update_parameter_value.assert_called_once_with("SERVO1_MIN", "1050", include_range_check=False)

    def test_unconfirmed_live_edit_stages_nothing(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN one live edit reads back differently WHEN reading back two values THEN neither is staged."""
        editor = _editor()
        model = _new_model(flight_controller, clock, editor)
        model.write_parameter("SERVO1_TRIM", 1520)
        flight_controller.fetch_param.side_effect = {"SERVO1_MIN": 1100.0, "SERVO1_TRIM": 1500.0}.get

        result = model.read_and_stage_parameters(["SERVO1_MIN", "SERVO1_TRIM"], "trimmed")

        assert result.mismatched == ["SERVO1_TRIM"]
        assert not result.staged
        assert not result.success
        assert "Nothing was recorded" in result.message()
        editor.update_parameter_value.assert_not_called()

    def test_read_timeout_is_reported_and_stages_nothing(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN the FC times out on the second parameter WHEN reading back THEN the rest are still read and none staged."""
        editor = _editor()
        model = _new_model(flight_controller, clock, editor)

        def fetch(name: str) -> float:
            if name == "SERVO1_TRIM":
                message = "Timeout waiting for parameter SERVO1_TRIM"
                raise TimeoutError(message)
            return 1500.0

        flight_controller.fetch_param.side_effect = fetch

        result = model.read_and_stage_parameters(["SERVO1_MIN", "SERVO1_TRIM", "SERVO1_MAX"], "checked")

        assert result.unread == ["SERVO1_TRIM"]
        assert [call.args[0] for call in flight_controller.fetch_param.call_args_list] == [
            "SERVO1_MIN",
            "SERVO1_TRIM",
            "SERVO1_MAX",
        ]
        assert not result.staged
        assert "SERVO1_TRIM" in result.message()
        assert "Nothing was recorded" in result.message()
        editor.update_parameter_value.assert_not_called()

    def test_no_connection_reads_nothing(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN the connection is gone WHEN reading back THEN every parameter is reported unread."""
        flight_controller.master = None
        result = model.read_and_stage_parameters(["SERVO1_MIN"], "checked")
        assert result.unread == ["SERVO1_MIN"]
        flight_controller.fetch_param.assert_not_called()

    def test_empty_tab_reports_nothing_to_read(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN no parameters WHEN reading back THEN the user is told there is nothing to read."""
        result = model.read_and_stage_parameters([], "checked")
        assert not result.success
        assert result.message() == "There are no parameters to read."

    def test_reboot_required_parameters_are_reported(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a RebootRequired parameter was written THEN it is listed for reboot."""
        model.write_parameter("Q_TILT_ENABLE", 1)
        assert model.pending_reboot_parameters() == ["Q_TILT_ENABLE"]


Q_OPTIONS_DOC = {
    "Q_OPTIONS": {
        "Bitmask": {
            0: "Level Transition-keep wings within LEVEL_ROLL_LIMIT",
            10: "Disarmed Yaw Tilt-enable motor tilt for yaw when disarmed",
            12: "Disable speed based Qassist when using synthetic airspeed estimates",
        }
    }
}


class TestQOptions:
    """The tilt tab sets Q_OPTIONS bit by bit."""

    def test_bits_come_from_the_firmware_metadata(self, flight_controller: MagicMock, clock: FakeClock) -> None:
        """GIVEN Q_OPTIONS metadata WHEN listing bits THEN each has a short name and the full description."""
        model = _new_model(flight_controller, clock, doc_dict=Q_OPTIONS_DOC)
        bits = model.q_options_bits()
        assert list(bits) == [0, 10, 12]
        assert bits[10] == ("Disarmed Yaw Tilt", "Disarmed Yaw Tilt-enable motor tilt for yaw when disarmed")
        assert len(bits[12][0]) <= 40
        assert bits[12][1].startswith("Disable speed based Qassist")

    def test_no_metadata_gives_no_bits(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN no Q_OPTIONS metadata THEN no bits are offered."""
        assert model.q_options_bits() == {}

    def test_setting_a_bit_keeps_the_others(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN Q_OPTIONS=2229248 (your aircraft, bit 10 set) WHEN bit 0 is set and bit 10 cleared THEN only those change."""
        _fc_returns(flight_controller, 2229248.0)
        model.set_q_option(0, enabled=True)
        flight_controller.set_param.assert_called_with("Q_OPTIONS", 2229249.0)
        _fc_returns(flight_controller, 2229249.0)
        model.set_q_option(10, enabled=False)
        flight_controller.set_param.assert_called_with("Q_OPTIONS", float(2229249 - 1024))
        assert not model.is_q_option_set(10)
        assert model.is_q_option_set(0)

    def test_bit_change_starts_from_the_fc_value_not_an_earlier_write(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN the plugin wrote Q_OPTIONS, then an upload set bit 17 on the FC.

        WHEN the user ticks bit 0 THEN bit 17 is kept, because Q_OPTIONS is read fresh first.
        """
        _fc_returns(flight_controller, 1024.0)
        model.set_q_option(10, enabled=True)
        _fc_returns(flight_controller, float(1024 | (1 << 17)))
        model.set_q_option(0, enabled=True)
        flight_controller.set_param.assert_called_with("Q_OPTIONS", float(1024 | (1 << 17) | 1))

    def test_unreadable_q_options_is_not_changed(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_OPTIONS cannot be read WHEN a bit is ticked THEN nothing is written and the user is told why."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        with pytest.raises(ControlSurfaceSetupError, match="Q_OPTIONS"):
            model.set_q_option(0, enabled=True)
        flight_controller.set_param.assert_not_called()

    def test_unknown_bit_is_rejected(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN a bit beyond the 32-bit parameter WHEN set THEN nothing is written."""
        with pytest.raises(ControlSurfaceSetupError):
            model.set_q_option(32, enabled=True)
        flight_controller.set_param.assert_not_called()


class TestModeRestoreSafety:
    """Leaving the step never commands a mode change into an armed or silent vehicle."""

    def test_disarmed_vehicle_gets_its_mode_back(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the plugin switched RTL to MANUAL WHEN leaving disarmed THEN RTL is restored."""
        model.set_flight_mode(PlaneMode.MANUAL)
        model.restore_initial_mode()
        assert flight_controller.set_flight_mode.call_args_list[-1].args == (11,)

    def test_armed_vehicle_is_not_switched_on_close(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the vehicle was armed after a mode switch WHEN leaving THEN no mode command is sent."""
        model.set_flight_mode(PlaneMode.MANUAL)
        model._handle_message(_heartbeat(custom_mode=0, base_mode=128))
        model.restore_initial_mode()
        assert flight_controller.set_flight_mode.call_count == 1

    def test_silent_vehicle_is_not_switched_on_close(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN no heartbeat for more than 3 s WHEN leaving THEN no mode command is sent."""
        model.set_flight_mode(PlaneMode.MANUAL)
        clock.now += 5
        model.restore_initial_mode()
        assert flight_controller.set_flight_mode.call_count == 1


def _fc_reads(flight_controller: MagicMock, **values: float) -> None:
    """Make fetch_param return ``values`` and update the cache, as the backend does."""

    def fetch(name: str) -> float | None:
        if name not in values:
            return None
        flight_controller.fc_parameters[name] = values[name]
        return values[name]

    flight_controller.fetch_param.side_effect = fetch


class TestTiltTypeReboot:
    """ArduPlane reads Q_TILT_TYPE only at boot, so tilt calibration waits for a reboot."""

    def test_changed_tilt_type_blocks_tilt_calibration(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_TILT_TYPE changed from 0 to 2 WHEN adjusting a tilt servo THEN it is refused until a reboot."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        assert "Reboot" in model.tilt_lock_problem()
        tilt = model.tilt_servo_channels()[0]
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="Q_TILT_TYPE"):
            model.set_servo_endpoint(tilt, EndpointKind.MAX, 1900)
        with pytest.raises(ControlSurfaceSetupError, match="Q_TILT_TYPE"):
            model.set_servo_reversed(tilt, reversed_=True)
        flight_controller.set_param.assert_not_called()
        assert model.pending_reboot_parameters() == ["Q_TILT_TYPE"]

    def test_control_surfaces_stay_adjustable(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN a pending Q_TILT_TYPE reboot WHEN trimming an aileron THEN it is still written."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        model.set_servo_endpoint(model.control_surface_channels()[0], EndpointKind.TRIM, 1510)
        flight_controller.set_param.assert_called_with("SERVO1_TRIM", 1510.0)

    def test_changing_back_needs_no_reboot(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN Q_TILT_TYPE changed and then set back WHEN checking THEN no reboot is pending."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        model.set_tilt_setting("Q_TILT_TYPE", 0)
        assert model.tilt_lock_problem() == ""
        assert model.pending_reboot_parameters() == []

    @staticmethod
    def _feed_uptime(model: ControlSurfaceSetupDataModel, uptime_s: float, *, reconnect: bool = False) -> None:
        message = SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=0, time_usec=int(uptime_s * 1_000_000))
        model._telemetry = MagicMock()
        model._telemetry.sync_connection.return_value = reconnect
        model._telemetry.get_servo_telemetry.return_value = [message]
        model.poll_telemetry()

    def test_reconnect_without_reboot_keeps_the_lock(self, model: ControlSurfaceSetupDataModel, clock: FakeClock) -> None:
        """GIVEN a pending Q_TILT_TYPE reboot WHEN the link reconnects and the FC uptime continues THEN it stays locked."""
        self._feed_uptime(model, 100)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        clock.now += 30
        self._feed_uptime(model, 130, reconnect=True)
        assert "Reboot" in model.tilt_lock_problem()

    def test_reopening_the_step_keeps_the_lock(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a pending Q_TILT_TYPE reboot WHEN the step is left and opened again THEN it stays locked."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.fc_parameters["Q_TILT_TYPE"] = 2
        reopened = _new_model(flight_controller, clock)
        assert "changed from 0 to 2" in reopened.tilt_lock_problem()
        assert reopened.pending_reboot_parameters() == ["Q_TILT_TYPE"]

    def test_uptime_reset_unlocks_tilt_calibration(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a pending Q_TILT_TYPE reboot WHEN the FC uptime restarts THEN tilt calibration is available again."""
        _fc_reads(flight_controller, Q_TILT_TYPE=2.0)
        self._feed_uptime(model, 100)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        clock.now += 1
        self._feed_uptime(model, 3)
        assert model.tilt_lock_problem() == ""

    def test_power_cycle_while_away_unlocks_tilt_calibration(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a pending reboot WHEN the FC has been up for less time than the link was away THEN it rebooted."""
        _fc_reads(flight_controller, Q_TILT_TYPE=2.0)
        self._feed_uptime(model, 10)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        clock.now += 120
        self._feed_uptime(model, 40, reconnect=True)
        assert model.tilt_lock_problem() == ""

    def test_uptime_wrap_is_not_taken_as_a_reboot(self, model: ControlSurfaceSetupDataModel, clock: FakeClock) -> None:
        """GIVEN a pending reboot WHEN the 32-bit FC uptime wraps THEN the lock stays on."""
        self._feed_uptime(model, 4294.0)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        clock.now += 2
        self._feed_uptime(model, 1.0)
        assert "Reboot" in model.tilt_lock_problem()

    def test_reboot_records_the_type_saved_on_the_fc(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN the step reopened with a stale cache WHEN the FC reboots THEN the saved type is read from the FC."""
        self._feed_uptime(model, 100)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        reopened = _new_model(flight_controller, clock)  # the cache still says 0
        _fc_reads(flight_controller, Q_TILT_TYPE=2.0)
        clock.now += 1
        self._feed_uptime(reopened, 3)
        flight_controller.fetch_param.assert_called_with("Q_TILT_TYPE")
        assert reopened.tilt_type() == 2
        assert reopened.tilt_lock_problem() == ""

    def test_reopening_reads_the_tilt_type_from_the_fc(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN Q_TILT_TYPE changed live WHEN the step is reopened with a stale cache THEN the lock still shows."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        reopened = _new_model(flight_controller, clock)  # set_param does not update the cache
        assert reopened.tilt_lock_problem() == ""
        _fc_reads(flight_controller, Q_TILT_TYPE=2.0)
        reopened.refresh_tilt_type()
        assert reopened.tilt_type() == 2
        assert "changed from 0 to 2" in reopened.tilt_lock_problem()

    def test_unreadable_tilt_type_keeps_the_cached_value(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the FC does not answer WHEN refreshing Q_TILT_TYPE THEN the plugin keeps its value."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        model.refresh_tilt_type()
        assert model.tilt_type() == 2

    def test_tilt_type_refresh_reports_a_failed_read(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN the FC answers, then stops answering WHEN refreshing Q_TILT_TYPE THEN only the failed read reports False."""
        assert model.refresh_tilt_type()
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        assert not model.refresh_tilt_type()

    def test_tilt_type_refresh_reads_nothing_on_a_plane_without_tilt(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_TILT_ENABLE=0 WHEN refreshing Q_TILT_TYPE THEN nothing is read and the refresh reports success."""
        flight_controller.fc_parameters["Q_TILT_ENABLE"] = 0
        assert model.refresh_tilt_type()
        flight_controller.fetch_param.assert_not_called()

    def test_unread_tilt_type_locks_tilt_calibration(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_TILT_TYPE cannot be read on activation WHEN adjusting a tilt servo THEN it is refused."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        model.refresh_tilt_type()
        assert "Could not read Q_TILT_TYPE" in model.tilt_lock_problem()
        assert model.pending_reboot_parameters() == []
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="Q_TILT_TYPE"):
            model.set_servo_endpoint(model.tilt_servo_channels()[0], EndpointKind.MAX, 1900)
        flight_controller.set_param.assert_not_called()

    def test_read_back_unlocks_after_an_unread_tilt_type(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_TILT_TYPE could not be read WHEN Read from flight controller reads it THEN tilt is unlocked."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        model.refresh_tilt_type()
        _fc_reads(flight_controller, Q_TILT_TYPE=0.0)
        model.read_and_stage_parameters(["Q_TILT_TYPE"], "test")
        assert model.tilt_lock_problem() == ""

    def test_reboot_with_unread_type_takes_the_next_read(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a reboot seen while Q_TILT_TYPE cannot be read WHEN it is read later THEN no second reboot is asked."""
        self._feed_uptime(model, 100)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        clock.now += 1
        self._feed_uptime(model, 3)
        assert "Could not read Q_TILT_TYPE" in model.tilt_lock_problem()
        _fc_reads(flight_controller, Q_TILT_TYPE=2.0)
        model.refresh_tilt_type()
        assert model.tilt_lock_problem() == ""

    def test_tilt_type_write_refused_while_the_reboot_type_is_unread(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a reboot seen while Q_TILT_TYPE cannot be read WHEN a new type is typed THEN it is not written."""
        self._feed_uptime(model, 100)
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        clock.now += 1
        self._feed_uptime(model, 3)
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="Could not read Q_TILT_TYPE"):
            model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.set_param.assert_not_called()
        _fc_reads(flight_controller, Q_TILT_TYPE=0.0)
        model.refresh_tilt_type()
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        assert "Reboot" in model.tilt_lock_problem()

    def test_no_reboot_listed_while_the_reboot_type_is_unread(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN Q_TILT_TYPE changed, then a reboot whose read failed WHEN listing reboots THEN it is not asked again."""
        self._feed_uptime(model, 100)
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        clock.now += 1
        self._feed_uptime(model, 3)
        assert model.pending_reboot_parameters() == []

    def test_lost_tilt_type_write_is_reported_as_unconfirmed(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN Q_TILT_TYPE written as 2 WHEN the FC reads back 0 THEN the read-back reports it as not confirmed."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        _fc_reads(flight_controller, Q_TILT_TYPE=0.0)
        result = model.read_and_stage_parameters(["Q_TILT_TYPE"], "tilt")
        assert result.mismatched == ["Q_TILT_TYPE"]
        assert not result.staged

    def test_reboot_is_listed_after_a_pause(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN a pending Q_TILT_TYPE reboot WHEN a new download drops the plugin's write THEN it is still listed."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        flight_controller.fc_parameters = {**flight_controller.fc_parameters, "Q_TILT_TYPE": 2}
        model.reconcile_after_pause()
        assert model.pending_reboot_parameters() == ["Q_TILT_TYPE"]


def _fc_heartbeat(base_mode: int = 0, system: int = 1, component: int = 1) -> SimpleNamespace:
    """A HEARTBEAT as pymavlink passes it to message hooks, with its source ids."""
    return SimpleNamespace(
        get_type=lambda: "HEARTBEAT",
        custom_mode=0,
        base_mode=base_mode,
        get_srcSystem=lambda: system,
        get_srcComponent=lambda: component,
    )


def _run_hooks(flight_controller: MagicMock, message: SimpleNamespace) -> None:
    for hook in list(flight_controller.master.message_hooks):
        hook(flight_controller.master, message)


class TestHeartbeatsSeenByOtherReaders:
    """HEARTBEATs that another typed read discards still reach the model through a message hook."""

    @staticmethod
    def _start(model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        flight_controller.master.recv_match.return_value = None
        model.poll_telemetry()
        _run_hooks(flight_controller, _fc_heartbeat())
        assert model.bench_command_problem() == ""

    def test_armed_heartbeat_during_a_parameter_read_blocks_the_write(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN the vehicle arms while SERVO1_FUNCTION is read before a write.

        WHEN the read discards that HEARTBEAT THEN the hook still sees it and nothing is written.
        """
        self._start(model, flight_controller)

        def fetch(name: str) -> float | None:
            _run_hooks(flight_controller, _fc_heartbeat(base_mode=128))
            return float(flight_controller.fc_parameters[name])

        flight_controller.fetch_param.side_effect = fetch
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="armed"):
            model.set_servo_endpoint(model.control_surface_channels()[0], EndpointKind.TRIM, 1510)
        flight_controller.set_param.assert_not_called()

    def test_heartbeats_from_other_systems_are_ignored(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN an armed HEARTBEAT from another system WHEN the hook sees it THEN the FC is still taken as disarmed."""
        self._start(model, flight_controller)
        _run_hooks(flight_controller, _fc_heartbeat(base_mode=128, system=2))
        assert model.bench_command_problem() == ""

    def test_discarded_queued_heartbeat_is_not_taken(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN a queued disarmed HEARTBEAT WHEN it is discarded on activation THEN bench commands still wait."""
        self._start(model, flight_controller)
        queue = [_fc_heartbeat()]

        def recv_match(**_kwargs: object) -> SimpleNamespace | None:
            if not queue:
                return None
            message = queue.pop()
            _run_hooks(flight_controller, message)
            return message

        flight_controller.master.recv_match.side_effect = recv_match
        model.discard_stale_telemetry()
        assert "Waiting for a heartbeat" in model.bench_command_problem()

    def test_release_and_stop_detach_the_hook(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN the hook is attached WHEN the link is released or telemetry stops THEN the hook is removed."""
        self._start(model, flight_controller)
        assert len(flight_controller.master.message_hooks) == 1
        model.release_link()
        assert flight_controller.master.message_hooks == []
        self._start(model, flight_controller)
        model.stop_telemetry()
        assert flight_controller.master.message_hooks == []

    def test_reconnect_moves_the_hook(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN the hook is attached WHEN the link is replaced THEN it moves to the new connection."""
        self._start(model, flight_controller)
        old = flight_controller.master
        flight_controller.master = MagicMock(message_hooks=[])
        self._start(model, flight_controller)
        assert old.message_hooks == []
        assert len(flight_controller.master.message_hooks) == 1


class TestStaleTelemetry:
    """Telemetry queued while the plugin was not reading is never taken as current."""

    @staticmethod
    def _telemetry(drained: bool) -> MagicMock:
        telemetry = MagicMock()
        telemetry.sync_connection.return_value = False
        telemetry.discard_pending_telemetry.return_value = drained
        return telemetry

    def test_queued_heartbeat_does_not_enable_bench_commands(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a disarmed heartbeat before a pause WHEN resuming THEN bench commands wait for a new heartbeat."""
        model._handle_message(_heartbeat())
        assert model.bench_command_problem() == ""
        model._telemetry = self._telemetry(drained=True)
        model.discard_stale_telemetry()
        model._telemetry.discard_pending_telemetry.assert_called()
        assert model.bench_command_problem() != ""
        model._handle_message(_heartbeat())
        assert model.bench_command_problem() == ""

    def test_deep_backlog_keeps_bench_commands_off_until_drained(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN a queue too deep to empty at once WHEN polling THEN no queued heartbeat is used until it is empty."""
        model._telemetry = self._telemetry(drained=False)
        model.discard_stale_telemetry()
        model._telemetry.get_servo_telemetry.return_value = [_heartbeat()]
        model.poll_telemetry()
        model._telemetry.get_servo_telemetry.assert_not_called()
        assert model.bench_command_problem() != ""
        model._telemetry.discard_pending_telemetry.return_value = True
        model.poll_telemetry()  # this poll empties the queue
        model.poll_telemetry()  # this one reads new packets
        assert model.bench_command_problem() == ""

    def test_drained_queue_keeps_the_uptime_baseline(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN an emptied queue WHEN resuming THEN the FC uptime baseline is kept for reboot detection."""
        model._handle_message(SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=0, time_usec=100_000_000))
        model._telemetry = self._telemetry(drained=True)
        model.discard_stale_telemetry()
        assert model._boot.uptime_us == 100_000_000

    def test_undrained_queue_assumes_no_reboot(self, model: ControlSurfaceSetupDataModel, clock: FakeClock) -> None:
        """GIVEN a queue that cannot be emptied WHEN an old packet is read after a long pause THEN the lock stays."""
        model._handle_message(SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=0, time_usec=10_000_000))
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        model._telemetry = self._telemetry(drained=False)
        model.discard_stale_telemetry()
        clock.now += 120
        model._handle_message(SimpleNamespace(get_type=lambda: "SERVO_OUTPUT_RAW", port=0, time_usec=11_000_000))
        assert "Reboot" in model.tilt_lock_problem()


class TestServoFunctionChanged:
    """Outputs whose SERVOx_FUNCTION changed since the view was built are not written."""

    def test_endpoint_write_refused_after_function_change(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN SERVO1 became throttle during an upload WHEN its aileron row is adjusted THEN nothing is written."""
        aileron = model.control_surface_channels()[0]
        flight_controller.fc_parameters = {**flight_controller.fc_parameters, "SERVO1_FUNCTION": 70}
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="SERVO1_FUNCTION"):
            model.set_servo_endpoint(aileron, EndpointKind.TRIM, 1510)
        with pytest.raises(ControlSurfaceSetupError, match="SERVO1_FUNCTION"):
            model.set_servo_reversed(aileron, reversed_=True)
        flight_controller.set_param.assert_not_called()

    def test_function_changed_on_the_fc_but_not_in_the_cache_is_refused(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN another ground station made SERVO1 an elevator WHEN its aileron row is adjusted THEN nothing is written."""
        aileron = model.control_surface_channels()[0]
        flight_controller.fetch_param.side_effect = {"SERVO1_FUNCTION": 19.0}.get
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="SERVO1_FUNCTION changed"):
            model.set_servo_reversed(aileron, reversed_=True)
        with pytest.raises(ControlSurfaceSetupError, match="SERVO1_FUNCTION changed"):
            model.set_servo_endpoint(aileron, EndpointKind.TRIM, 1510)
        flight_controller.set_param.assert_not_called()

    def test_unreadable_function_is_not_written(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN SERVO1_FUNCTION cannot be read WHEN SERVO1 is adjusted THEN nothing is written."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="Could not read SERVO1_FUNCTION"):
            model.set_servo_endpoint(model.control_surface_channels()[0], EndpointKind.TRIM, 1510)
        flight_controller.set_param.assert_not_called()

    def test_unchanged_function_is_written(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN SERVO1 is still an aileron WHEN reversing it THEN SERVO1_REVERSED is written."""
        model.set_servo_reversed(model.control_surface_channels()[0], reversed_=True)
        flight_controller.set_param.assert_called_with("SERVO1_REVERSED", 1.0)


def _fc_has(flight_controller: MagicMock, values: dict[str, float]) -> None:
    """Make the FC hold ``values``, which differ from the cache until fetch_param reads them into it."""

    def fetch(name: str, *_args: object, **_kwargs: object) -> float | None:
        if name in values:
            flight_controller.fc_parameters[name] = values[name]
        value: float | None = flight_controller.fc_parameters.get(name)
        return value

    flight_controller.fetch_param.side_effect = fetch


class TestRcMapChanged:
    """A stick remapped on the FC (e.g. from MAVProxy) is never written to its old RC channel."""

    def test_remap_is_read_when_the_step_opens(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN another ground station set RCMAP_ROLL=3 WHEN the step opens THEN the roll row uses RC3."""
        _fc_has(flight_controller, {"RCMAP_ROLL": 3.0})
        model.refresh_rc_map()
        assert model.rc_channel(StickAxis.ROLL) == 3
        assert "RC3_REVERSED" in model.rc_reversed_parameters()

    def test_remap_while_open_refuses_the_write_and_updates_the_row(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """
        GIVEN RCMAP_ROLL changed from 1 to 3 on the FC while the step is open.

        WHEN roll is reversed THEN RC1_REVERSED is not written, the row now uses RC3, and the next click writes RC3_REVERSED.
        """
        _fc_has(flight_controller, {"RCMAP_ROLL": 3.0})
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="RCMAP_ROLL now maps this stick to RC3, so RC1_REVERSED"):
            model.set_rc_reversed(StickAxis.ROLL, reversed_=True)
        flight_controller.set_param.assert_not_called()
        assert model.rc_channel(StickAxis.ROLL) == 3
        model.set_rc_reversed(StickAxis.ROLL, reversed_=True)
        flight_controller.set_param.assert_called_with("RC3_REVERSED", 1.0)

    def test_unreadable_rc_map_is_not_written(self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock) -> None:
        """GIVEN RCMAP_ROLL cannot be read WHEN roll is reversed THEN nothing is written."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        flight_controller.set_param.reset_mock()
        with pytest.raises(ControlSurfaceSetupError, match="Could not read RCMAP_ROLL"):
            model.set_rc_reversed(StickAxis.ROLL, reversed_=True)
        flight_controller.set_param.assert_not_called()

    def test_failed_refresh_keeps_the_cached_map(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN RCMAP_* cannot be read WHEN the step opens THEN the cached channels are kept."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        model.refresh_rc_map()
        assert model.rc_channel(StickAxis.ROLL) == 1

    def test_refresh_stops_after_the_first_failed_read(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN a dead link that still looks connected WHEN the step opens THEN only one RCMAP_* read times out."""
        flight_controller.fetch_param.side_effect = TimeoutError("no reply")
        model.refresh_rc_map()
        flight_controller.fetch_param.assert_called_once_with("RCMAP_ROLL")


class TestReconcileAfterPause:
    """Values changed on the FC while the plugin was paused replace the plugin's earlier writes."""

    def test_new_download_replaces_an_earlier_write(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN SERVO1_TRIM written as 1520 WHEN an upload re-downloads 1500 THEN the plugin shows 1500."""
        channel = model.control_surface_channels()[0]
        model.set_servo_endpoint(channel, EndpointKind.TRIM, 1520)
        flight_controller.fc_parameters = {**flight_controller.fc_parameters, "SERVO1_TRIM": 1500}
        model.reconcile_after_pause()
        assert model.servo_endpoint(channel, EndpointKind.TRIM) == 1500

    def test_write_is_kept_when_nothing_was_downloaded(self, model: ControlSurfaceSetupDataModel) -> None:
        """GIVEN SERVO1_TRIM written as 1520 WHEN resuming without a new download THEN 1520 is kept."""
        channel = model.control_surface_channels()[0]
        model.set_servo_endpoint(channel, EndpointKind.TRIM, 1520)
        model.reconcile_after_pause()
        assert model.servo_endpoint(channel, EndpointKind.TRIM) == 1520

    def test_cached_value_change_replaces_an_earlier_write(
        self, model: ControlSurfaceSetupDataModel, flight_controller: MagicMock
    ) -> None:
        """GIVEN SERVO1_TRIM written as 1520 WHEN the cache entry changes to 1490 THEN the plugin shows 1490."""
        channel = model.control_surface_channels()[0]
        model.set_servo_endpoint(channel, EndpointKind.TRIM, 1520)
        flight_controller.fc_parameters["SERVO1_TRIM"] = 1490
        model.reconcile_after_pause()
        assert model.servo_endpoint(channel, EndpointKind.TRIM) == 1490


class TestRebootFlightController:
    """The tilt tab can reboot the FC, so a changed Q_TILT_TYPE takes effect without a power cycle."""

    @pytest.fixture
    def rebootable(self, flight_controller: MagicMock) -> MagicMock:
        """An FC that reboots, reconnects and downloads its parameters, now holding Q_TILT_TYPE=2."""

        def download(*_args: object, **_kwargs: object) -> tuple[dict[str, float], dict]:
            flight_controller.fc_parameters = {**_fc_parameters(), "Q_TILT_TYPE": 2}
            return dict(flight_controller.fc_parameters), {}

        flight_controller.reset_and_reconnect.return_value = ""
        flight_controller.download_params.side_effect = download
        return flight_controller

    def test_reboot_unlocks_a_changed_tilt_type(self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock) -> None:
        """GIVEN Q_TILT_TYPE changed from 0 to 2 WHEN the FC is rebooted from the plugin THEN tilt calibration unlocks."""
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        assert "Reboot" in model.tilt_lock_problem()
        model.reboot_flight_controller()
        model.reconcile_after_pause()
        assert model.tilt_lock_problem() == ""
        assert model.pending_reboot_parameters() == []
        rebootable.reset_and_reconnect.assert_called_once()

    def test_reboot_waits_for_the_boot_delay(self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock) -> None:
        """GIVEN BRD_BOOT_DELAY=3000 ms WHEN rebooting THEN the reconnect waits 4 s longer than the normal reboot time."""
        rebootable.fc_parameters["BRD_BOOT_DELAY"] = 3000
        progress = MagicMock()
        model.reboot_flight_controller(progress)
        rebootable.reset_and_reconnect.assert_called_once_with(progress, 4)

    def test_parameters_are_downloaded_outside_the_project(
        self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock, tmp_path, monkeypatch
    ) -> None:
        """GIVEN the reboot cleared the cache WHEN downloading again THEN no file is written to the working directory."""
        monkeypatch.chdir(tmp_path)
        model.reboot_flight_controller()
        kwargs = rebootable.download_params.call_args.kwargs
        assert kwargs["parameter_values_filename"].parent != tmp_path
        assert not kwargs["parameter_values_filename"].parent.exists()
        assert not list(tmp_path.iterdir())

    def test_armed_vehicle_is_not_rebooted(self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock) -> None:
        """GIVEN an armed vehicle WHEN rebooting THEN it is refused and no reset is sent."""
        model._handle_message(_heartbeat(base_mode=MAV_MODE_FLAG_SAFETY_ARMED))
        with pytest.raises(ControlSurfaceSetupError, match="armed"):
            model.reboot_flight_controller()
        rebootable.reset_and_reconnect.assert_not_called()

    def test_failed_reconnect_is_reported(self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock) -> None:
        """GIVEN the FC does not come back WHEN rebooting THEN the reconnect error is shown and nothing is downloaded."""
        rebootable.reset_and_reconnect.return_value = "no heartbeat"
        with pytest.raises(ControlSurfaceSetupError, match="no heartbeat"):
            model.reboot_flight_controller()
        rebootable.download_params.assert_not_called()

    def test_failed_download_is_reported(self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock) -> None:
        """GIVEN the parameters cannot be downloaded after the reboot WHEN rebooting THEN the user is told to reconnect."""
        rebootable.download_params.side_effect = None
        rebootable.download_params.return_value = ({}, {})
        with pytest.raises(ControlSurfaceSetupError, match="could not be downloaded"):
            model.reboot_flight_controller()

    @pytest.fixture
    def editor_model(self, rebootable: MagicMock, clock: FakeClock) -> tuple[ControlSurfaceSetupDataModel, MagicMock]:
        """A model inside AMC, whose parameter editor reboots the FC and downloads its parameters."""
        editor = _editor()
        editor.reset_and_reconnect_workflow.return_value = True

        def download(*_args: object) -> tuple[dict[str, float], dict]:
            rebootable.fc_parameters = {**_fc_parameters(), "Q_TILT_TYPE": 2}
            return dict(rebootable.fc_parameters), {}

        editor.download_flight_controller_parameters.side_effect = download
        return _new_model(rebootable, clock, editor), editor

    def test_parameter_editor_reboots_and_downloads(
        self, editor_model: tuple[ControlSurfaceSetupDataModel, MagicMock], rebootable: MagicMock
    ) -> None:
        """
        GIVEN the plugin runs inside AMC.

        WHEN the FC is rebooted THEN the parameter editor's reboot and download are used, so the
        boot delay and the parameter table follow the editor, and tilt calibration unlocks.
        """
        model, editor = editor_model
        model.set_tilt_setting("Q_TILT_TYPE", 2)
        progress = MagicMock()
        model.reboot_flight_controller(progress)
        model.reconcile_after_pause()
        kwargs = editor.reset_and_reconnect_workflow.call_args.kwargs
        assert kwargs["fc_reset_required"] is True
        assert kwargs["progress_callback"] is progress
        editor.download_flight_controller_parameters.assert_called_once()
        rebootable.reset_and_reconnect.assert_not_called()
        rebootable.download_params.assert_not_called()
        assert model.tilt_lock_problem() == ""

    def test_download_progress_is_reported(
        self, editor_model: tuple[ControlSurfaceSetupDataModel, MagicMock], rebootable: MagicMock, clock: FakeClock
    ) -> None:
        """GIVEN a download progress callback WHEN rebooting THEN the editor's or the FC's download reports to it."""
        model, editor = editor_model
        download_progress = MagicMock()
        model.reboot_flight_controller(MagicMock(), download_progress)
        factory = editor.download_flight_controller_parameters.call_args.args[0]
        assert factory() is download_progress

        standalone = _new_model(rebootable, clock)
        standalone.reboot_flight_controller(MagicMock(), download_progress)
        assert rebootable.download_params.call_args.args[0] is download_progress

    def test_parameter_editor_reconnect_error_is_reported(
        self, editor_model: tuple[ControlSurfaceSetupDataModel, MagicMock]
    ) -> None:
        """GIVEN the editor's reboot fails WHEN rebooting THEN its error is shown and nothing is downloaded."""
        model, editor = editor_model

        def fail(*, show_error: Callable[[str, str], None], **_kwargs: object) -> bool:
            show_error("AMC", "no heartbeat")
            return False

        editor.reset_and_reconnect_workflow.side_effect = fail
        with pytest.raises(ControlSurfaceSetupError, match="no heartbeat"):
            model.reboot_flight_controller()
        editor.download_flight_controller_parameters.assert_not_called()

    def test_parameter_editor_download_failure_is_reported(
        self, editor_model: tuple[ControlSurfaceSetupDataModel, MagicMock]
    ) -> None:
        """GIVEN the editor downloads no parameters after the reboot WHEN rebooting THEN the user is told to reconnect."""
        model, editor = editor_model
        editor.download_flight_controller_parameters.side_effect = None
        editor.download_flight_controller_parameters.return_value = ({}, {})
        with pytest.raises(ControlSurfaceSetupError, match="could not be downloaded"):
            model.reboot_flight_controller()

    def test_original_mode_is_restored_after_a_reboot(
        self, model: ControlSurfaceSetupDataModel, rebootable: MagicMock
    ) -> None:
        """
        GIVEN the plugin switched from RTL to MANUAL, then rebooted the FC, which booted in INITIAL_MODE (MANUAL).

        WHEN the step is left THEN the FC is returned to RTL.
        """
        model.set_flight_mode(PlaneMode.MANUAL)
        model.reboot_flight_controller()
        model._handle_message(_heartbeat(custom_mode=int(PlaneMode.MANUAL)))
        rebootable.set_flight_mode.reset_mock()
        model.restore_initial_mode()
        rebootable.set_flight_mode.assert_called_once_with(11)
