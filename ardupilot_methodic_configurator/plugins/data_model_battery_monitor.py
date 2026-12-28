"""
Data model for battery monitor plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass, field
from logging import debug as logging_debug
from logging import warning as logging_warning
from math import inf, isfinite, isnan, nan
from re import escape as re_escape
from re import findall as re_findall
from re import sub as re_sub
from time import monotonic as time_monotonic
from typing import TYPE_CHECKING, NoReturn
from weakref import WeakKeyDictionary

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import (
    get_battery_parameter_prefix,
    get_enabled_battery_ids,
)
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ParameterUnchangedError
from ardupilot_methodic_configurator.data_model_par_dict import is_within_tolerance
from ardupilot_methodic_configurator.internationalization import translations_in_every_language

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

# Battery update interval in milliseconds (used for periodic status requests)
BATTERY_UPDATE_INTERVAL_MS = 500

# BATT_MONITOR types whose voltage is (pin voltage - VLT_OFFSET) * VOLT_MULT in ArduPilot:
# 3 = Analog Voltage Only, 4 = Analog Voltage and Current, 25 = Analog Voltage, Synthetic Current, 28 = AD7091R5
ANALOG_VOLTAGE_MONITOR_TYPES = frozenset({3, 4, 25, 28})

# BATT_MONITOR type 31 = Analog Current Only has a VOLT_MULT parameter but measures no voltage
ANALOG_CURRENT_ONLY_MONITOR_TYPE = 31

# *_OPTIONS bit 6: BATTERY_STATUS carries the resistance-compensated (resting) voltage instead of the measured one
GCS_RESTING_VOLTAGE_OPTION = 1 << 6
# BATTn_OPTIONS bit 8: the battery is for the autopilot's internal use only, so no BATTERY_STATUS is sent for it
INTERNAL_USE_ONLY_OPTION = 1 << 8

# The largest value a float32 parameter can hold; PARAM_SET cannot send a larger one
FLOAT32_MAX = 3.4028234663852886e38

# The backend keeps BATTERY_STATUS samples for up to 3 s (BATTERY_STATUS_CACHE_TIME). After the voltage
# parameters change on the flight controller, wait that long so no reading taken with the old values is used.
FRESH_READING_WAIT_S = 3.0

# A reported voltage below this cannot be calibrated: the sensing pin or multiplier is wrong, or nothing is connected
MIN_REPORTED_VOLTAGE = 1.0

# Ask before staging a multiplier that changes by more than this fraction
MAX_UNCONFIRMED_RATIO_CHANGE = 0.2


@dataclass
class _CalibrationState:
    """Calibration state kept per flight controller, so a step reload does not forget it."""

    # Per battery: the flight controller's voltage parameters last seen, and when a reading taken with them is fresh
    voltage_parameters_seen: dict[int, tuple[object, ...]] = field(default_factory=dict)
    fresh_reading_after: dict[int, float] = field(default_factory=dict)
    # Per parameter: the change reason text this tool generated last, so exactly that text is replaced next time
    generated_reasons: dict[str, str] = field(default_factory=dict)


_CALIBRATION_STATE: WeakKeyDictionary[FlightController, _CalibrationState] = WeakKeyDictionary()

# A number as it appears in a generated calibration change reason
# (format_voltage and format_parameter_value give plain decimals with no trailing zeros)
_REASON_NUMBER_PATTERN = r"\d+(?:\.\d+)?"
# The untranslated change reason text, which must match the msgids in apply_voltage_calibration()
_ENGLISH_CALIBRATED_PREFIX = "Calibrated:"
_ENGLISH_CALIBRATION_DETAILS = "multimeter {measured} V, flight controller reported {reported} V with {old} as multiplier."


def _generated_reason_pattern(prefix: str, details: str) -> str:
    """Return a regular expression matching a generated calibration change reason with any numbers in it."""
    pattern = re_escape(prefix + " " + details)
    for placeholder in ("measured", "reported", "old"):
        pattern = pattern.replace(re_escape("{" + placeholder + "}"), _REASON_NUMBER_PATTERN)
    return f"(?:{pattern})"


# Parameters a battery's voltage reading depends on; each is read from the flight controller before calibrating
VOLTAGE_PARAMETER_SUFFIXES = ("MONITOR", "I2C_BUS", "VOLT_PIN", "VLT_OFFSET", "VOLT_MULT", "OPTIONS")

# Seconds to wait for the flight controller to answer a read of the voltage multiplier
VOLT_MULT_READ_TIMEOUT_S = 2

# Decimal places used for the staged multiplier
VOLT_MULT_DECIMALS = 4


class FlightControllerValuesChangedError(ValueError):
    """The flight controller's voltage parameters differ from the last download; the cache and table rows were updated."""


