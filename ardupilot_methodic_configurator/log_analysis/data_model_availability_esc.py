"""
Data model for ESC availability check.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import ctypes
import math
import statistics

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_par_dict import is_within_tolerance
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    AvailabilityIssue,
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
    LogAvailabilityResult,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityState
from ardupilot_methodic_configurator.log_analysis.data_model_vehicle_overview_param_metadata import enum_value_name
from ardupilot_methodic_configurator.log_analysis.utils import find_matching_param_values

_MOT_SPIN_MIN_REQUIRED_MARGIN = 0.03
_MIN_ZERO_RPM_OBSERVATION_SECONDS = 1.0
_MIN_ZERO_RPM_ARMED_COVERAGE = 0.5
_DSHOT_OUTPUT_RATE_WARN_THRESHOLD = 1000.0  # Amilcar's stated threshold, Hz
_TAILSITTER_FRAME_CLASS = 10


class EscLogAvailabilityModel(BaseLogAvailabilityModel):
    """Checks ESC telemetry and configuration availability."""

    def check(self) -> LogAvailabilityResult:
        protocol_issues = self.check_pwm_type_matches_connection_protocol()
        records = self.log_data.get_message_columns("ESC")
        if records is None or len(records) == 0:
            return self._diagnose_absence(protocol_issues)

        issues: list[AvailabilityIssue] = list(protocol_issues)
        if "TimeUS" in (records.dtype.names or ()) and not self.timestamp_scaling_verified("ESC", "TimeUS"):
            issues.append(AvailabilityIssue(_("Missing FMTU timestamp-scaling metadata for ESC.TimeUS")))
        for check in (self.check_rpm, self.check_current, self.check_error_rate):
            issues += check()

        _step, name = self.resolve_message_step("ESC", "ESC")
        return self.build_result(issues, name)

    def _diagnose_absence(self, protocol_issues: list[AvailabilityIssue]) -> LogAvailabilityResult:
        """Diagnose why ESC data is absent."""
        step, name = self.resolve_message_step("ESC", "ESC")

        issues = list(protocol_issues)

        dshot_values = find_matching_param_values(self.apm_doc, "MOT_PWM_TYPE", "DShot") if self.apm_doc else set()
        pwm_type = self.parameters.get("MOT_PWM_TYPE")
        scr_enabled = self.parameters.get("SCR_ENABLE")

        if pwm_type is not None and str(int(pwm_type)) not in dshot_values:
            reason = _("ESC telemetry not logged")
            issues.append(
                AvailabilityIssue(
                    _("Set MOT_PWM_TYPE to a DShot variant for ESC telemetry support"),
                    self.step_for_parameter("MOT_PWM_TYPE"),
                )
            )
        elif scr_enabled == 0:
            reason = _("ESC telemetry not logged, scripting is disabled")
            issues.append(
                AvailabilityIssue(
                    _("Enable SCR_ENABLE if using scripted ESC telemetry"),
                    self.step_for_parameter("SCR_ENABLE"),
                )
            )
        else:
            reason = _("ESC telemetry not logged, check ESC hardware supports telemetry and is wired correctly")
            issues.append(AvailabilityIssue(_("No ESC messages found"), step))

        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=reason, issues=issues, name=name
        )

    def check_rpm(self) -> list[AvailabilityIssue]:
        """Validate logged ESC RPM values."""
        _rpm, issues = self.field_values_or_issue(
            "ESC",
            "RPM",
            missing_field_message=_("RPM field not present in this firmware's ESC schema"),
            missing_values_message=_("RPM values missing from ESC records"),
        )
        return issues

    def check_current(self) -> list[AvailabilityIssue]:
        """Validate logged ESC current values."""
        _current, issues = self.field_values_or_issue(
            "ESC",
            "Curr",
            missing_field_message=_("Curr field not present in this firmware's ESC schema"),
            missing_values_message=_("Current values missing from ESC records"),
        )
        return issues

    def check_error_rate(self) -> list[AvailabilityIssue]:
        """Validate ESC error rate."""
        err, issues = self.field_values_or_issue(
            "ESC",
            "Err",
            missing_field_message=_("Err field not present in this firmware's ESC schema"),
            missing_values_message=_("ESC error values missing from ESC records"),
        )
        if err is not None and err.max() > 0:
            step, _name = self.resolve_message_step("ESC", "ESC")
            issues.append(AvailabilityIssue(_("ESC error rate detected on at least one ESC instance"), step))
        return issues

    def _pwm_type_parameter_name(self) -> str:
        """Return the PWM parameter used by the current vehicle type."""
        return "Q_M_PWM_TYPE" if self.log_data.vehicle_type == "ArduPlane" else "MOT_PWM_TYPE"

    def _pwm_type_mismatch_issue(self) -> AvailabilityIssue | None:
        """Return an issue if the actual PWM type differs from the declared ESC protocol."""
        esc_component = self.vehicle_components.get("ESC", {})
        connection = esc_component.get("FC->ESC Connection", {})

        connection_type = connection.get("Type")
        declared = connection.get("Protocol")

        if connection_type not in ("Main Out", "AIO"):
            return None

        if not declared or self.apm_doc is None:
            return None

        pwm_param = self._pwm_type_parameter_name()
        actual = self.parameters.get(pwm_param)

        if actual is None:
            return None

        actual_protocol = enum_value_name(self.apm_doc, pwm_param, actual)

        if actual_protocol is None or actual_protocol == declared:
            return None

        return AvailabilityIssue(
            _(
                "{parameter} is configured as {actual}, but the ESC's FC->ESC "
                "Connection protocol is declared as {declared} in your vehicle "
                "component specifications."
            ).format(
                parameter=pwm_param,
                actual=actual_protocol,
                declared=declared,
            ),
            self.step_for_parameter(pwm_param),
            param_name=pwm_param,
        )

    def check_pwm_type_matches_connection_protocol(self) -> list[AvailabilityIssue]:
        """Check that the vehicle's PWM type parameter matches the declared ESC connection protocol."""
        issue = self._pwm_type_mismatch_issue()
        return [issue] if issue is not None else []


