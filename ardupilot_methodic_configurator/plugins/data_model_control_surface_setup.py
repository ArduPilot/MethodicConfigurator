"""
Data model for the plane and tilt-rotor control surface setup plugin.

Guides the user through checking servo directions (FBWA), RC input directions,
servo trim and travel (MANUAL) and, on tilt-rotor QuadPlanes, the forward-flight
(MANUAL) and hover (QSTABILIZE) tilt servo end points.

All adjustments are written live to the flight controller so the surfaces move
while the user edits them. Reading back fetches every value from the flight
controller, confirms the live edits and stages the values in the current
configuration step so they are traceable in the vehicle project.

References:
    https://ardupilot.org/plane/docs/guide-four-channel-plane.html
    https://ardupilot.org/plane/docs/quadplane-tips.html#tilt-rotor-setup
    https://ardupilot.org/plane/docs/guide-tilt-rotor.html
    https://ardupilot.org/plane/docs/tilt-rotor-tips.html

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later

"""

# pylint: disable=too-many-lines

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from logging import warning as logging_warning
from math import isnan, nan
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import (
    battery_status_millivolts,
    get_battery_parameter_prefix,
)
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterValueUpdateStatus
from ardupilot_methodic_configurator.plugins.backend_servo_telemetry import ServoTelemetryBackend

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

# pylint: disable=too-many-public-methods

DEFAULT_TRIM_PWM = 1500
TRIM_WARNING_DELTA_PWM = 50
SERVO_PWM_MIN = 500  # ArduPilot SERVOx_MIN/MAX/TRIM documented range
SERVO_PWM_MAX = 2200
DEFAULT_SERVO_MIN_PWM = 1100
DEFAULT_SERVO_MAX_PWM = 1900
MAX_SERVO_OUTPUTS = 32
HEARTBEAT_TIMEOUT_S = 3.0  # ArduPilot sends HEARTBEAT at 1 Hz
BATTERY_STATUS_TIMEOUT_S = 3.0  # BATTERY_STATUS is requested every 0.5 s
SERVO_OUTPUT_TIMEOUT_S = 0.5  # SERVO_OUTPUT_RAW is requested every 0.1 s
STREAM_RETRY_S = 5.0  # re-request a silent telemetry stream this often, e.g. after an FC reboot
MAV_MODE_FLAG_SAFETY_ARMED = 128
READBACK_TOLERANCE = 0.001
FC_UPTIME_WRAP_US = 1 << 32  # SERVO_OUTPUT_RAW.time_usec carries a 32-bit microsecond uptime
REBOOT_DETECT_TOLERANCE_US = 2_000_000
STALE_TELEMETRY_MAX_BATCHES = 100  # discard at most this many 50-message batches when (re)starting


class PlaneMode(IntEnum):
    """ArduPlane custom-mode numbers used by this plugin."""

    MANUAL = 0
    FBWA = 5
    QSTABILIZE = 17


PLANE_MODE_NAMES: dict[int, str] = {
    0: "MANUAL",
    1: "CIRCLE",
    2: "STABILIZE",
    3: "TRAINING",
    4: "ACRO",
    5: "FBWA",
    6: "FBWB",
    7: "CRUISE",
    8: "AUTOTUNE",
    10: "AUTO",
    11: "RTL",
    12: "LOITER",
    13: "TAKEOFF",
    14: "AVOID_ADSB",
    15: "GUIDED",
    17: "QSTABILIZE",
    18: "QHOVER",
    19: "QLOITER",
    20: "QLAND",
    21: "QRTL",
    22: "QAUTOTUNE",
    23: "QACRO",
    24: "THERMAL",
    25: "LOITER_ALT_QLAND",
}


class StickAxis(StrEnum):
    """Primary flight-control RC input axes and their RCMAP parameter."""

    ROLL = "RCMAP_ROLL"
    PITCH = "RCMAP_PITCH"
    YAW = "RCMAP_YAW"


_DEFAULT_RCMAP = {StickAxis.ROLL: 1, StickAxis.PITCH: 2, StickAxis.YAW: 4}

# SERVOx_FUNCTION values of primary flight-control surfaces
CONTROL_SURFACE_FUNCTIONS: dict[int, str] = {
    4: "Aileron",
    19: "Elevator",
    21: "Rudder",
    77: "Elevon Left",
    78: "Elevon Right",
    79: "V-Tail Left",
    80: "V-Tail Right",
}

# SERVOx_FUNCTION values of tilt-rotor servos
TILT_SERVO_FUNCTIONS: dict[int, str] = {
    41: "Tilt Motors Front",
    45: "Tilt Motors Rear",
    46: "Tilt Motor Rear Left",
    47: "Tilt Motor Rear Right",
    75: "Tilt Motor Front Left",
    76: "Tilt Motor Front Right",
}

# Q_TILT_TYPE values (ArduPlane tiltrotor.cpp)
Q_TILT_TYPES: dict[int, str] = {0: "Continuous", 1: "Binary", 2: "Vectored Yaw", 3: "Bicopter"}
Q_TILT_TYPE_VECTORED_YAW = 2
Q_TILT_TYPE_BICOPTER = 3

TILT_SETTING_PARAMETERS = ("Q_TILT_TYPE", "Q_TILT_YAW_ANGLE", "Q_TILT_FIX_ANGLE")
Q_OPTIONS = "Q_OPTIONS"
Q_OPTIONS_DISARMED_YAW_TILT_BIT = 10
Q_OPTIONS_BIT_COUNT = 32  # Q_OPTIONS is a 32-bit parameter
# Tiltrotor::setup() reads Q_TILT_TYPE only at boot, but the metadata has no RebootRequired flag.
REBOOT_REQUIRED_PARAMETERS = frozenset({"Q_TILT_TYPE"})
Q_OPTIONS_NAME_LENGTH = 40  # longer bit names are shortened; the tooltip shows the full text

# Expected surface movements, after the four-channel plane guide
AIRFRAME_MOVEMENT_CHECKS: tuple[tuple[str, str], ...] = (
    ("Pitch the nose up", "Elevator moves down (the autopilot pushes the nose back down)"),
    ("Pitch the nose down", "Elevator moves up"),
    ("Roll to the left", "Right aileron moves up, left aileron moves down"),
    ("Roll to the right", "Right aileron moves down, left aileron moves up"),
    ("Roll to the left", "Rudder moves right"),
    ("Roll to the right", "Rudder moves left"),
)

STICK_MOVEMENT_CHECKS: tuple[tuple[str, str], ...] = (
    ("Roll stick right", "Right aileron moves up, left aileron moves down"),
    ("Roll stick left", "Right aileron moves down, left aileron moves up"),
    ("Pitch stick up (pull back)", "Elevator moves up"),
    ("Pitch stick down (push forward)", "Elevator moves down"),
    ("Yaw stick right", "Rudder moves right"),
    ("Yaw stick left", "Rudder moves left"),
)


