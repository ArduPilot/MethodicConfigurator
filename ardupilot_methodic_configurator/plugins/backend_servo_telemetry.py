"""
MAVLink servo-output, flight-mode and battery telemetry for the control surface setup plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Collection, Iterator
from logging import debug as logging_debug
from typing import TYPE_CHECKING, Any

from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import get_enabled_battery_ids
from ardupilot_methodic_configurator.plugins.backend_rc_telemetry import RCTelemetryBackend
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import BATTERY_UPDATE_INTERVAL_MS

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController

_SERVO_OUTPUT_INTERVAL_US = 100_000
_SERVO_TELEMETRY_TYPES = frozenset({"SERVO_OUTPUT_RAW", "HEARTBEAT", "BATTERY_STATUS"})


class ServoTelemetryBackend(RCTelemetryBackend):
    """
    Own the SERVO_OUTPUT_RAW stream lifecycle and read packets from the selected FC.

    BATTERY_STATUS is read here too, because a separate typed read would discard the HEARTBEATs
    queued with it. Like the battery monitor plugin, the battery stream is left running.

    Other reads on the link (parameter reads, command acknowledgements) wait with a typed
    ``recv_match`` that discards HEARTBEATs. A pymavlink message hook passes every HEARTBEAT from
    the selected FC to ``on_heartbeat``, whichever reader parsed it, so the armed state is never missed.
    """

    def __init__(self, flight_controller: "FlightController", on_heartbeat: Callable[[Any], None] | None = None) -> None:
        super().__init__(flight_controller)
        self._on_heartbeat = on_heartbeat
        self._watched: Any = None

    def watch_heartbeats(self) -> None:
        """Attach the HEARTBEAT hook to the current connection, moving it from a replaced one."""
        master = self.flight_controller.master
        if master is self._watched:
            return
        self.stop_watching_heartbeats()
        hooks = getattr(master, "message_hooks", None)
        if self._on_heartbeat is not None and isinstance(hooks, list):
            hooks.append(self._observe)
            self._watched = master

    def stop_watching_heartbeats(self) -> None:
        """Detach only this backend's hook, preserving other connection consumers."""
        watched, self._watched = self._watched, None
        if watched is not None and self._observe in watched.message_hooks:
            watched.message_hooks.remove(self._observe)

    def _observe(self, _master: Any, message: Any, /) -> None:  # noqa: ANN401
        if self._on_heartbeat is not None and message.get_type() == "HEARTBEAT" and self.is_selected_source(message):
            self._on_heartbeat(message)

    def stop_monitoring(self, *, restore_intervals: bool = True) -> None:
        """Detach the HEARTBEAT hook and release the servo stream."""
        self.stop_watching_heartbeats()
        super().stop_monitoring(restore_intervals=restore_intervals)

    def _request_stream(self) -> None:
        self.request_servo_stream()
        self.request_battery_stream()

    def request_servo_stream(self) -> None:
        """Ask for SERVO_OUTPUT_RAW at 10 Hz; the interval is lost when the FC reboots."""
        success, error = self.flight_controller.request_servo_output_messages(_SERVO_OUTPUT_INTERVAL_US)
        if not success:
            logging_debug("Could not request servo output telemetry interval: %s", error)

    def request_battery_stream(self, reported_ids: Collection[int] = ()) -> None:
        """
        Ask for BATTERY_STATUS when a battery monitor is enabled; the interval is lost when the FC reboots.

        ``reported_ids`` are batteries already seen in telemetry. They count as enabled even when
        the parameter cache, which does not follow other ground stations, says otherwise.
        """
        battery_ids = set(get_enabled_battery_ids(self.flight_controller.fc_parameters)) | set(reported_ids)
        if not battery_ids and not self.flight_controller.is_battery_monitoring_enabled():
            return
        # ArduPilot sends one enabled battery per interval, in round-robin order.
        success, error = self.flight_controller.request_periodic_battery_status(
            BATTERY_UPDATE_INTERVAL_MS * 1000 // max(1, len(battery_ids))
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