class EscLogAnalysis(BaseLogAnalysisModel):
    """Analyze ESC configuration and any available ESC telemetry."""

    supports_analysis_without_telemetry = True

    def analyse(self) -> LogAnalysisResult:
        bdmask_outcomes = self.check_bdmask_matches_motor_outputs()
        records = self.log_data.get_message_columns("ESC")
        if records is None or len(records) == 0:
            return LogAnalysisResult(
                available=bool(bdmask_outcomes),
                outcomes=bdmask_outcomes,
                name=_("ESC Analysis"),
                reason=_("No ESC data available"),
            )

        outcomes: list[LogAnalysis] = []
        outcomes += self.check_motor_spin_spread()
        outcomes += self.check_per_instance_errors()
        outcomes += self.check_rpm_while_armed()
        outcomes += self.check_current_imbalance()
        outcomes += self.check_dshot_output_rate()
        outcomes += bdmask_outcomes
        outcomes += self.check_tkoff_rpm_min()

        step, _name = self.resolve_message_step("ESC", "ESC")
        unverified_messages = [
            msg
            for msg in ("ESC", "ARM")
            if (cols := self.log_data.get_message_columns(msg)) is not None
            and len(cols) > 0
            and "TimeUS" in (cols.dtype.names or ())
            and not self.timestamp_scaling_verified(msg, "TimeUS")
        ]
        if unverified_messages:
            msg_list = ", ".join(f"{msg}.TimeUS" for msg in unverified_messages)
            note = _("Timestamped ESC checks skipped: missing FMTU timestamp-scaling metadata for {fields}").format(
                fields=msg_list
            )
            outcomes.append(LogAnalysis(message=note, timestamp_us=None, value=None, severity="warning", related_step=step))
            return LogAnalysisResult(
                available=True,
                outcomes=outcomes,
                name=_("ESC Analysis"),
                reason=note,
                related_step=step,
            )

        return LogAnalysisResult(
            available=True,
            outcomes=outcomes,
            name=_("ESC Analysis"),
            reason=_("ESC analysis complete"),
            related_step=step,
        )

    def check_rpm_while_armed(self) -> list[LogAnalysis]:  # pylint: disable=too-many-locals
        """Report ESC outputs whose RPM was zero for a sustained period while the vehicle was armed."""
        windows = self._armed_time_windows()
        if not windows:
            return []

        columns = self.log_data.get_message_columns("ESC")
        names = tuple(columns.dtype.names or ()) if columns is not None else ()
        if (
            "Instance" not in names
            or "RPM" not in names
            or "TimeUS" not in names
            or not self.timestamp_scaling_verified("ESC", "TimeUS")
        ):
            return []

        instance_numbers = self.log_data.get_field("ESC", "Instance")
        rpm_values = self.log_data.get_field("ESC", "RPM")
        time_seconds = self.log_data.get_field("ESC", "TimeUS")

        outcomes: list[LogAnalysis] = []
        for instance in sorted(set(instance_numbers.tolist())):
            mask = instance_numbers == instance
            inst_times = time_seconds[mask]
            inst_rpm = rpm_values[mask]

            for arm_time, disarm_time in windows:
                window_mask = (inst_times >= arm_time) & (inst_times <= disarm_time)
                if not window_mask.any():
                    continue
                windowed_rpm = inst_rpm[window_mask]
                windowed_times = inst_times[window_mask]
                observed_duration = float(windowed_times[-1] - windowed_times[0])
                armed_duration = float(disarm_time - arm_time)
                has_meaningful_coverage = (
                    len(windowed_rpm) >= 2
                    and observed_duration >= _MIN_ZERO_RPM_OBSERVATION_SECONDS
                    and armed_duration > 0
                    and observed_duration / armed_duration >= _MIN_ZERO_RPM_ARMED_COVERAGE
                )
                if windowed_rpm.max() == 0 and has_meaningful_coverage:
                    outcomes.append(
                        LogAnalysis(
                            message=_(
                                "ESC output {instance} reported zero RPM throughout an armed period "
                                "({start:.1f}s to {end:.1f}s), the motor may not have responded."
                            ).format(instance=int(instance), start=arm_time, end=disarm_time),
                            timestamp_us=arm_time * 1e6,
                            value=0.0,
                        )
                    )
        return outcomes

    def check_motor_spin_spread(self) -> list[LogAnalysis]:
        """Check MOT_SPIN_MIN >= MOT_SPIN_ARM + 0.03."""
        spin_arm = self.parameters.get("MOT_SPIN_ARM")
        spin_min = self.parameters.get("MOT_SPIN_MIN")
        if spin_arm is None or spin_min is None:
            return []

        required_min = spin_arm + _MOT_SPIN_MIN_REQUIRED_MARGIN
        if spin_min < required_min and not is_within_tolerance(spin_min, required_min):
            return [
                LogAnalysis(
                    message=_(
                        "MOT_SPIN_MIN ({spin_min:.3f}) is below MOT_SPIN_ARM + {required:.2f} ({required_min:.3f}). "
                        "AMC's tuning guide requires MOT_SPIN_MIN to be at least {required:.2f} above MOT_SPIN_ARM "
                        "({spin_arm:.3f}). Motors may not spin reliably once armed."
                    ).format(
                        spin_min=spin_min,
                        required=_MOT_SPIN_MIN_REQUIRED_MARGIN,
                        required_min=required_min,
                        spin_arm=spin_arm,
                    ),
                    timestamp_us=None,
                    value=spin_min - required_min,
                    param_name="MOT_SPIN_MIN",
                    suggested_value=required_min,
                    related_step=self.step_for_parameter("MOT_SPIN_MIN"),
                )
            ]
        return []

    def check_per_instance_errors(self) -> list[LogAnalysis]:
        """Report peak error rate per ESC output, as data - no threshold judgment."""
        columns = self.log_data.get_message_columns("ESC")
        names = tuple(columns.dtype.names or ()) if columns is not None else ()
        if (
            "Instance" not in names
            or "Err" not in names
            or "TimeUS" not in names
            or not self.timestamp_scaling_verified("ESC", "TimeUS")
        ):
            return []

        instance_numbers = self.log_data.get_field("ESC", "Instance")
        err_values = self.log_data.get_field("ESC", "Err")
        time_seconds = self.log_data.get_field("ESC", "TimeUS")

        outcomes: list[LogAnalysis] = []
        for instance in sorted(set(instance_numbers.tolist())):
            mask = instance_numbers == instance
            instance_errs = err_values[mask]
            instance_times = time_seconds[mask]

            peak_err = float(instance_errs.max())
            if peak_err <= 0:
                continue
            peak_idx = instance_errs.argmax()
            outcomes.append(
                LogAnalysis(
                    message=_("ESC output {instance} peak error rate: {err:.1f}%").format(
                        instance=int(instance), err=peak_err
                    ),
                    timestamp_us=float(instance_times[peak_idx] * 1e6),
                    value=peak_err,
                )
            )
        return outcomes

    def check_current_imbalance(self) -> list[LogAnalysis]:  # pylint: disable=too-many-locals
        """
        Report ESC outputs, average current is separated from the rest.

        The largest gap between sorted per-instance current means exceeds the sum
        of all other gaps combined.
        """
        columns = self.log_data.get_message_columns("ESC")
        names = tuple(columns.dtype.names or ()) if columns is not None else ()
        if (
            "Instance" not in names
            or "Curr" not in names
            or "TimeUS" not in names
            or not self.timestamp_scaling_verified("ESC", "TimeUS")
        ):
            return []

        instance_numbers = self.log_data.get_field("ESC", "Instance")
        curr_values = self.log_data.get_field("ESC", "Curr")
        time_seconds = self.log_data.get_field("ESC", "TimeUS")

        instances = sorted(set(instance_numbers.tolist()))
        windows = self._armed_time_windows()
        if len(instances) < 3 or not windows:
            return []

        armed_masks = [(time_seconds >= arm_time) & (time_seconds <= disarm_time) for arm_time, disarm_time in windows]
        armed_mask = armed_masks[0]
        for window_mask in armed_masks[1:]:
            armed_mask |= window_mask

        means: dict[float, float] = {}
        for instance in instances:
            instance_mask = armed_mask & (instance_numbers == instance)
            if not instance_mask.any():
                return []
            means[instance] = float(curr_values[instance_mask].mean())
        sorted_items = sorted(means.items(), key=lambda kv: kv[1])
        values = [v for _, v in sorted_items]

        total_range = values[-1] - values[0]
        gaps = [values[i + 1] - values[i] for i in range(len(values) - 1)]
        max_gap = max(gaps)
        max_gap_idx = gaps.index(max_gap)
        if total_range == 0 or max_gap <= (total_range - max_gap):
            return []

        lower_group = sorted_items[: max_gap_idx + 1]
        upper_group = sorted_items[max_gap_idx + 1 :]
        outlier_group = lower_group if len(lower_group) < len(upper_group) else None
        if outlier_group is None and len(upper_group) < len(lower_group):
            outlier_group = upper_group
        if outlier_group is None:
            return []

        median_curr = statistics.median(values)
        outcomes: list[LogAnalysis] = []
        for inst, inst_mean in outlier_group:
            mask = armed_mask & (instance_numbers == inst)
            inst_curr = curr_values[mask]
            inst_times = time_seconds[mask]
            furthest_idx = abs(inst_curr - median_curr).argmax()

            outcomes.append(
                LogAnalysis(
                    message=_(
                        "ESC output {instance} drew {mean:.2f}A on average, "
                        "current drawn by the other {n} ESC output(s) (median {median:.2f}A). If unexpected "
                        "for this vehicle's configuration, check for a mechanical or wiring issue."
                    ).format(instance=int(inst), mean=inst_mean, n=len(instances) - len(outlier_group), median=median_curr),
                    timestamp_us=float(inst_times[furthest_idx] * 1e6),
                    value=inst_mean,
                )
            )
        return outcomes

    def check_dshot_output_rate(self) -> list[LogAnalysis]:
        """Check SCHED_LOOP_RATE * SERVO_DSHOT_RATE effective output rate against a minimum threshold."""
        loop_rate = self.parameters.get("SCHED_LOOP_RATE")
        dshot_rate_code = self.parameters.get("SERVO_DSHOT_RATE")
        pwm_type = self.parameters.get("MOT_PWM_TYPE")
        if loop_rate is None or dshot_rate_code is None or pwm_type is None or self.apm_doc is None:
            return []

        dshot_values = find_matching_param_values(self.apm_doc, "MOT_PWM_TYPE", "DShot")
        if str(int(pwm_type)) not in dshot_values:
            return []

        label = enum_value_name(self.apm_doc, "SERVO_DSHOT_RATE", dshot_rate_code)
        if label is not None and label.lower() == "1khz":
            effective_rate = _DSHOT_OUTPUT_RATE_WARN_THRESHOLD
        else:
            multiplier = self._dshot_rate_multiplier(dshot_rate_code)
            if multiplier is None:
                return []  # unknown enum value, skip
            effective_rate = loop_rate * multiplier

        if effective_rate <= _DSHOT_OUTPUT_RATE_WARN_THRESHOLD:
            return [
                LogAnalysis(
                    message=_(
                        "Effective DShot output rate is {rate:.0f}Hz (SCHED_LOOP_RATE={loop:.0f}Hz, "
                        "SERVO_DSHOT_RATE={dshot!r}), at or below the {threshold:.0f}Hz level Amilcar flagged as "
                        "problematic. apm.pdef.xml also states SERVO_DSHOT_RATE should never be set below 500Hz."
                    ).format(
                        rate=effective_rate,
                        loop=loop_rate,
                        dshot=label,
                        threshold=_DSHOT_OUTPUT_RATE_WARN_THRESHOLD,
                    ),
                    timestamp_us=None,
                    value=effective_rate,
                    param_name="SERVO_DSHOT_RATE",
                    related_step=self.step_for_parameter("SERVO_DSHOT_RATE"),
                )
            ]
        return []

    def _dshot_rate_multiplier(self, dshot_rate_code: float) -> float | None:  # noqa: PLR0911 # pylint: disable=too-many-return-statements
        """SERVO_DSHOT_RATE's effective multiplier from its apm.pdef.xml enum label."""
        label = enum_value_name(self.apm_doc, "SERVO_DSHOT_RATE", dshot_rate_code)
        if label is None:
            return None
        label = label.lower()
        if label == "1khz":
            return None  # fixed rate, not a multiple of loop rate - handled separately
        if label == "loop-rate":
            return 1.0
        if label == "double loop-rate":
            return 2.0
        if label == "triple loop-rate":
            return 3.0
        if label == "quadruple loop rate":
            return 4.0
        return None

    def check_tkoff_rpm_min(self) -> list[LogAnalysis]:
        """Check that TKOFF_RPM_MIN (or Q_TKOFF_RPM_MIN on QuadPlane) is non-zero with ESC telemetry."""
        if self.log_data.vehicle_type == "ArduPlane":
            q_enable = self.parameters.get("Q_ENABLE")
            if q_enable is not None and (not math.isfinite(q_enable) or q_enable == 0):
                return []
            param_name = "Q_TKOFF_RPM_MIN"
        else:
            param_name = "TKOFF_RPM_MIN"

        tkoff_rpm_min = self.parameters.get(param_name)
        if tkoff_rpm_min is None or not math.isfinite(tkoff_rpm_min) or tkoff_rpm_min != 0:
            return []

        return [
            self.build_parameter_outcome(
                param_name,
                tkoff_rpm_min,
                _(
                    "{param} is 0. Set a minimum takeoff RPM so the vehicle verifies motors are "
                    "spinning via ESC telemetry before lifting off."
                ).format(param=param_name),
            )
        ]

    def _non_dshot_output_bitmask(self, target_mask: int) -> int:
        """Find targeted outputs whose logged configuration rules out DShot."""
        # An auxiliary output may be DShot independently of its servo function.
        blh_mask = self.parameters.get("SERVO_BLH_MASK")
        if blh_mask is None or not math.isfinite(blh_mask):
            return 0

        is_rover = "rover" in (self.log_data.vehicle_type or "").lower()
        frame_class = self.parameters.get("Q_FRAME_CLASS")
        may_be_tailsitter = self.log_data.vehicle_type == "ArduPlane" and (
            frame_class is None or not math.isfinite(frame_class) or frame_class == _TAILSITTER_FRAME_CLASS
        )
        non_dshot_mask = 0
        for index in range(32):
            bit = 1 << index
            if not target_mask & bit:
                continue
            function = self.parameters.get(f"SERVO{index + 1}_FUNCTION")
            if function is None or not math.isfinite(function):
                continue
            name = enum_value_name(self.apm_doc, "SERVO1_FUNCTION", function)
            if name is None:
                continue
            base_name = name.partition("/")[0]  # Plane can label Motor7 as Motor7/TailTiltServo.
            is_throttle_motor = (is_rover and name.startswith("Throttle")) or (
                may_be_tailsitter and name in {"ThrottleLeft", "ThrottleRight"}
            )
            if not (
                is_throttle_motor
                or name == "BoostThrottle"
                or (base_name.startswith("Motor") and base_name.removeprefix("Motor").isdigit())
            ):
                non_dshot_mask |= bit

        if blh_mask == 0:
            return non_dshot_mask
        otype = self.parameters.get("SERVO_BLH_OTYPE")
        otype_name = (
            enum_value_name(self.apm_doc, "SERVO_BLH_OTYPE", otype) if otype is not None and math.isfinite(otype) else None
        )
        if otype_name is None or "DShot" in otype_name:
            non_dshot_mask &= ~ctypes.c_uint32(int(blh_mask)).value
        return non_dshot_mask

    def check_bdmask_matches_motor_outputs(self) -> list[LogAnalysis]:
        """Check that SERVO_BLH_BDMASK only targets configured DShot motor or SERVO_BLH_MASK outputs."""
        bdmask = self.parameters.get("SERVO_BLH_BDMASK")
        pwm_param = "Q_M_PWM_TYPE" if self.log_data.vehicle_type == "ArduPlane" else "MOT_PWM_TYPE"
        pwm_type = self.parameters.get(pwm_param)
        if (
            bdmask is None
            or pwm_type is None
            or not math.isfinite(bdmask)
            or not math.isfinite(pwm_type)
            or self.apm_doc is None
        ):
            return []

        actual_mask = ctypes.c_uint32(int(bdmask)).value
        if actual_mask == 0:
            return []

        dshot_values = find_matching_param_values(self.apm_doc, pwm_param, "DShot")
        if str(int(pwm_type)) not in dshot_values:
            return []

        non_dshot_mask = self._non_dshot_output_bitmask(actual_mask)
        if non_dshot_mask == 0:
            return []

        suggested_mask = ctypes.c_int32(actual_mask & ~non_dshot_mask).value
        return [
            self.build_parameter_outcome(
                "SERVO_BLH_BDMASK",
                bdmask,
                _(
                    "SERVO_BLH_BDMASK is {actual}, which selects outputs that are not configured for DShot "
                    "(non-DShot output mask: {invalid})."
                ).format(actual=int(bdmask), invalid=ctypes.c_int32(non_dshot_mask).value),
                suggested_value=float(suggested_mask),
            )
        ]