class ControlSurfaceSetupError(Exception):
    """Raised when a control surface setup operation cannot be performed."""


class EndpointKind(StrEnum):
    """Servo PWM endpoint parameter suffixes."""

    MIN = "MIN"
    TRIM = "TRIM"
    MAX = "MAX"


@dataclass(frozen=True)
class ServoChannel:
    """A servo output assigned to a function this plugin adjusts."""

    number: int
    function: int
    label: str

    def param(self, suffix: str) -> str:
        """Return the SERVOx parameter name for ``suffix`` (e.g. ``REVERSED``)."""
        return f"SERVO{self.number}_{suffix}"

    @property
    def display_name(self) -> str:
        """Short human-readable name, e.g. ``SERVO2 Aileron``."""
        return f"SERVO{self.number} {_(self.label)}"


@dataclass
class SaveResult:
    """
    Outcome of reading a set of parameters back and staging them.

    Staging is all-or-nothing: when any read fails or a live edit is not confirmed,
    nothing is staged, so the current step never holds a partial set.
    """

    staged: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        """True when every parameter was read back and staged."""
        return bool(self.staged) and not self.mismatched and not self.unread and not self.failed

    def message(self) -> str:
        """Localized summary of the outcome."""
        parts = []
        if self.staged:
            parts.append(
                _("Read %(count)d parameter(s) from the flight controller and recorded them in the current step: %(names)s")
                % {"count": len(self.staged), "names": ", ".join(self.staged)}
            )
        if self.unread:
            parts.append(
                _("Could not read from the flight controller: %(names)s") % {"names": ", ".join(self.unread)},
            )
        if self.mismatched:
            parts.append(
                _("The flight controller did not confirm: %(names)s") % {"names": ", ".join(self.mismatched)},
            )
        if self.unread or self.mismatched:
            parts.append(_("Nothing was recorded in the current step. Check the connection and try again."))
        if self.failed:
            parts.append(
                _("Could not add to the current step: %(names)s") % {"names": ", ".join(self.failed)},
            )
        if not parts:
            return _("There are no parameters to read.")
        return "\n".join(parts)


@dataclass
class _TiltBootRecord:
    """Q_TILT_TYPE the flight controller booted with, and the last FC uptime seen."""

    tilt_type: int
    uptime_us: int | None = None
    seen_at: float = 0.0
    # A reboot was seen but Q_TILT_TYPE could not be read; the next successful read is the boot type.
    reboot_type_unread: bool = False


# Kept per flight controller rather than per model: the model is recreated each time the step
# opens, and only evidence of an FC reboot may move the boot Q_TILT_TYPE.
_tilt_boot_records: "WeakKeyDictionary[FlightController, _TiltBootRecord]" = WeakKeyDictionary()


