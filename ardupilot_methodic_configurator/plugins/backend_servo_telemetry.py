"""
MAVLink servo-output, flight-mode and battery telemetry for the control surface setup plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterator
from logging import debug as logging_debug
from typing import Any

from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import get_enabled_battery_ids
from ardupilot_methodic_configurator.plugins.backend_rc_telemetry import RCTelemetryBackend
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import BATTERY_UPDATE_INTERVAL_MS

_SERVO_OUTPUT_INTERVAL_US = 100_000
_SERVO_TELEMETRY_TYPES = frozenset({"SERVO_OUTPUT_RAW", "HEARTBEAT", "BATTERY_STATUS"})


class ServoTelemetryBackend(RCTelemetryBackend):
    """
    Own the SERVO_OUTPUT_RAW stream lifecycle and read packets from the selected FC.

    BATTERY_STATUS is read here too, because a separate typed read would discard the HEARTBEATs
    queued with it. Like the battery monitor plugin, the battery stream is left running.
    """

    def _request_stream(self) -> None:
        success, error = self.flight_controller.request_servo_output_messages(_SERVO_OUTPUT_INTERVAL_US)
        if not success:
            logging_debug("Could not request servo output telemetry interval: %s", error)
        if self.flight_controller.is_battery_monitoring_enabled():
            # ArduPilot sends one enabled battery per interval, in round-robin order.
            monitor_count = max(1, len(get_enabled_battery_ids(self.flight_controller.fc_parameters)))
            success, error = self.flight_controller.request_periodic_battery_status(
                BATTERY_UPDATE_INTERVAL_MS * 1000 // monitor_count
            )
            if not success:
                logging_debug("Could not request battery status telemetry interval: %s", error)

    def _restore_stream(self) -> None:
        success, error = self.flight_controller.request_servo_output_messages(0)
        if not success:
            logging_debug("Could not restore servo output telemetry interval: %s", error)

    def get_servo_telemetry(self) -> Iterator[Any]:
        """Yield SERVO_OUTPUT_RAW, HEARTBEAT and BATTERY_STATUS packets in a bounded, nonblocking batch."""
        for message in self.get_rc_telemetry():
            if message.get_type() in _SERVO_TELEMETRY_TYPES:
                yield message