def calculate_voltage_multiplier(current_multiplier: float, reported_voltage: float, measured_voltage: float) -> float:
    """
    Calculate the voltage multiplier that makes the reported voltage match the measured one.

    ArduPilot computes the battery voltage as ``(pin_voltage - VLT_OFFSET) * VOLT_MULT``, so the reported voltage is
    proportional to the multiplier and the corrected multiplier is ``current * measured / reported``.

    Raises:
        ValueError: if any input is missing, non-finite, not positive, or the reported voltage is near zero,
            or if the result rounds to zero or does not fit a float32 parameter.

    """
    if not isfinite(measured_voltage) or measured_voltage <= 0:
        raise ValueError(_("Enter the measured battery voltage as a positive number of volts."))
    if not isfinite(reported_voltage) or reported_voltage < MIN_REPORTED_VOLTAGE:
        raise ValueError(
            _(
                "The flight controller reports {voltage} V, which is too low to calibrate. "
                "Check the battery is connected and the voltage pin parameter is correct."
            ).format(voltage=f"{reported_voltage:.2f}")
        )
    if not isfinite(current_multiplier) or current_multiplier <= 0:
        raise ValueError(_("The flight controller's current voltage multiplier must be a positive number."))
    new_multiplier = round(current_multiplier * measured_voltage / reported_voltage, VOLT_MULT_DECIMALS)
    if new_multiplier <= 0:
        raise ValueError(
            _("The calculated voltage multiplier rounds to zero. Check the measured voltage and the voltage pin.")
        )
    if new_multiplier > FLOAT32_MAX:
        raise ValueError(
            _("The calculated voltage multiplier is too large for the flight controller. Check the measured voltage.")
        )
    return new_multiplier


def _same_voltage_parameters(previous: tuple[object, ...], current: tuple[object, ...]) -> bool:
    """Return True if every value is missing in both or within tolerance in both."""

    def same(before: object, after: object) -> bool:
        if isinstance(before, (int, float)) and isinstance(after, (int, float)):
            return is_within_tolerance(float(after), float(before))
        return before == after

    return len(previous) == len(current) and all(same(before, after) for before, after in zip(previous, current, strict=True))


def format_parameter_value(value: float) -> str:
    """Format a parameter value with up to six decimals, so differences the voltage format would hide still show."""
    return format(value, ".6f").rstrip("0").rstrip(".")


def format_voltage(voltage: float) -> str:
    """Format a voltage with millivolt resolution, the resolution of MAVLink BATTERY_STATUS, without trailing zeros."""
    return format(voltage, ".3f").rstrip("0").rstrip(".")


@dataclass
class VoltageCalibrationProposal:
    """A proposed voltage multiplier, with the readings it was derived from and any warnings to confirm."""

    battery_id: int
    parameter_name: str
    measured_voltage: float
    reported_voltage: float
    old_multiplier: float
    new_multiplier: float
    warnings: list[str] = field(default_factory=list)

    @property
    def new_value_text(self) -> str:
        """Return the multiplier as the string staged into the parameter table."""
        return format(self.new_multiplier, f".{VOLT_MULT_DECIMALS}f").rstrip("0").rstrip(".")

    @property
    def old_value_text(self) -> str:
        """Return the multiplier the flight controller used for the reported voltage."""
        return format_parameter_value(self.old_multiplier)