class ControlSurfaceSetupDataModel:  # pylint: disable=too-many-instance-attributes
    """Business logic for live control surface and tilt-rotor servo setup."""

    def __init__(
        self,
        flight_controller: "FlightController",
        filesystem: "LocalFilesystem",
        parameter_editor: "ParameterEditor | None" = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.flight_controller = flight_controller
        self.filesystem = filesystem
        self.parameter_editor = parameter_editor
        self._telemetry = ServoTelemetryBackend(flight_controller, on_heartbeat=self._observe_heartbeat)
        self._clock = clock
        self._servo_pwm: dict[int, int] = {}
        self._current_mode: int | None = None
        self._armed: bool | None = None
        self._last_heartbeat: float | None = None
        # Voltage (NaN if unknown) of each battery the FC reports and when it was received,
        # from the plugin's own telemetry reader, keyed by the zero-based BATTERY_STATUS id.
        self._battery_readings: dict[int, tuple[float, float]] = {}
        # When the plugin started waiting for a BATTERY_STATUS, or last re-requested the stream.
        self._battery_wait_since: float | None = None
        # *_ARM_VOLT of each checked battery, read from the FC once per activation, and when each
        # read was last tried. The cache can lack a battery enabled since it was downloaded.
        self._arm_voltages: dict[str, float] = {}
        self._arm_voltage_tried_at: dict[str, float] = {}
        # When the last SERVO_OUTPUT_RAW arrived, and when the plugin started waiting for one
        # or last re-requested the stream.
        self._last_servo_output: float | None = None
        self._servo_wait_since: float | None = None
        # True while queued telemetry is being discarded; HEARTBEATs seen by the hook are then old.
        self._discarding = False
        self._initial_mode: int | None = None
        self._mode_changed_by_plugin = False
        self._live_values: dict[str, float] = {}
        # FC cache value of each live-written parameter at the time of the write, and the
        # cache object itself, so a later download can be told apart from our own writes.
        self._cache_at_write: dict[str, float | None] = {}
        self._cache_basis: object = None
        boot = _tilt_boot_records.get(flight_controller)
        if boot is None:
            boot = _TiltBootRecord(self._int_value("Q_TILT_TYPE", 0))
            _tilt_boot_records[flight_controller] = boot
        self._boot = boot
        # False while Q_TILT_TYPE could not be read from the FC; tilt calibration stays locked.
        self._tilt_type_read = True
        # True while telemetry queued before activation is still being discarded.
        self._stale_backlog = False

    # ------------------------------------------------------------------ parameters

    @property
    def fc_parameters(self) -> dict[str, float]:
        """Parameters downloaded from the connected flight controller."""
        return self.flight_controller.fc_parameters or {}

    def get_value(self, param_name: str, default: float | None = None) -> float | None:
        """Return the value last written by this plugin, else the FC value, else ``default``."""
        if param_name in self._live_values:
            return self._live_values[param_name]
        return self.fc_parameters.get(param_name, default)

    def _int_value(self, param_name: str, default: int) -> int:
        value = self.get_value(param_name)
        if value is None or isnan(value):
            return default
        return int(value)

    def _doc_range(self, param_name: str, default_min: float, default_max: float) -> tuple[float, float]:
        doc = getattr(self.filesystem, "doc_dict", {}).get(param_name, {})
        return float(doc.get("min", default_min)), float(doc.get("max", default_max))

    def _requires_reboot(self, param_name: str) -> bool:
        if param_name in REBOOT_REQUIRED_PARAMETERS:
            return True
        doc = getattr(self.filesystem, "doc_dict", {}).get(param_name, {})
        return bool(doc.get("RebootRequired", False))

    def write_parameter(self, param_name: str, value: float) -> None:
        """
        Write a parameter to the flight controller immediately (live adjustment).

        Raises:
            ControlSurfaceSetupError: If the vehicle is not known to be disarmed or the FC rejects the request

        """
        self._require_disarmed()
        success, error = self.flight_controller.set_param(param_name, float(value))
        if not success:
            raise ControlSurfaceSetupError(
                _("Failed to set %(param)s: %(error)s") % {"param": param_name, "error": error},
            )
        if param_name not in self._live_values:
            self._cache_at_write[param_name] = self.fc_parameters.get(param_name)
        self._cache_basis = self.flight_controller.fc_parameters
        self._live_values[param_name] = float(value)

    def pending_reboot_parameters(self) -> list[str]:
        """Parameters written by this plugin that only take effect after a reboot."""
        names = {name for name in self._live_values if self._requires_reboot(name)}
        if self._tilt_reboot_message() and not self._boot.reboot_type_unread:
            names.add("Q_TILT_TYPE")
        else:
            names.discard("Q_TILT_TYPE")
        return sorted(names)

    def reconcile_after_pause(self) -> None:
        """
        Forget live-written values that the FC parameter cache has since superseded.

        While the plugin is suspended, a parameter upload or reconnect may change values on the
        FC and download them again. A remembered write is dropped when the cache was replaced by a
        new download or its cached value changed since the write, so later edits start from the
        FC's current value instead of the plugin's older one.
        """
        replaced = self._cache_basis is not None and self.flight_controller.fc_parameters is not self._cache_basis
        for name in list(self._live_values):
            if replaced or self.fc_parameters.get(name) != self._cache_at_write.get(name):
                del self._live_values[name]
                self._cache_at_write.pop(name, None)
        if not self._live_values:
            self._cache_basis = None

    def read_and_stage_parameters(self, param_names: Iterable[str], change_reason: str) -> SaveResult:
        """
        Read parameters from the FC and stage them in the current configuration step.

        Every parameter is fetched from the flight controller, so values changed on
        the FC since the last download are not staged stale. Values written live by
        this plugin must read back unchanged. Nothing is staged unless every read
        succeeds and every live edit is confirmed.
        """
        names = list(dict.fromkeys(param_names))
        result = SaveResult()
        values: dict[str, float] = {}
        for name in names:
            try:
                actual = self.flight_controller.fetch_param(name) if self.flight_controller.master is not None else None
            except (TimeoutError, OSError) as error:
                logging_warning(_("Could not read %(param)s: %(error)s"), {"param": name, "error": error})
                actual = None
            if actual is None or isnan(actual):
                result.unread.append(name)
                continue
            written = self._live_values.get(name)
            if name == "Q_TILT_TYPE":
                self._accept_tilt_type(int(actual))
            if written is not None and abs(actual - written) > READBACK_TOLERANCE:
                result.mismatched.append(name)
                continue
            values[name] = written if written is not None else float(actual)
        if result.unread or result.mismatched:
            return result
        for name, value in values.items():
            if self._stage_in_current_step(name, value, change_reason):
                result.staged.append(name)
            else:
                result.failed.append(name)
        return result

    def _stage_in_current_step(self, name: str, value: float, change_reason: str) -> bool:
        editor = self.parameter_editor
        if editor is None:
            # Standalone use: the value is already stored on the flight controller.
            return True
        try:
            if name not in editor.current_step_parameters and not editor.add_parameter_to_current_file(name):
                return False
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(_("Could not add %(param)s to the current step: %(error)s"), {"param": name, "error": error})
            return False
        text_value = str(int(value)) if float(value).is_integer() else str(value)
        update = editor.update_parameter_value(name, text_value, include_range_check=False)
        if update.status not in (ParameterValueUpdateStatus.UPDATED, ParameterValueUpdateStatus.UNCHANGED):
            return False
        parameter = editor.current_step_parameters.get(name)
        if parameter is not None:
            # The value was just read back from the FC. An existing table entry keeps
            # the FC value from the last download unless it is refreshed here.
            parameter.set_fc_value(float(value))
            if not parameter.change_reason:
                parameter.set_change_reason(change_reason)
        return True

    # ------------------------------------------------------------------ channel discovery

    def _channels_with_functions(self, functions: Mapping[int, str]) -> list[ServoChannel]:
        channels = []
        for number in range(1, MAX_SERVO_OUTPUTS + 1):
            function = self.get_value(f"SERVO{number}_FUNCTION")
            if function is None or isnan(function):
                continue
            function_number = int(function)
            if function_number in functions:
                channels.append(ServoChannel(number, function_number, functions[function_number]))
        return channels

    def control_surface_channels(self) -> list[ServoChannel]:
        """Servo outputs assigned to ailerons, elevators, rudders, elevons or V-tail surfaces."""
        return self._channels_with_functions(CONTROL_SURFACE_FUNCTIONS)

    def tilt_servo_channels(self) -> list[ServoChannel]:
        """Servo outputs assigned to tilt-rotor servos."""
        return self._channels_with_functions(TILT_SERVO_FUNCTIONS)

    def is_tilt_rotor(self) -> bool:
        """True when the QuadPlane tilt-rotor support is enabled."""
        return self._int_value("Q_TILT_ENABLE", 0) == 1

    def tilt_mask(self) -> int:
        """Bitmask of motors that tilt; must be non-zero for a tilt-rotor."""
        return self._int_value("Q_TILT_MASK", 0)

    def tilt_type(self) -> int:
        """Current Q_TILT_TYPE value."""
        return self._int_value("Q_TILT_TYPE", 0)

    def tilt_type_options(self) -> dict[int, str]:
        """Q_TILT_TYPE choices, preferring the firmware metadata."""
        doc = getattr(self.filesystem, "doc_dict", {}).get("Q_TILT_TYPE", {})
        values = doc.get("values")
        if isinstance(values, Mapping) and values:
            options: dict[int, str] = {}
            for key, label in values.items():
                try:
                    options[int(float(key))] = str(label)
                except (TypeError, ValueError):
                    continue
            if options:
                return options
        return dict(Q_TILT_TYPES)

    # ------------------------------------------------------------------ safety checks

    def battery_voltage_status(self) -> tuple[bool, str]:
        """
        Check that the servos have power: battery voltage must exceed the arm voltage.

        The lowest-numbered battery the FC reports is checked against its own ``*_ARM_VOLT``,
        so a vehicle that only uses BATT2 is checked against BATT2_ARM_VOLT. The battery is
        chosen from telemetry, not from ``BATTx_MONITOR``: the parameter cache does not follow
        other ground stations, and a changed monitor only takes effect after a reboot. For the
        same reason ``*_ARM_VOLT`` is read from the FC; until it is, the check fails. That read
        discards the BATTERY_STATUS packets that arrive while it waits, so the reading's age is
        checked again afterwards.

        Returns:
            (ok, message) where message describes the reading for display

        """
        reading = self._fresh_battery_reading() if self.flight_controller.master is not None else None
        arm: tuple[str, float] | None = None
        if reading is not None:
            arm_param = f"{get_battery_parameter_prefix(reading[0])}_ARM_VOLT"
            arm_voltage = self._arm_voltage(arm_param)
            if arm_voltage is None:
                return False, _(
                    "Could not read %(param)s from the flight controller yet, so the battery voltage cannot be checked."
                ) % {"param": arm_param}
            # A reading that went stale while *_ARM_VOLT was read is not used; the next check takes a new one.
            if self._fresh_battery_reading() == reading:
                arm = (arm_param, arm_voltage)
        if reading is None or arm is None:
            if self.flight_controller.master is None or (
                not self._battery_readings and not self.flight_controller.is_battery_monitoring_enabled()
            ):
                return False, _("Battery monitoring is disabled. Enable it so the servo supply voltage can be checked.")
            return False, _("Waiting for battery voltage telemetry...")
        voltage = reading[1]
        arm_param, arm_voltage = arm
        if isnan(voltage):
            return False, _("Battery voltage is unavailable.")
        if voltage <= arm_voltage or voltage <= 0:
            return False, _("Battery voltage %(voltage).2fV must be greater than %(param)s (%(arm).2fV).") % {
                "voltage": voltage,
                "param": arm_param,
                "arm": arm_voltage,
            }
        return True, _("Battery voltage %(voltage).2fV (%(param)s %(arm).2fV)") % {
            "voltage": voltage,
            "param": arm_param,
            "arm": arm_voltage,
        }

    def _arm_voltage(self, param: str) -> float | None:
        """
        ``param`` (a ``*_ARM_VOLT``) as read from the FC during this activation, or None.

        Each parameter is read once, and a failed read is tried again a few seconds after it
        gave up, while heartbeats arrive, so a dead link does not block the window on every check.
        """
        if param in self._arm_voltages:
            return self._arm_voltages[param]
        tried_at = self._arm_voltage_tried_at.get(param)
        if not self._heartbeat_is_fresh() or (tried_at is not None and self._clock() - tried_at < STREAM_RETRY_S):
            return None
        value = self._read_from_fc(param)
        # Stamped after the read, which can wait several seconds before it gives up.
        self._arm_voltage_tried_at[param] = self._clock()
        if value is not None:
            self._arm_voltages[param] = value
        return value

    def rudder_mix_warning(self) -> str:
        """Warn when KFF_RDDRMIX is zero, which hides the FBWA rudder-on-roll response."""
        rudder_mix = self.fc_parameters.get("KFF_RDDRMIX")
        if rudder_mix is not None and rudder_mix == 0 and any(ch.function == 21 for ch in self.control_surface_channels()):
            return _("KFF_RDDRMIX is 0, so the rudder will not respond when the plane is rolled in FBWA.")
        return ""

    # ------------------------------------------------------------------ flight mode and telemetry

    @property
    def current_mode(self) -> int | None:
        """Last flight mode reported by the FC heartbeat, if any."""
        return self._current_mode

    def current_mode_name(self) -> str:
        """Readable name of the current flight mode."""
        if self._current_mode is None:
            return _("unknown")
        return PLANE_MODE_NAMES.get(self._current_mode, str(self._current_mode))

    def bench_command_problem(self) -> str:
        """
        Describe why bench-test commands must not be sent now, or return ``""``.

        Mode changes and live parameter writes need a connection and a recent
        heartbeat from the selected flight controller showing it disarmed. The
        heartbeat also provides the mode to restore when the plugin closes.
        """
        if self.flight_controller.master is None:
            return _("No flight controller connection available")
        if not self._heartbeat_is_fresh():
            return _("Waiting for a heartbeat from the flight controller...")
        if self._armed:
            return _("The vehicle is armed. Disarm it before using this setup.")
        return ""

    def _heartbeat_is_fresh(self) -> bool:
        return self._last_heartbeat is not None and self._clock() - self._last_heartbeat <= HEARTBEAT_TIMEOUT_S

    def _require_disarmed(self) -> None:
        problem = self.bench_command_problem()
        if problem:
            raise ControlSurfaceSetupError(problem)

    def set_flight_mode(self, mode: PlaneMode) -> None:
        """
        Switch the FC to ``mode``, even if it is not one of the configured FLTMODEx.

        Raises:
            ControlSurfaceSetupError: If the vehicle is not known to be disarmed or the FC rejects the mode change

        """
        self._require_disarmed()
        if not self._mode_changed_by_plugin:
            self._initial_mode = self._current_mode
        success, error = self.flight_controller.set_flight_mode(int(mode))
        if not success:
            raise ControlSurfaceSetupError(
                _("Could not switch to %(mode)s: %(error)s") % {"mode": mode.name, "error": error},
            )
        self._mode_changed_by_plugin = True
        self._current_mode = int(mode)

    def restore_initial_mode(self) -> None:
        """Return to the flight mode active before this plugin changed it."""
        if not self._mode_changed_by_plugin or self._initial_mode is None or self.flight_controller.master is None:
            return
        problem = self.bench_command_problem()
        if problem:
            # Never command a mode change unless a fresh heartbeat shows the vehicle disarmed.
            logging_warning(_("The original flight mode was not restored: %(reason)s"), {"reason": problem})
            self._mode_changed_by_plugin = False
            return
        success, error = self.flight_controller.set_flight_mode(self._initial_mode)
        if not success:
            logging_warning(_("Could not restore the original flight mode: %(error)s"), {"error": error})
        self._mode_changed_by_plugin = False

    def discard_stale_telemetry(self) -> None:
        """
        Drop telemetry queued while the plugin was not reading, and forget the last heartbeat.

        Queued packets would otherwise look current: a disarmed HEARTBEAT from before a pause
        could enable bench commands although the vehicle has since been armed, and an old
        SERVO_OUTPUT_RAW could look like an FC reboot. Bench commands wait for a new heartbeat.
        If the queue cannot be emptied, the FC uptime baseline is dropped too, so no reboot is
        assumed from what is left.
        """
        self._servo_pwm.clear()
        self._current_mode = None
        self._armed = None
        self._last_heartbeat = None
        self._forget_battery_state()
        self._last_servo_output = None
        self._servo_wait_since = None
        self._stale_backlog = not self._discard_queued_batches()
        if self._stale_backlog:
            self._boot.uptime_us = None
        self._telemetry.watch_heartbeats()

    def _forget_battery_state(self) -> None:
        self._battery_readings.clear()
        self._battery_wait_since = None
        self._arm_voltages.clear()
        self._arm_voltage_tried_at.clear()

    def _discard_queued_batches(self) -> bool:
        """Discard queued telemetry; True once the queue was seen empty."""
        self._discarding = True
        try:
            return any(self._telemetry.discard_pending_telemetry() for _batch in range(STALE_TELEMETRY_MAX_BATCHES))
        finally:
            self._discarding = False

    def _observe_heartbeat(self, message: Any) -> None:  # noqa: ANN401
        """Take a HEARTBEAT parsed by any reader on the link, unless it is queued telemetry being discarded."""
        if not (self._discarding or self._stale_backlog):
            self._handle_message(message)

    def release_link(self) -> None:
        """Stop watching the link while the plugin is not active; the next activation discards what was queued."""
        self._telemetry.stop_watching_heartbeats()

    def poll_telemetry(self) -> None:
        """Read pending SERVO_OUTPUT_RAW, HEARTBEAT and BATTERY_STATUS messages into the model."""
        if self._telemetry.sync_connection():
            self._servo_pwm.clear()
            self._current_mode = None
            self._armed = None
            self._last_heartbeat = None
            self._forget_battery_state()
            self._last_servo_output = None
            self._servo_wait_since = None
            self._stale_backlog = False
        self._telemetry.watch_heartbeats()
        if self._stale_backlog:
            # Old packets are still queued; no heartbeat is taken, so bench commands stay disabled.
            self._stale_backlog = not self._discard_queued_batches()
            return
        for message in self._telemetry.get_servo_telemetry():
            self._handle_message(message)
        self._retry_silent_servo_stream()

    def _handle_message(self, message: Any) -> None:  # noqa: ANN401
        message_type = message.get_type()
        if message_type == "SERVO_OUTPUT_RAW":
            self._last_servo_output = self._clock()
            self._note_fc_uptime(getattr(message, "time_usec", None))
            first_servo = 1 + 16 * int(getattr(message, "port", 0))
            for index in range(16):
                value = getattr(message, f"servo{index + 1}_raw", None)
                if isinstance(value, int) and value > 0:
                    self._servo_pwm[first_servo + index] = value
        elif message_type == "HEARTBEAT":
            self._current_mode = int(message.custom_mode)
            self._armed = bool(int(message.base_mode) & MAV_MODE_FLAG_SAFETY_ARMED)
            self._last_heartbeat = self._clock()
        elif message_type == "BATTERY_STATUS":
            millivolts = battery_status_millivolts(message.voltages, getattr(message, "voltages_ext", ()))
            self._battery_readings[int(message.id)] = (nan if millivolts < 0 else millivolts / 1000.0, self._clock())
            self._battery_wait_since = None

    def _fresh_battery_reading(self) -> tuple[int, float] | None:
        """
        Id and voltage of the lowest-numbered battery reported within the timeout, else None.

        ArduPilot only sends BATTERY_STATUS for batteries with a monitor running, so this is the
        first battery monitor the FC booted with. A battery whose voltage is unknown is still
        chosen, so the check fails rather than falling back to another battery.

        A stream that stays silent, for example because the FC rebooted and lost the requested
        interval, is re-requested every few seconds while the FC is otherwise talking.
        """
        now = self._clock()
        fresh = [
            (battery_id, voltage)
            for battery_id, (voltage, seen_at) in self._battery_readings.items()
            if now - seen_at <= BATTERY_STATUS_TIMEOUT_S
        ]
        if fresh:
            return min(fresh)
        if self._battery_wait_since is None:
            self._battery_wait_since = now
        elif now - self._battery_wait_since >= STREAM_RETRY_S and not self.bench_command_problem():
            self._battery_wait_since = now
            self._telemetry.request_battery_stream(self._battery_readings.keys())
        return None

    def _retry_silent_servo_stream(self) -> None:
        """
        Re-request SERVO_OUTPUT_RAW when it has gone quiet while the FC is otherwise talking.

        The requested interval is lost when the FC reboots. The outputs then arrive only at the
        SRx_RC_CHAN rate (1 Hz by default on Plane), or not at all, so a gap longer than a few
        intervals means the stream must be requested again. Messages arriving at the slower rate
        do not restart the wait, so the stream is re-requested at most every few seconds.
        """
        now = self._clock()
        if self._last_servo_output is not None and now - self._last_servo_output <= SERVO_OUTPUT_TIMEOUT_S:
            return
        if self._servo_wait_since is None:
            self._servo_wait_since = now
        elif now - self._servo_wait_since >= STREAM_RETRY_S and not self.bench_command_problem():
            self._servo_wait_since = now
            self._telemetry.request_servo_stream()

    def _note_fc_uptime(self, time_usec: object) -> None:
        """
        Track the FC uptime and accept the saved Q_TILT_TYPE as active once the FC has rebooted.

        A reconnect alone is no proof of a reboot. The FC rebooted when its uptime went backwards,
        or when it has been up for less time than has passed since the last reading. Where the
        32-bit uptime may have wrapped, a reboot is not assumed, so the lock stays on.
        """
        if not isinstance(time_usec, int) or isinstance(time_usec, bool) or time_usec < 0:
            return
        now = self._clock()
        boot = self._boot
        if boot.uptime_us is not None:
            elapsed_us = max(0, int((now - boot.seen_at) * 1_000_000))
            may_have_wrapped = boot.uptime_us + elapsed_us + REBOOT_DETECT_TOLERANCE_US >= FC_UPTIME_WRAP_US
            went_back = time_usec + REBOOT_DETECT_TOLERANCE_US < max(boot.uptime_us, elapsed_us)
            if went_back and not may_have_wrapped:
                self._note_reboot()
        boot.uptime_us = time_usec
        boot.seen_at = now

    def refresh_tilt_type(self) -> bool:
        """
        Read Q_TILT_TYPE from the FC on a tilt-rotor; False if that read failed.

        The parameter cache does not follow live writes, so after the step is reopened it can
        still hold the type from before a change. A fresh read keeps the shown value and the
        reboot request right. A failed read suggests the link is down, so the caller can skip
        further reads instead of waiting for each to time out.
        """
        return not self.is_tilt_rotor() or self._fetch_tilt_type() is not None

    def _fetch_tilt_type(self) -> int | None:
        """
        Read Q_TILT_TYPE from the FC, which also updates the cache, or None if it cannot be read.

        Until a read succeeds, tilt calibration stays locked.
        """
        value = self._read_from_fc("Q_TILT_TYPE")
        if value is None:
            self._tilt_type_read = False
            return None
        self._accept_tilt_type(int(value))
        return int(value)

    def _read_from_fc(self, param_name: str) -> float | None:
        """Read ``param_name`` from the FC (which also updates the cache), or None if it cannot be read."""
        try:
            value = self.flight_controller.fetch_param(param_name) if self.flight_controller.master is not None else None
        except (TimeoutError, OSError) as error:
            logging_warning(_("Could not read %(param)s: %(error)s"), {"param": param_name, "error": error})
            return None
        return None if value is None or isnan(value) else value

    def _accept_tilt_type(self, value: int) -> None:
        """Take a Q_TILT_TYPE read from the FC as current, and as the boot type after an unread reboot."""
        self._live_values.pop("Q_TILT_TYPE", None)
        self._cache_at_write.pop("Q_TILT_TYPE", None)
        self._tilt_type_read = True
        if self._boot.reboot_type_unread:
            self._boot.tilt_type = value
            self._boot.reboot_type_unread = False

    def _note_reboot(self) -> None:
        """After a reboot the FC runs with its saved Q_TILT_TYPE; read it, or wait for a later read."""
        self._boot.reboot_type_unread = True
        self._fetch_tilt_type()

    def reboot_flight_controller(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        download_progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        """
        Reboot the FC so a changed Q_TILT_TYPE takes effect, then download its parameters again.

        Inside AMC this uses the parameter editor's own reboot and download, as an upload of a
        parameter that needs a reboot does: it waits for BRD_BOOT_DELAY, and the download also
        updates the FC values of the current step's rows. The reboot drops the connection, which
        clears the parameter cache the plugin reads its channels and settings from. A reboot just
        done here is certain, so the Q_TILT_TYPE the FC now runs with is read without waiting for
        the uptime check. Telemetry restarts on the next poll, which sees the new connection. The
        flight mode to restore on exit is kept: the FC boots in INITIAL_MODE, and leaving the step
        still returns it to the mode it had before.

        Raises:
            ControlSurfaceSetupError: If the vehicle is not known to be disarmed, the FC does not
                reconnect, or the parameters cannot be downloaded

        """
        self._require_disarmed()
        self.release_link()
        error = self._reset_and_reconnect(progress_callback)
        if error or self.flight_controller.master is None:
            raise ControlSurfaceSetupError(
                _("Could not reconnect to the flight controller after the reboot: %(error)s")
                % {"error": error or _("not connected")}
            )
        if not self._download_parameters(download_progress_callback):
            raise ControlSurfaceSetupError(
                _("The flight controller rebooted, but its parameters could not be downloaded. Reconnect to it.")
            )
        self._boot.uptime_us = None
        self._note_reboot()

    def _reset_and_reconnect(self, progress_callback: Callable[[int, int], None] | None) -> str:
        """Reboot the FC and wait for it to reconnect; return an error message, or "" on success."""
        editor = self.parameter_editor
        if editor is None:
            # Standalone use: wait for the FC's own boot delay.
            boot_delay_ms = self.fc_parameters.get("BRD_BOOT_DELAY", 0.0)
            extra_sleep_s = int(boot_delay_ms // 1000 + 1) if not isnan(boot_delay_ms) else 1
            return self.flight_controller.reset_and_reconnect(progress_callback, extra_sleep_s) or ""
        errors: list[str] = []
        reconnected = editor.reset_and_reconnect_workflow(
            fc_reset_required=True,
            fc_reset_unsure=[],
            ask_confirmation=lambda _title, _message: True,  # the user already confirmed the reboot
            show_error=lambda _title, message: errors.append(message),
            progress_callback=progress_callback,
        )
        if reconnected:
            return ""
        return errors[0] if errors else _("unknown error")

    def _download_parameters(self, progress_callback: Callable[[int, int], None] | None) -> bool:
        """Download every FC parameter again into the cache; return whether any arrived."""
        editor = self.parameter_editor
        if editor is not None:
            fc_parameters, _defaults = editor.download_flight_controller_parameters(lambda: progress_callback)
            return bool(fc_parameters)
        # Standalone use: MAVFTP writes files; keep them out of the working directory.
        with TemporaryDirectory() as directory:
            downloaded, _defaults = self.flight_controller.download_params(
                progress_callback,
                parameter_values_filename=Path(directory) / "complete.param",
                parameter_defaults_filename=Path(directory) / "00_default.param",
            )
        return bool(downloaded)

    def servo_pwm(self, servo_number: int) -> int | None:
        """Latest PWM output of ``servo_number`` or None if not received yet."""
        return self._servo_pwm.get(servo_number)

    def stop_telemetry(self) -> None:
        """Restore the default servo output stream interval."""
        self._telemetry.stop_monitoring()

    # ------------------------------------------------------------------ reversal

    def is_servo_reversed(self, channel: ServoChannel) -> bool:
        """Whether SERVOx_REVERSED is set for ``channel``."""
        return self._int_value(channel.param("REVERSED"), 0) == 1

    def _require_function_unchanged(self, channel: ServoChannel) -> None:
        """Refuse a write unless SERVOx_FUNCTION, read from the FC (the cache misses uploads), is unchanged."""
        names = {"param": channel.param("FUNCTION"), "output": f"SERVO{channel.number}"}
        function = self._read_from_fc(names["param"])
        if function is None:
            message = _("Could not read %(param)s from the flight controller, so %(output)s was not changed. Try again.")
        elif int(function) != channel.function:
            message = _("%(param)s changed since this step was opened, so %(output)s was not changed. Reopen the step.")
        else:
            return
        raise ControlSurfaceSetupError(message % names)

    def set_servo_reversed(self, channel: ServoChannel, *, reversed_: bool) -> None:
        """Live-write SERVOx_REVERSED; tilt servos wait for a pending Q_TILT_TYPE reboot."""
        self._require_tilt_type_active(channel)
        self._require_function_unchanged(channel)
        self.write_parameter(channel.param("REVERSED"), 1 if reversed_ else 0)

    def rc_channel(self, axis: StickAxis) -> int:
        """RC input channel mapped to ``axis`` by RCMAP_*."""
        return self._int_value(axis.value, _DEFAULT_RCMAP[axis])

    def is_rc_reversed(self, axis: StickAxis) -> bool:
        """Whether RCx_REVERSED is set for the channel mapped to ``axis``."""
        return self._int_value(f"RC{self.rc_channel(axis)}_REVERSED", 0) == 1

    def refresh_rc_map(self) -> None:
        """
        Read RCMAP_ROLL, RCMAP_PITCH and RCMAP_YAW from the FC, which also updates the cache.

        The cache does not follow other ground stations, so a remap made there would otherwise
        leave the stick rows naming, and writing, the old channels. A failed read keeps the cached
        values and stops the refresh, so a dead link blocks the window for one read timeout, not
        three; the check before each write still catches a remap.
        """
        for axis in StickAxis:
            if self._read_from_fc(axis.value) is None:
                return

    def _require_rc_map_unchanged(self, axis: StickAxis) -> None:
        """Refuse an RCx_REVERSED write unless RCMAP_*, read from the FC, still maps ``axis`` to the shown channel."""
        shown = self.rc_channel(axis)
        names = {"param": axis.value, "output": f"RC{shown}_REVERSED"}
        mapped = self._read_from_fc(axis.value)
        if mapped is None:
            message = _("Could not read %(param)s from the flight controller, so %(output)s was not changed. Try again.")
        elif int(mapped) != shown:
            names["channel"] = f"RC{int(mapped)}"
            message = _(
                "%(param)s now maps this stick to %(channel)s, so %(output)s was not changed. "
                "The row has been updated; check the stick direction again."
            )
        else:
            return
        raise ControlSurfaceSetupError(message % names)

    def set_rc_reversed(self, axis: StickAxis, *, reversed_: bool) -> None:
        """Live-write RCx_REVERSED for the channel mapped to ``axis``, after checking RCMAP_* on the FC."""
        self._require_rc_map_unchanged(axis)
        self.write_parameter(f"RC{self.rc_channel(axis)}_REVERSED", 1 if reversed_ else 0)

    def servo_reversed_parameters(self) -> list[str]:
        """SERVOx_REVERSED names of every control surface."""
        return [channel.param("REVERSED") for channel in self.control_surface_channels()]

    def rc_reversed_parameters(self) -> list[str]:
        """RCx_REVERSED names of the roll, pitch and yaw input channels."""
        return list(dict.fromkeys(f"RC{self.rc_channel(axis)}_REVERSED" for axis in StickAxis))

    # ------------------------------------------------------------------ trim and travel

    def servo_endpoint(self, channel: ServoChannel, kind: EndpointKind) -> int:
        """Current SERVOx_MIN/TRIM/MAX value."""
        defaults = {
            EndpointKind.MIN: DEFAULT_SERVO_MIN_PWM,
            EndpointKind.TRIM: DEFAULT_TRIM_PWM,
            EndpointKind.MAX: DEFAULT_SERVO_MAX_PWM,
        }
        return self._int_value(channel.param(kind.value), defaults[kind])

    def _is_tilt_servo(self, channel: ServoChannel) -> bool:
        return channel.function in TILT_SERVO_FUNCTIONS

    def _endpoint_range(self, channel: ServoChannel, kind: EndpointKind) -> tuple[float, float]:
        return self._doc_range(channel.param(kind.value), SERVO_PWM_MIN, SERVO_PWM_MAX)

    def servo_endpoint_range_warning(self, channel: ServoChannel, kind: EndpointKind, value: int) -> str:
        """
        Return a translated warning when a tilt servo end point is outside the documented range, else ``""``.

        Tilt servos often need end points beyond the documented range to reach the
        forward and vertical angles, so this only warns. Control surfaces are
        blocked by ``validate_servo_endpoint`` instead.
        """
        if not self._is_tilt_servo(channel):
            return ""
        low, high = self._endpoint_range(channel, kind)
        if low <= value <= high:
            return ""
        return _("%(param)s is outside the usual %(min)d-%(max)d µs. Check the servo is not driven against a stop.") % {
            "param": channel.param(kind.value),
            "min": int(low),
            "max": int(high),
        }

    def validate_servo_endpoint(self, channel: ServoChannel, kind: EndpointKind, value: int) -> str:
        """
        Return a translated error if ``value`` is out of range or breaks the end point order, else ``""``.

        Tilt servos may go outside the documented range (see ``servo_endpoint_range_warning``).
        """
        if self._is_tilt_servo(channel):
            if value <= 0:
                return _("%(param)s must be a positive number of microseconds.") % {"param": channel.param(kind.value)}
        else:
            low, high = self._endpoint_range(channel, kind)
            if not low <= value <= high:
                return _("%(param)s must be between %(min)d and %(max)d µs.") % {
                    "param": channel.param(kind.value),
                    "min": int(low),
                    "max": int(high),
                }
        # Bicopter tilt servos use TRIM as the hover position, so they keep the MIN <= TRIM <= MAX rule.
        endpoints = {k: self.servo_endpoint(channel, k) for k in EndpointKind}
        endpoints[kind] = value
        if self._is_tilt_servo(channel) and self.tilt_type() != Q_TILT_TYPE_BICOPTER:
            if endpoints[EndpointKind.MIN] >= endpoints[EndpointKind.MAX]:
                return _("%(min)s must stay below %(max)s.") % {
                    "min": channel.param("MIN"),
                    "max": channel.param("MAX"),
                }
            return ""
        if not endpoints[EndpointKind.MIN] <= endpoints[EndpointKind.TRIM] <= endpoints[EndpointKind.MAX]:
            return _("%(min)s <= %(trim)s <= %(max)s must hold.") % {
                "min": channel.param("MIN"),
                "trim": channel.param("TRIM"),
                "max": channel.param("MAX"),
            }
        return ""

    def set_servo_endpoint(self, channel: ServoChannel, kind: EndpointKind, value: int) -> None:
        """
        Validate and live-write SERVOx_MIN/TRIM/MAX.

        Raises:
            ControlSurfaceSetupError: If the value is invalid, a Q_TILT_TYPE reboot is pending for a tilt
                servo, or the value cannot be written

        """
        self._require_tilt_type_active(channel)
        self._require_function_unchanged(channel)
        error = self.validate_servo_endpoint(channel, kind, value)
        if error:
            raise ControlSurfaceSetupError(error)
        self.write_parameter(channel.param(kind.value), value)

    @staticmethod
    def trim_needs_mechanical_adjustment(trim: int) -> bool:
        """True when trim is more than 50 µs from 1500 µs; adjust the linkage instead."""
        return abs(trim - DEFAULT_TRIM_PWM) > TRIM_WARNING_DELTA_PWM

    def endpoint_parameters(self, channels: Iterable[ServoChannel], kinds: Iterable[EndpointKind]) -> list[str]:
        """Names of the requested endpoint parameters of ``channels``."""
        kinds = tuple(kinds)
        return [channel.param(kind.value) for channel in channels for kind in kinds]

    # ------------------------------------------------------------------ tilt rotor

    def tilt_endpoints(self, channel: ServoChannel) -> tuple[EndpointKind, EndpointKind]:
        """
        Return the (forward-flight, hover) endpoints to adjust for a tilt servo.

        Continuous, binary and vectored-yaw tilt outputs range over SERVOx_MIN..MAX,
        so a non-reversed servo is adjusted at MAX for forward flight (MANUAL) and at
        MIN for hover (QSTABILIZE); reversal swaps them. With a non-zero
        Q_TILT_YAW_ANGLE or Q_TILT_FIX_ANGLE the vertical and level positions lie
        inside that range, so each end point also moves the other position and the
        user repeats both adjustments, as the ArduPilot tilt-rotor setup tips describe.

        Bicopter tilt servos are angle outputs: hover is at SERVOx_TRIM and full
        forward at MIN (MAX when reversed), see ``Tiltrotor::bicopter_output``.
        """
        if self.tilt_type() == Q_TILT_TYPE_BICOPTER:
            forward = EndpointKind.MAX if self.is_servo_reversed(channel) else EndpointKind.MIN
            return forward, EndpointKind.TRIM
        forward, hover = EndpointKind.MAX, EndpointKind.MIN
        if self.is_servo_reversed(channel):
            forward, hover = hover, forward
        return forward, hover

    def tilt_parameters(self) -> list[str]:
        """Tilt servo parameters recorded by the tilt tab: REVERSED and the end points ArduPlane uses."""
        kinds: tuple[EndpointKind, ...] = (EndpointKind.MIN, EndpointKind.MAX)
        if self.tilt_type() == Q_TILT_TYPE_BICOPTER:
            kinds = (EndpointKind.MIN, EndpointKind.TRIM, EndpointKind.MAX)
        channels = self.tilt_servo_channels()
        return [*(channel.param("REVERSED") for channel in channels), *self.endpoint_parameters(channels, kinds)]

    def is_vectored_yaw(self) -> bool:
        """True for Q_TILT_TYPE 2, where Q_OPTIONS bit 10 lets the user test yaw tilt on the bench."""
        return self.tilt_type() == Q_TILT_TYPE_VECTORED_YAW

    def tilt_setting_value(self, param_name: str) -> float | None:
        """Current value of one of the Q_TILT_* settings."""
        return self.get_value(param_name)

    def validate_tilt_setting(self, param_name: str, value: float) -> str:
        """Return a translated range error for a Q_TILT_* setting, or ``""``."""
        defaults = {"Q_TILT_TYPE": (0, 3), "Q_TILT_YAW_ANGLE": (0, 30), "Q_TILT_FIX_ANGLE": (0, 30)}
        low, high = self._doc_range(param_name, *defaults.get(param_name, (-1e9, 1e9)))
        if not low <= value <= high:
            return _("%(param)s must be between %(min)g and %(max)g.") % {"param": param_name, "min": low, "max": high}
        return ""

    def set_tilt_setting(self, param_name: str, value: float) -> None:
        """
        Validate and live-write a Q_TILT_* setting.

        Raises:
            ControlSurfaceSetupError: If the value is invalid or cannot be written

        """
        if param_name not in TILT_SETTING_PARAMETERS:
            raise ControlSurfaceSetupError(_("%(param)s is not a tilt setting") % {"param": param_name})
        if param_name == "Q_TILT_TYPE" and self._boot.reboot_type_unread:
            # The next read becomes the boot type, so a write now would look like the type the FC booted with.
            raise ControlSurfaceSetupError(self.tilt_lock_problem())
        error = self.validate_tilt_setting(param_name, value)
        if error:
            raise ControlSurfaceSetupError(error)
        self.write_parameter(param_name, value)

    def q_options_bits(self) -> dict[int, tuple[str, str]]:
        """
        Q_OPTIONS bits from the firmware metadata as ``{bit: (name, description)}``.

        The metadata text is ``"Name-description"``; the name is shown and the full text
        is the tooltip. Empty when the metadata is not available.
        """
        bitmask = getattr(self.filesystem, "doc_dict", {}).get(Q_OPTIONS, {}).get("Bitmask", {})
        bits: dict[int, tuple[str, str]] = {}
        for bit, text in sorted(bitmask.items()):
            name = str(text).split("-", 1)[0].strip() or str(text)
            if len(name) > Q_OPTIONS_NAME_LENGTH:
                name = name[: Q_OPTIONS_NAME_LENGTH - 1].rstrip() + "…"
            bits[int(bit)] = (name, str(text))
        return bits

    def q_options_value(self) -> int:
        """Current Q_OPTIONS bitmask."""
        return self._int_value(Q_OPTIONS, 0)

    def is_q_option_set(self, bit: int) -> bool:
        """True when Q_OPTIONS bit ``bit`` is set."""
        return bool(self.q_options_value() & (1 << bit))

    def set_q_option(self, bit: int, *, enabled: bool) -> None:
        """
        Set or clear one Q_OPTIONS bit and live-write the bitmask.

        Raises:
            ControlSurfaceSetupError: If the bit is unknown or the value cannot be written

        """
        if not 0 <= bit < Q_OPTIONS_BIT_COUNT:
            raise ControlSurfaceSetupError(_("Q_OPTIONS has no bit %(bit)d") % {"bit": bit})
        self._require_disarmed()
        value = self._fetch_q_options()
        value = value | (1 << bit) if enabled else value & ~(1 << bit)
        self.write_parameter(Q_OPTIONS, value)

    def _fetch_q_options(self) -> int:
        """Read Q_OPTIONS fresh from the FC, so changing one bit never drops bits set elsewhere."""
        value = self._read_from_fc(Q_OPTIONS)
        if value is None:
            raise ControlSurfaceSetupError(
                _("Could not read Q_OPTIONS from the flight controller, so it was not changed. Try again.")
            )
        self._live_values.pop(Q_OPTIONS, None)
        self._cache_at_write.pop(Q_OPTIONS, None)
        return int(value)

    def tilt_lock_problem(self) -> str:
        """Describe why tilt calibration is locked (Q_TILT_TYPE unread or awaiting a reboot), or ``""``."""
        if not self._tilt_type_read or self._boot.reboot_type_unread:
            return _(
                "Could not read Q_TILT_TYPE from the flight controller, so the tilt servos are locked. "
                "Click Read from flight controller in the tilt settings to try again."
            )
        return self._tilt_reboot_message()

    def _tilt_reboot_message(self) -> str:
        """Describe a Q_TILT_TYPE change that needs a reboot before tilt calibration, or ``""``."""
        if self.tilt_type() == self._boot.tilt_type:
            return ""
        return _(
            "Q_TILT_TYPE changed from %(old)d to %(new)d. Reboot the flight controller for the change to take "
            "effect before adjusting the tilt servos: click Reboot flight controller in the tilt settings."
        ) % {"old": self._boot.tilt_type, "new": self.tilt_type()}

    def _require_tilt_type_active(self, channel: ServoChannel) -> None:
        problem = self.tilt_lock_problem() if self._is_tilt_servo(channel) else ""
        if problem:
            raise ControlSurfaceSetupError(problem)

    def tilt_setup_problem(self) -> str:
        """Describe why the tilt-rotor setup cannot start, or ``""`` when it can."""
        if not self.is_tilt_rotor():
            return _("Q_TILT_ENABLE is not 1; this is not a tilt-rotor.")
        if self.tilt_mask() <= 0:
            return _("Q_TILT_MASK must be greater than 0. Set the bits of the motors that tilt.")
        if not self.tilt_servo_channels():
            return _("No servo output is assigned to a tilt servo function (41, 45, 46, 47, 75 or 76).")
        return ""

    # ------------------------------------------------------------------ lifecycle

    def shutdown(self) -> None:
        """Restore the initial flight mode and stop telemetry streams."""
        self.restore_initial_mode()
        self.stop_telemetry()
