"""
Data models for ERR message availability check and subsystem error/failsafe analysis.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-FileCopyrightText: 2026 PhysicalFleet <360193358+physicalfleet-dev-team@users.noreply.github.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass, field
from typing import Literal

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    AvailabilityIssue,
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
    LogAvailabilityResult,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityState

Severity = Literal["informational", "warning", "critical"]


@dataclass(frozen=True)
class ErrSubsystem:
    """
    Meaning of the ERR messages that one ArduPilot subsystem writes.

    `resolved_code` is the ECode that marks the end of the error or failsafe, or None when ECode 0 is a
    regular value (flight mode number, EKF lane) or the subsystem never logs a resolution. A `resolved_code`
    record that ends no logged error is ignored, unless `codes` describes it: then it is reported on its own.
    `unresolved_on` lists the vehicles that never log a resolution for this subsystem.
    """

    name: str
    severity: Severity
    codes: dict[int, str] = field(default_factory=dict)
    resolved_code: int | None = 0
    review_params: tuple[str, ...] = ()
    unresolved_on: tuple[str, ...] = ()


# ERR Subsys and ECode values from libraries/AP_Logger/AP_Logger.h (LogErrorSubsystem and LogErrorCode), and their use by the
# vehicles and libraries that call LOGGER_WRITE_ERROR, at ArduPilot commit e87d40e:
# https://github.com/ArduPilot/ardupilot/blob/e87d40e0f3dcbefa3059da39fc015dd1a1b1774d/libraries/AP_Logger/AP_Logger.h#L114-L189
_FAILSAFE_OCCURRED = {1: _("failsafe triggered")}
_UNHEALTHY = {4: _("unhealthy")}

ERR_SUBSYSTEMS: dict[int, ErrSubsystem] = {
    1: ErrSubsystem(_("Main loop"), "warning", {1: _("INS sample delay")}, resolved_code=None),
    2: ErrSubsystem(_("Radio"), "warning", {2: _("late RC frames")}, resolved_code=None),
    3: ErrSubsystem(_("Compass"), "warning", _UNHEALTHY),
    5: ErrSubsystem(_("Radio failsafe"), "critical", _FAILSAFE_OCCURRED, review_params=("FS_THR_ENABLE",)),
    6: ErrSubsystem(
        _("Battery failsafe"), "critical", _FAILSAFE_OCCURRED, resolved_code=None, review_params=("BATT_FS_LOW_ACT",)
    ),
    8: ErrSubsystem(_("GCS failsafe"), "critical", _FAILSAFE_OCCURRED, review_params=("FS_GCS_ENABLE",)),
    9: ErrSubsystem(_("Fence breach"), "warning", review_params=("FENCE_ACTION",)),
    10: ErrSubsystem(_("Flight mode change failed"), "warning", resolved_code=None),
    11: ErrSubsystem(_("GPS"), "warning", {2: _("GPS glitch")}),
    12: ErrSubsystem(
        _("Crash check"),
        "critical",
        {1: _("crash detected"), 2: _("loss of control detected")},
        resolved_code=None,
        review_params=("FS_CRASH_CHECK",),
    ),
    13: ErrSubsystem(_("Flip"), "informational", {2: _("flip abandoned")}, resolved_code=None),
    15: ErrSubsystem(
        _("Parachute"),
        "warning",
        {2: _("not released, too low"), 3: _("not released, landed")},
        resolved_code=None,
    ),
    # ArduSub logs bad EKF variance but never its recovery
    16: ErrSubsystem(
        _("EKF check"),
        "warning",
        {2: _("bad EKF variance")},
        review_params=("FS_EKF_THRESH",),
        unresolved_on=("ArduSub",),
    ),
    17: ErrSubsystem(_("EKF failsafe"), "critical", _FAILSAFE_OCCURRED, review_params=("FS_EKF_ACTION",)),
    18: ErrSubsystem(_("Barometer"), "warning", {**_UNHEALTHY, 2: _("barometer glitch"), 3: _("bad depth")}),
    19: ErrSubsystem(_("CPU failsafe"), "critical", {1: _("main loop stalled")}),
    20: ErrSubsystem(
        _("ADS-B failsafe"),
        "warning",
        # Only ArduCopter logs these records (ArduPlane only sends GCS text). ECode is the MAV_COLLISION_ACTION
        # taken. ECode 0 also starts a failsafe in which no action is taken (the vehicle disarmed on the ground, or
        # the mode change or manoeuvre failed), and it is the only record of a failsafe in modes that take no action
        # (LAND, THROW, FLIP). An ECode 0 that ends no logged avoidance action is therefore reported, not dropped.
        {
            0: _("no avoidance action taken"),
            1: _("collision threat reported"),
            2: _("climbing or descending to avoid a collision"),
            3: _("moving horizontally to avoid a collision"),
            4: _("moving perpendicular to avoid a collision"),
            5: _("returning to launch to avoid a collision"),
            6: _("hovering to avoid a collision"),
        },
        review_params=("AVD_F_ACTION",),
    ),
    21: ErrSubsystem(_("Terrain"), "warning", {2: _("missing terrain data")}, resolved_code=None),
    22: ErrSubsystem(
        _("Navigation"),
        "warning",
        {
            2: _("failed to set destination"),
            3: _("RTL restarted"),
            4: _("failed to initialize circle"),
            5: _("destination outside fence"),
            6: _("RTL missing rangefinder"),
        },
        resolved_code=None,
    ),
    23: ErrSubsystem(_("Terrain failsafe"), "critical", _FAILSAFE_OCCURRED, review_params=("FS_TERRAIN_ENAB",)),
    24: ErrSubsystem(_("EKF primary lane changed"), "informational", resolved_code=None),
    25: ErrSubsystem(_("Thrust loss check"), "critical", {1: _("thrust loss detected")}, resolved_code=None),
    26: ErrSubsystem(_("Sensor failsafe"), "critical", {3: _("bad depth sensor")}),
    27: ErrSubsystem(_("Leak failsafe"), "critical", {1: _("leak detected")}, review_params=("FS_LEAK_ENABLE",)),
    28: ErrSubsystem(
        _("Pilot input failsafe"), "warning", {1: _("no pilot input")}, resolved_code=None, review_params=("FS_PILOT_INPUT",)
    ),
    29: ErrSubsystem(_("Vibration failsafe"), "warning", _FAILSAFE_OCCURRED, review_params=("FS_VIBE_ENABLE",)),
    30: ErrSubsystem(_("Internal error"), "critical", {1: _("internal errors detected")}, resolved_code=None),
    31: ErrSubsystem(
        _("Dead reckoning failsafe"), "warning", _FAILSAFE_OCCURRED, resolved_code=None, review_params=("FS_DR_ENABLE",)
    ),
}

_FENCE_SUBSYSTEM = 9
_FLIGHT_MODE_SUBSYSTEM = 10
_EKF_PRIMARY_SUBSYSTEM = 24

# AC_FENCE_TYPE_* bits from libraries/AC_Fence/AC_Fence.h at the same commit
_FENCE_TYPES = (
    (1, _("maximum altitude")),
    (2, _("circle")),
    (4, _("polygon")),
    (8, _("minimum altitude")),
)

# Flight-mode parameters whose documented values name the vehicle's flight modes
_FLIGHT_MODE_NAME_PARAMS = ("FLTMODE1", "MODE1")


class ErrLogAvailabilityModel(BaseLogAvailabilityModel):
    """
    Checks presence and readability of subsystem error/recovery events.

    An empty ERR message is NOT a data-availability problem, it means no
    errors occurred during the flight, which is the good outcome.

    """

    def check(self) -> LogAvailabilityResult:
        records = self.log_data.get_message_columns("ERR")

        if records is None or len(records) == 0:
            return LogAvailabilityResult(
                available=True,
                state=LogAvailabilityState.INFO,
                reason=_("No errors logged during this flight"),
                issues=[],
                name="ERR",
            )

        issues: list[AvailabilityIssue] = self.check_err_fields()
        return self.build_result(issues, "ERR")

    def check_err_fields(self) -> list[AvailabilityIssue]:
        """Check that Subsys/ECode fields are present and have readable data."""
        issues = self.check_fields_present("ERR", ("Subsys", "ECode"))
        if self.field_available("ERR", "TimeUS") and not self.timestamp_scaling_verified("ERR", "TimeUS"):
            issues.append(AvailabilityIssue(_("Missing FMTU timestamp-scaling metadata for ERR.TimeUS")))
        return issues


@dataclass
class _ErrEvent:
    """One logged error or failsafe and, if logged, the time it was resolved."""

    subsystem: int
    code: int
    time_s: float
    resolved_time_s: float | None = None


class ErrLogAnalysis(BaseLogAnalysisModel):
    """
    Explain the subsystem errors and failsafes logged in ERR messages.

    Each error is reported with its time, the flight mode active at that time and, for subsystems that log a
    resolution, how long it lasted. Unknown subsystems and codes are reported with their raw numbers instead of
    being dropped.
    """

    def analyse(self) -> LogAnalysisResult:
        name = _("Error and Failsafe Analysis")
        records = self.log_data.get_message_columns("ERR")
        if records is None or len(records) == 0:
            return LogAnalysisResult(
                available=True, outcomes=[], name=name, reason=_("No errors or failsafes logged during this flight")
            )

        if not all(self.field_available("ERR", field_name) for field_name in ("TimeUS", "Subsys", "ECode")):
            return LogAnalysisResult(
                available=False, outcomes=[], name=name, reason=_("ERR records lack the TimeUS, Subsys or ECode fields")
            )

        if not self.timestamp_scaling_verified("ERR", "TimeUS"):
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=name,
                reason=_("Missing FMTU timestamp-scaling metadata for ERR.TimeUS"),
            )

        events, skipped = self._events()
        outcomes = [self._outcome(event) for event in events]
        reason = _("{count} error or failsafe event(s) logged during this flight").format(count=len(events))
        if skipped:
            reason = _("{reason}; {skipped} ERR record(s) with non-finite values skipped").format(
                reason=reason, skipped=skipped
            )
        return LogAnalysisResult(available=True, outcomes=outcomes, name=name, reason=reason)

    def _events(self) -> tuple[list[_ErrEvent], int]:
        """
        Pair each logged error with the next resolution logged by the same subsystem.

        Returns the events and the number of records skipped because their time, Subsys or ECode is not finite
        (for example a corrupt FMTU multiplier), as such records can neither be shown nor paired.
        """
        time_s = np.asarray(self.log_data.get_field("ERR", "TimeUS"), dtype=float)
        subsystems = np.asarray(self.log_data.get_field("ERR", "Subsys"), dtype=float)
        codes = np.asarray(self.log_data.get_field("ERR", "ECode"), dtype=float)
        finite = np.isfinite(time_s) & np.isfinite(subsystems) & np.isfinite(codes)
        skipped = int(np.count_nonzero(~finite))
        time_s, subsystems, codes = time_s[finite], subsystems[finite], codes[finite]

        events: list[_ErrEvent] = []
        open_events: dict[int, list[_ErrEvent]] = {}
        for index in np.argsort(time_s, kind="stable"):
            subsystem = int(subsystems[index])
            code = int(codes[index])
            timestamp_s = float(time_s[index])
            definition = ERR_SUBSYSTEMS.get(subsystem)
            if definition is not None and definition.resolved_code == code:
                resolved = open_events.pop(subsystem, [])
                for event in resolved:
                    event.resolved_time_s = timestamp_s
                if resolved or code not in definition.codes:
                    continue
                # A described resolution code that ends no logged error is an event of its own
                events.append(_ErrEvent(subsystem, code, timestamp_s))
                continue
            event = _ErrEvent(subsystem, code, timestamp_s)
            events.append(event)
            if definition is not None and definition.resolved_code is not None:
                open_events.setdefault(subsystem, []).append(event)
        return events, skipped

    def _outcome(self, event: _ErrEvent) -> LogAnalysis:
        definition = ERR_SUBSYSTEMS.get(event.subsystem)
        if definition is None:
            return LogAnalysis(
                message=_("Unknown subsystem {subsystem} logged error code {code}").format(
                    subsystem=event.subsystem, code=event.code
                ),
                timestamp_us=event.time_s * 1e6,
                value=float(event.code),
                severity="warning",
                source="ERR",
                evidence={"Subsys": float(event.subsystem), "ECode": float(event.code)},
            )

        message = _("{subsystem}: {description}").format(
            subsystem=definition.name, description=self._describe_code(event.subsystem, event.code, definition)
        )
        mode = self._flight_mode_at(event.time_s)
        if mode is not None:
            message = _("{event} (in {mode})").format(event=message, mode=mode)
        if event.resolved_time_s is not None:
            message = _("{event}, resolved after {duration:.1f} s").format(
                event=message, duration=event.resolved_time_s - event.time_s
            )
        elif self._recovery_is_logged(event, definition):
            message = _("{event}, no recovery logged before the end of the log").format(event=message)

        param_name = next((param for param in definition.review_params if param in self.parameters), None)
        if param_name is not None:
            message = _("{event}. Review {param} and related settings.").format(event=message, param=param_name)

        return LogAnalysis(
            message=message,
            timestamp_us=event.time_s * 1e6,
            end_timestamp_us=event.resolved_time_s * 1e6 if event.resolved_time_s is not None else None,
            value=float(event.code),
            related_step=(self.step_for_parameter(param_name) or None) if param_name is not None else None,
            param_name=param_name,
            severity=definition.severity,
            source="ERR",
            evidence={"Subsys": float(event.subsystem), "ECode": float(event.code)},
        )

    def _recovery_is_logged(self, event: _ErrEvent, definition: ErrSubsystem) -> bool:
        """Whether the firmware would have logged the end of this event, had it ended during the log."""
        return (
            definition.resolved_code is not None
            and event.code != definition.resolved_code
            and self.log_data.vehicle_type not in definition.unresolved_on
        )

    def _describe_code(self, subsystem: int, code: int, definition: ErrSubsystem) -> str:
        if subsystem == _FLIGHT_MODE_SUBSYSTEM:
            return _("could not enter {mode}").format(mode=self._flight_mode_name(code))
        if subsystem == _EKF_PRIMARY_SUBSYSTEM:
            return _("lane {lane} is now primary").format(lane=code)
        if subsystem == _FENCE_SUBSYSTEM:
            breached = [fence_type for bit, fence_type in _FENCE_TYPES if code & bit]
            if breached:
                return _("{fences} fence breached").format(fences=", ".join(breached))
        description = definition.codes.get(code)
        if description is None:
            return _("error code {code}").format(code=code)
        return description

    def _flight_mode_name(self, mode_number: int) -> str:
        if self.apm_doc:
            for param_name in _FLIGHT_MODE_NAME_PARAMS:
                mode_names = self.apm_doc.get(param_name, {}).get("values", {})
                if isinstance(mode_names, dict) and str(mode_number) in mode_names:
                    return str(mode_names[str(mode_number)])
        return _("mode {number}").format(number=mode_number)

    def _flight_mode_at(self, time_s: float) -> str | None:
        """Return the name of the flight mode active at time_s, or None when it is not known."""
        if (
            not self.field_available("MODE", "TimeUS")
            or not self.field_available("MODE", "ModeNum")
            or not self.timestamp_scaling_verified("MODE", "TimeUS")
        ):
            return None
        mode_time = np.asarray(self.log_data.get_field("MODE", "TimeUS"), dtype=float)
        mode_number = np.asarray(self.log_data.get_field("MODE", "ModeNum"), dtype=float)
        order = np.argsort(mode_time, kind="stable")
        index = int(np.searchsorted(mode_time[order], time_s, side="right")) - 1
        if index < 0 or not np.isfinite(mode_number[order][index]):
            return None
        return self._flight_mode_name(int(mode_number[order][index]))