class BatteryMonitorDataModel:
    """
    Data model for battery monitor plugin.

    This class provides business logic for monitoring battery voltage and current,
    reusing backend methods from the flight controller.

    Streaming Resilience:
        This implementation provides automatic recovery if the battery status stream
        is lost. The stream is re-requested whenever get_battery_statuses() indicates
        a lost connection (via message return value). The plugin only marks the stream
        as established when actual data is received, providing resilience against:
        - Initial response delays
        - Stream interruptions and reconnections
        - Communication glitches

    Design:
        - First call to get_battery_statuses() requests periodic updates from the FC
        - Stream request is attempted every call until data is actually received
        - Once data flows, subsequent calls read cached data unless the monitor count changes
        - If stream is lost (indicated by message from get_battery_statuses()), the flag
          resets and re-request happens on next call (automatic recovery)
        - Status indicators (safe/critical/disabled/unavailable) guide user about data validity
    """

    def __init__(self, flight_controller: FlightController, parameter_editor: ParameterEditor | None = None) -> None:
        self.flight_controller = flight_controller
        self.parameter_editor = parameter_editor
        self._got_battery_status = False
        self._battery_status_interval_microseconds: int | None = None
        self._battery_status_connection = flight_controller.master
        self._calibration_state = _CALIBRATION_STATE.setdefault(flight_controller, _CalibrationState())

    def get_enabled_battery_ids(self) -> list[int]:
        """Return the configured battery IDs, even while telemetry is unavailable."""
        return get_enabled_battery_ids(self.flight_controller.fc_parameters)

    def is_battery_monitoring_enabled(self) -> bool:
        """
        Check whether any configured battery monitor is enabled.

        Returns:
            bool: True if battery monitoring is enabled, False otherwise

        """
        if self.flight_controller.master is None:
            logging_debug(_("Flight controller not connected, cannot check battery monitoring status."))
            return False
        return self.flight_controller.is_battery_monitoring_enabled()

    def get_battery_statuses(self) -> dict[int, tuple[float, float]] | None:
        """Get recent battery readings keyed by the zero-based MAVLink battery ID."""
        master = self.flight_controller.master
        if master is not self._battery_status_connection:
            self._battery_status_connection = master
            self._got_battery_status = False
            self._battery_status_interval_microseconds = None
        if master is None:
            self._got_battery_status = False
            logging_debug(_("Flight controller not connected, cannot get battery status."))
            return None
        if not self.is_battery_monitoring_enabled():
            self._got_battery_status = False
            return None

        # ArduPilot sends one enabled battery per interval, in round-robin order.
        monitor_count = max(1, len(self.get_enabled_battery_ids()))
        interval_microseconds = BATTERY_UPDATE_INTERVAL_MS * 1000 // monitor_count
        if not self._got_battery_status or interval_microseconds != self._battery_status_interval_microseconds:
            success, _message = self.flight_controller.request_periodic_battery_status(interval_microseconds)
            if success:
                self._battery_status_interval_microseconds = interval_microseconds

        battery_statuses, message = self.flight_controller.get_battery_statuses()

        if message:
            if self._got_battery_status:
                logging_warning(message)
                self._got_battery_status = False
            else:
                logging_debug(message)
        elif battery_statuses:
            self._got_battery_status = True

        return battery_statuses

    def get_voltage_thresholds(self, battery_id: int) -> tuple[float, float]:
        """
        Get battery voltage thresholds for safety indication.

        Returns:
            tuple[float, float]: (min_voltage, max_voltage) for safe operation

        """
        if self.flight_controller.master is None or not self.flight_controller.fc_parameters:
            logging_warning(_("Flight controller connection required for voltage threshold check"))
            return (nan, nan)

        if battery_id == 0:
            return self.flight_controller.get_voltage_thresholds()
        min_voltage = self.flight_controller.fc_parameters.get(f"{get_battery_parameter_prefix(battery_id)}_ARM_VOLT", 0.0)
        return (min_voltage, inf) if min_voltage > 0 else (nan, nan)

    def get_voltage_status(self, battery_id: int, voltage: float | None) -> str:
        """
        Get the battery voltage status as a string.

        Returns:
            str: "safe", "critical", "disabled", or "unavailable"

        """
        if not self.is_battery_monitoring_enabled():
            return _("disabled")

        if voltage is None or isnan(voltage):
            return _("unavailable")
        min_voltage, max_voltage = self.get_voltage_thresholds(battery_id)

        if isnan(min_voltage) or isnan(max_voltage):
            return _("unavailable")
        if min_voltage < voltage < max_voltage:
            return _("safe")
        return _("critical")

    def get_battery_status_color(self, battery_id: int, voltage: float | None) -> str:
        """
        Get the color code for battery status display.

        Returns:
            str: Color name ("green", "red", or "gray")

        """
        status = self.get_voltage_status(battery_id, voltage)
        if status == _("safe"):
            return "green"
        if status == _("critical"):
            return "red"
        return "gray"

    def refresh_connection_status(self) -> bool:
        """
        Check if flight controller connection is active.

        Returns:
            bool: True if connected, False otherwise

        """
        return self.flight_controller.master is not None

    def stop_monitoring(self) -> None:
        """
        Stop periodic battery status updates.

        Should be called when the plugin is deactivated. This resets the internal flag
        to indicate the plugin is no longer actively monitoring.

        Note: The backend periodic stream intentionally persists after deactivation.
        This design allows:
        - Other components to continue using the battery data stream
        - Quick re-activation without re-requesting the stream
        - Reduced MAVLink traffic when multiple consumers need battery data

        The stream will be re-requested only if needed when the plugin is re-activated
        and the flag indicates no active monitoring.
        """
        if self._got_battery_status:
            self._got_battery_status = False
            logging_debug(_("Battery monitoring stopped"))

    # ==================== VOLTAGE CALIBRATION ====================

    @staticmethod
    def get_voltage_multiplier_parameter_name(battery_id: int) -> str:
        """Return the voltage multiplier parameter of a zero-based battery ID, such as BATT_VOLT_MULT."""
        return f"{get_battery_parameter_prefix(battery_id)}_VOLT_MULT"

    def get_voltage_calibration_unavailable_reason(self, battery_id: int) -> str:
        """
        Explain why the voltage of this battery cannot be calibrated, or return an empty string if it can.

        Only analog monitors scale a pin voltage by a multiplier; digital monitors (I2C, DroneCAN, SMBus, ESC
        telemetry ...) report a voltage measured by the sensor itself, which has no multiplier to calibrate.
        """
        return self._flight_controller_calibration_issue(battery_id) or self._parameter_table_calibration_issue(battery_id)

    def _flight_controller_calibration_issue(self, battery_id: int) -> str:
        """Check the connection, monitor type and multiplier on the flight controller."""
        if self.flight_controller.master is None or not self.flight_controller.fc_parameters:
            return _("Connect to the flight controller to calibrate the battery voltage.")
        self._record_voltage_parameters()
        issue = self._monitor_type_calibration_issue(battery_id) or self._voltage_settings_calibration_issue(battery_id)
        if issue:
            return issue
        if self._waiting_for_fresh_reading(battery_id):
            return _("Waiting for a voltage reading taken with the flight controller's current battery settings...")
        return ""

    def _voltage_settings_calibration_issue(self, battery_id: int) -> str:
        """Check that the flight controller has a usable multiplier and reports the measured voltage."""
        prefix = get_battery_parameter_prefix(battery_id)
        name = self.get_voltage_multiplier_parameter_name(battery_id)
        if name not in self.flight_controller.fc_parameters:
            return _("The flight controller has no {name} parameter.").format(name=name)
        multiplier = float(self.flight_controller.fc_parameters[name])
        if multiplier <= 0:
            return _(
                "{name} is {value} on the flight controller, so it reports no battery voltage. "
                "Set it from the voltage sensor's documentation and upload it, then calibrate."
            ).format(name=name, value=format_voltage(multiplier))
        options = int(self.flight_controller.fc_parameters.get(f"{prefix}_OPTIONS", 0))
        if options & INTERNAL_USE_ONLY_OPTION:
            return _(
                "Bit 8 of {prefix}_OPTIONS is set, so the battery is for the autopilot's internal use only "
                "and the flight controller sends no voltage reading for it. "
                "Clear that bit and upload it, then calibrate."
            ).format(prefix=prefix)
        if options & GCS_RESTING_VOLTAGE_OPTION:
            return _(
                "Bit 6 of {prefix}_OPTIONS is set, so the flight controller reports a resistance-compensated voltage. "
                "Clear that bit and upload it, then calibrate."
            ).format(prefix=prefix)
        return ""

    def _monitor_type_calibration_issue(self, battery_id: int) -> str:
        """Check that the battery's monitor type scales a measured voltage by a multiplier."""
        prefix = get_battery_parameter_prefix(battery_id)
        monitor = int(self.flight_controller.fc_parameters.get(f"{prefix}_MONITOR", 0))
        if monitor == 0:
            return _("Battery monitoring is disabled ({prefix}_MONITOR is 0).").format(prefix=prefix)
        if monitor == ANALOG_CURRENT_ONLY_MONITOR_TYPE:
            return _(
                "{prefix}_MONITOR is {monitor}, which measures current only, so there is no voltage to calibrate."
            ).format(prefix=prefix, monitor=monitor)
        if monitor not in ANALOG_VOLTAGE_MONITOR_TYPES:
            return _(
                "{prefix}_MONITOR is {monitor}, which has no voltage multiplier to calibrate. "
                "Voltage calibration applies to monitor types 3, 4, 25 and 28; "
                "see the monitor's documentation for its own calibration."
            ).format(prefix=prefix, monitor=monitor)
        return ""

    def _record_voltage_parameters(self) -> None:
        """
        Note the flight controller's voltage parameters of every battery, and start a wait for any that changed.

        Every enabled battery is recorded on each check, not only the selected one, so a change is noticed
        even for a battery that is selected for the first time after an upload.
        """
        fc_parameters = self.flight_controller.fc_parameters
        now = time_monotonic()
        for battery_id in set(get_enabled_battery_ids(fc_parameters)) | set(self._calibration_state.voltage_parameters_seen):
            prefix = get_battery_parameter_prefix(battery_id)
            parameters = tuple(fc_parameters.get(f"{prefix}_{suffix}") for suffix in VOLTAGE_PARAMETER_SUFFIXES)
            previous = self._calibration_state.voltage_parameters_seen.get(battery_id)
            self._calibration_state.voltage_parameters_seen[battery_id] = parameters
            # The first observation also waits: the values may have changed just before it.
            # A live read stores the exact float32 the FC sent, so values within tolerance count as unchanged.
            if previous is None or not _same_voltage_parameters(previous, parameters):
                self._calibration_state.fresh_reading_after[battery_id] = now + FRESH_READING_WAIT_S

    def _waiting_for_fresh_reading(self, battery_id: int) -> bool:
        """
        Return True until readings taken with the flight controller's current voltage parameters arrive.

        A reading received before an upload was scaled with the old multiplier; pairing it with the uploaded
        multiplier would apply the correction twice.
        """
        return time_monotonic() < self._calibration_state.fresh_reading_after.get(battery_id, 0.0)

    def _parameter_table_calibration_issue(self, battery_id: int) -> str:
        """Check that the multiplier is an editable row of the current configuration step."""
        name = self.get_voltage_multiplier_parameter_name(battery_id)
        if self.parameter_editor is None:
            return _("Voltage calibration needs the parameter editor.")
        if name not in self.parameter_editor.current_step_parameters:
            return _("{name} is not in this step's parameter table. Add it to the table to calibrate the voltage.").format(
                name=name
            )
        if not self.parameter_editor.current_step_parameters[name].is_editable:
            return _("{name} is not editable in this step.").format(name=name)
        prefix = get_battery_parameter_prefix(battery_id)
        for related_name in (f"{prefix}_MONITOR", f"{prefix}_I2C_BUS", f"{prefix}_VOLT_PIN", f"{prefix}_VLT_OFFSET"):
            related = self.parameter_editor.current_step_parameters.get(related_name)
            # Some monitors, such as the AD7091R5 on its fixed bus, have no I2C bus parameter for the FC to report
            needs_fc_value = not related_name.endswith("_I2C_BUS")
            if related is not None and needs_fc_value and not related.has_fc_value:
                return _(
                    "{name} in the parameter table has no flight controller value. "
                    "Upload it, or reconnect to download the parameters again: "
                    "the voltage reading uses the flight controller's sensor settings."
                ).format(name=related_name)
            if related is not None and related.is_different_from_fc:
                return _(
                    "{name} in the parameter table differs from the flight controller. "
                    "Upload it first: the voltage reading uses the flight controller's sensor settings."
                ).format(name=related_name)
        return ""

    def table_value_matches_flight_controller(self, parameter_name: str) -> bool:
        """Return True if the table row's new value is within tolerance of the flight controller's, so not uploadable."""
        if self.parameter_editor is None:
            return False
        row = self.parameter_editor.current_step_parameters.get(parameter_name)
        return row is not None and row.has_fc_value and not row.is_different_from_fc

    def get_table_value_text(self, parameter_name: str) -> str:
        """Return the new value of a parameter as the current step's table shows it."""
        if self.parameter_editor is None or parameter_name not in self.parameter_editor.current_step_parameters:
            return ""
        return self.parameter_editor.current_step_parameters[parameter_name].value_as_string

    def propose_voltage_multiplier(self, battery_id: int, measured_voltage: float) -> VoltageCalibrationProposal:
        """
        Propose a new voltage multiplier from a multimeter reading and the flight controller's reported voltage.

        The reported voltage was computed with the multiplier stored on the flight controller,
        so that value, not the table's unsaved new value, is the base for the correction.

        Raises:
            ValueError: with a translated message if the calibration cannot be calculated.

        """
        reason = self.get_voltage_calibration_unavailable_reason(battery_id)
        if reason:
            raise ValueError(reason)
        statuses = self.get_battery_statuses() or {}
        status = statuses.get(battery_id)
        if status is None or isnan(status[0]):
            no_reading = _("No voltage reading from battery {number}. Wait for the voltage to appear and try again.").format(
                number=battery_id + 1
            )
            self._explain_missing_reading(battery_id, no_reading)
        reported_voltage = status[0]
        name = self.get_voltage_multiplier_parameter_name(battery_id)
        old_multiplier = self._read_voltage_multiplier_from_flight_controller(name)
        # The live reads update the rows' FC values: a sensor row within tolerance of the download can differ now
        table_issue = self._parameter_table_calibration_issue(battery_id)
        if table_issue:
            raise FlightControllerValuesChangedError(table_issue)
        new_multiplier = calculate_voltage_multiplier(old_multiplier, reported_voltage, measured_voltage)

        proposal = VoltageCalibrationProposal(
            battery_id=battery_id,
            parameter_name=name,
            measured_voltage=measured_voltage,
            reported_voltage=reported_voltage,
            old_multiplier=old_multiplier,
            new_multiplier=new_multiplier,
        )
        ratio = measured_voltage / reported_voltage
        if abs(ratio - 1.0) > MAX_UNCONFIRMED_RATIO_CHANGE:
            proposal.warnings.append(
                _(
                    "The measured voltage differs from the reported voltage by {percent:.0f}%. "
                    "Check the multimeter reading, the voltage pin and that the right battery is selected."
                ).format(percent=abs(ratio - 1.0) * 100)
            )
        parameter = self.parameter_editor.current_step_parameters[name]  # type: ignore[union-attr]
        if parameter.max_value is not None and new_multiplier > parameter.max_value:
            proposal.warnings.append(
                _("{value} is above the maximum of {limit} for {name}.").format(
                    value=proposal.new_value_text, limit=parameter.max_value, name=name
                )
            )
        if parameter.min_value is not None and new_multiplier < parameter.min_value:
            proposal.warnings.append(
                _("{value} is below the minimum of {limit} for {name}.").format(
                    value=proposal.new_value_text, limit=parameter.min_value, name=name
                )
            )
        proposal.warnings.extend(self._staged_options_warnings(battery_id))
        # Same comparisons the editor uses: warn only when the row shows a difference and staging will replace it
        if parameter.is_different_from_fc and not is_within_tolerance(parameter.get_new_value(), new_multiplier):
            proposal.warnings.append(
                _(
                    "The table's new value for {name} ({table}) differs from the flight controller's ({fc}). "
                    "The calibration starts from the flight controller value and replaces the table's value."
                ).format(name=name, table=parameter.value_as_string, fc=proposal.old_value_text)
            )
        return proposal

    def _staged_options_warnings(self, battery_id: int) -> list[str]:
        """
        Warn about a staged BATTn_OPTIONS change that would stop the new multiplier from being checked.

        The flight controller's own value has neither bit set, or calibration is refused before this,
        so a bit set in the table is a change that takes effect when the table is uploaded.
        """
        name = f"{get_battery_parameter_prefix(battery_id)}_OPTIONS"
        row = None if self.parameter_editor is None else self.parameter_editor.current_step_parameters.get(name)
        if row is None or not row.is_different_from_fc:
            return []
        options = int(row.get_new_value())
        warnings = []
        if options & INTERNAL_USE_ONLY_OPTION:
            warnings.append(
                _(
                    "{name} in the parameter table sets bit 8 (internal use only). After it is uploaded the flight "
                    "controller sends no voltage reading for this battery, so the new multiplier cannot be checked."
                ).format(name=name)
            )
        if options & GCS_RESTING_VOLTAGE_OPTION:
            warnings.append(
                _(
                    "{name} in the parameter table sets bit 6 (resistance-compensated voltage). After it is uploaded "
                    "the reported voltage is compensated, so it cannot be compared with the multimeter to check "
                    "the new multiplier."
                ).format(name=name)
            )
        return warnings

    def _explain_missing_reading(self, battery_id: int, no_reading: str) -> NoReturn:
        """
        Read BATTn_OPTIONS from the flight controller to explain a missing voltage reading.

        A cached value can be missing or stale, which would hide bit 8 (no BATTERY_STATUS is sent).

        Raises:
            ValueError: always, with the options issue if there is one, else with no_reading.
            FlightControllerValuesChangedError: if the value read differs from the download, after updating it.

        """
        options_name = f"{get_battery_parameter_prefix(battery_id)}_OPTIONS"
        cached = self.flight_controller.fc_parameters.get(options_name)
        try:
            changed = self._store_live_value(options_name, self._fetch_parameter(options_name), cached)
        except ValueError:
            changed = False
        message = self._voltage_settings_calibration_issue(battery_id) or no_reading
        if changed:
            self._record_voltage_parameters()
            raise FlightControllerValuesChangedError(message)
        raise ValueError(message)

    def _store_live_value(self, parameter_name: str, live: float, cached: float | None) -> bool:
        """
        Write a value read from the flight controller to the cache and the table row.

        fetch_param() already writes the cache, so the caller passes the value cached before the read.

        Returns:
            bool: True if the value read differs from the cached one.

        """
        self.flight_controller.fc_parameters[parameter_name] = live
        if self.parameter_editor is not None and parameter_name in self.parameter_editor.current_step_parameters:
            self.parameter_editor.current_step_parameters[parameter_name].set_fc_value(live)
        return cached is None or live != cached

    def _read_voltage_multiplier_from_flight_controller(self, name: str) -> float:
        """
        Read the voltage parameters the flight controller is using now, not the cached download.

        The cache can be stale, for example when the readback after an upload failed and was not retried.
        A value that differs is written to the cache and to the table row's flight controller value.

        Raises:
            ValueError: with a translated message if a value cannot be read.
            FlightControllerValuesChangedError: if a value differs from the download, after updating it.

        """
        prefix = name.removesuffix("_VOLT_MULT")
        # OPTIONS is read even when the download lacks it: a missing value would hide bits 6 and 8
        names = [
            f"{prefix}_{suffix}"
            for suffix in VOLTAGE_PARAMETER_SUFFIXES
            if f"{prefix}_{suffix}" in self.flight_controller.fc_parameters or suffix == "OPTIONS"
        ]
        changed = ""
        for parameter_name in names:
            cached_value = self.flight_controller.fc_parameters.get(parameter_name)
            cached = None if cached_value is None else float(cached_value)
            try:
                live = self._fetch_parameter(parameter_name)
            except ValueError as exc:
                if not changed:
                    raise
                # A row already changed: report it like a changed value so the table is refreshed
                self._record_voltage_parameters()
                raise FlightControllerValuesChangedError(str(exc)) from exc
            # Every value read is kept, even one within tolerance, so the row's FC value matches what the FC holds
            self._store_live_value(parameter_name, live, cached)
            if cached is None:
                changed = changed or _(
                    "{name} was missing from the last download; the flight controller has {live}. "
                    "Waiting for a new voltage reading, then try again."
                ).format(name=parameter_name, live=format_parameter_value(live))
            elif not is_within_tolerance(live, cached):
                changed = changed or _(
                    "{name} on the flight controller is {live}, not {cached} as last downloaded. "
                    "Waiting for a new voltage reading, then try again."
                ).format(name=parameter_name, live=format_parameter_value(live), cached=format_parameter_value(cached))
        if changed:
            # Recording the values read starts the wait for a voltage reading taken with them
            self._record_voltage_parameters()
            raise FlightControllerValuesChangedError(changed)
        return float(self.flight_controller.fc_parameters[name])

    def _fetch_parameter(self, name: str) -> float:
        """Read one parameter from the flight controller, raising a translated ValueError if it does not answer."""
        try:
            value = self.flight_controller.fetch_param(name, timeout=VOLT_MULT_READ_TIMEOUT_S)
        except (TimeoutError, OSError):
            value = None
        if value is None:
            raise ValueError(
                _("Could not read {name} from the flight controller. Check the connection and try again.").format(name=name)
            )
        return float(value)

    def apply_voltage_calibration(self, proposal: VoltageCalibrationProposal) -> bool:
        """
        Stage the proposed multiplier as the parameter's new value in the current step; never upload it.

        Returns:
            bool: True if the new value was staged, False if the table already holds that value.

        """
        if self.parameter_editor is None or proposal.parameter_name not in self.parameter_editor.current_step_parameters:
            raise ValueError(_("{name} is not in this step's parameter table.").format(name=proposal.parameter_name))
        parameter = self.parameter_editor.current_step_parameters[proposal.parameter_name]
        # Notes the user typed but has not saved yet are kept; text from an earlier calibration is replaced.
        # Every number is followed by words, so digits typed straight after the text are not read as part of a number.
        calibrated_prefix = _("Calibrated:")
        details_template = _("multimeter {measured} V, flight controller reported {reported} V with {old} as multiplier.")
        # Text saved with any shipped UI language is recognised. Every prefix is paired with every details text, because
        # a catalogue may translate one before the other, and text saved before that must still match after it.
        prefixes = dict.fromkeys((calibrated_prefix, *translations_in_every_language(_ENGLISH_CALIBRATED_PREFIX)))
        details_texts = dict.fromkeys((details_template, *translations_in_every_language(_ENGLISH_CALIBRATION_DETAILS)))
        generated_pattern = "|".join(
            _generated_reason_pattern(prefix, details) for prefix in prefixes for details in details_texts
        )
        # Remove exactly the text generated last: this session's, or the one saved in the file before reopening it.
        # Read on its own, the saved reason ends where the generated text ends, so digits typed after it are kept.
        generated_before = re_findall(generated_pattern, parameter.change_reason_on_file)
        # A saved reason is kept only when an earlier calibration wrote it, so the notes saved with it are not lost
        pending_reason = parameter.change_reason if parameter.is_change_reason_dirty or generated_before else ""
        last_generated = self._calibration_state.generated_reasons.get(proposal.parameter_name, "")
        for exact_text in (last_generated, *generated_before):
            if exact_text and exact_text in pending_reason:
                pending_reason = pending_reason.replace(exact_text, "", 1)
        pending_reason = "; ".join(
            note for note in (part.strip() for part in re_sub(generated_pattern, "", pending_reason).split(";")) if note
        )
        try:
            parameter.set_new_value(proposal.new_value_text, ignore_out_of_range=True)
        except ParameterUnchangedError:
            return False
        reason = (
            calibrated_prefix
            + " "
            + details_template.format(
                measured=format_voltage(proposal.measured_voltage),
                reported=format_voltage(proposal.reported_voltage),
                old=proposal.old_value_text,
            )
        )
        parameter.set_change_reason(f"{pending_reason}; {reason}" if pending_reason else reason)
        self._calibration_state.generated_reasons[proposal.parameter_name] = reason
        return True
