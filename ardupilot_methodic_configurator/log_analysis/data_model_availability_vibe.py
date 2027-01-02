"""
Data model for VIBE availability check.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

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
from ardupilot_methodic_configurator.log_analysis.data_model_log_samples import continuous_slices, sensor_series

_VIBE_ACCEPTABLE_THRESHOLD = 20.0
_VIBE_WARNING_THRESHOLD = 30.0
_VIBE_SEVERE_THRESHOLD = 60.0

_VIBE_AXES = ("VibeX", "VibeY", "VibeZ")


class VibeLogAvailabilityModel(BaseLogAvailabilityModel):
    """
    Checks VIBE data presence and availability for analysis.

    This model only reports whether vibration data exists and is readable.
    Threshold-based judgment (e.g. the ArduPilot wiki's 30/60 m/s/s vibration
    guidance, or clip-count nuance) is deferred to a future analysis layer.
    """

    def check(self) -> LogAvailabilityResult:
        records = self.log_data.get_message_columns("VIBE")
        if records is None or len(records) == 0:
            return self._diagnose_absence()

        issues: list[AvailabilityIssue] = []
        for check in (self.check_vibe_levels, self.check_clipping):
            issues += check()

        step, name = self.resolve_message_step("VIBE", "VIBE")
        return self.build_result(issues, name, related_step=step)

    def _diagnose_absence(self) -> LogAvailabilityResult:
        """
        Diagnose why VIBE data is absent.

        VIBE has no dedicated LOG_BITMASK bit (it rides along with base IMU
        logging), so diagnose_bitmask_absence falls through to its generic
        "not logged" branch here rather than a bitmask-specific one.
        """
        step, name = self.resolve_message_step("VIBE", "VIBE")
        reason, issues, _bitmask_disabled = self.diagnose_bitmask_absence(
            "VIBE",
            "VIBE",
            "VIBE",
            not_logged_hint=_("check that IMU data is being logged, since VIBE is derived from it"),
        )
        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=reason, issues=issues, name=name, related_step=step
        )

    def check_vibe_levels(self) -> list[AvailabilityIssue]:
        """Check that VibeX/Y/Z fields are present and have readable data."""
        return self.check_fields_present("VIBE", ("VibeX", "VibeY", "VibeZ"))

    def check_clipping(self) -> list[AvailabilityIssue]:
        """Check that the Clip field is present and has readable data."""
        _clip, issues = self.field_values_or_issue(
            "VIBE",
            "Clip",
            missing_field_message=_("Clip field not present in this firmware's VIBE schema"),
            missing_values_message=_("Clip values missing from VIBE records"),
        )
        return issues


class VibeLogAnalysis(BaseLogAnalysisModel):
    """
    VIBE analysis on the data from the log.

    Runs after VIBE availability model passes with the required data.
    """

    def analyse(self) -> LogAnalysisResult:
        records = self.log_data.get_message_columns("VIBE")
        if records is None or len(records) == 0:
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=_("Vibration Analysis"),
                reason=_("No VIBE data available for analysis"),
            )

        outcomes = self.summarise_events(self.check_vibration_levels()) + self.check_clipping()

        step, _name = self.resolve_message_step("VIBE", "VIBE")
        return LogAnalysisResult(
            available=True,
            outcomes=outcomes,
            name=_("Vibration Analysis"),
            reason=_("Vibration analysis complete"),
            related_step=step,
        )

    def check_vibration_levels(self) -> list[LogAnalysis]:
        """Find every stretch where an IMU's vibration is above its baseline."""
        events: list[LogAnalysis] = []

        for series in sensor_series(self.log_data, "VIBE", (*_VIBE_AXES, "Clip")):
            times = series.times
            axes = np.stack([series.fields[axis] for axis in _VIBE_AXES])
            valid = np.isfinite(axes).any(axis=0)
            if not valid.any():
                continue
            axes = np.where(np.isfinite(axes), axes, 0.0)
            level = np.max(axes, axis=0)
            average = float(np.mean(level[valid]))

            # A threshold(20 as ceiling) set just from observation, as even if we mean the entire flight, that might vary with
            # different people having diff IMUs, and can be ieither too low or to high.
            detection_threshold = min(average, _VIBE_ACCEPTABLE_THRESHOLD)

            intervals = np.diff(times)
            intervals = intervals[intervals > 0]
            period = float(np.median(intervals)) if intervals.size else 0.0

            clip = series.fields["Clip"]
            new_clips = np.zeros(len(clip))
            new_clips[1:] = np.diff(clip)
            new_clips = np.where(new_clips > 0, new_clips, 0)

            for run in continuous_slices(times, level > detection_threshold, np.inf):
                peak_idx = run.start + int(np.argmax(level[run]))
                peak = float(level[peak_idx])
                start, end = float(times[run.start]), float(times[run.stop - 1])

                events.append(
                    LogAnalysis(
                        message=_("IMU {instance}: {axis} peak {peak:.1f}").format(
                            instance=series.instance,
                            axis=_VIBE_AXES[int(np.argmax(axes[:, peak_idx]))],
                            peak=peak,
                        ),
                        timestamp_us=start * 1e6,
                        end_timestamp_us=end * 1e6,
                        value=peak,
                        instance=series.instance,
                        evidence={
                            "duration_s": end - start + period,
                            "new_clips": float(new_clips[run].sum()),
                            "average_level": average,
                            "sample_period_s": period,
                            "longest_gap_s": float(np.max(np.diff(times[run]), initial=0.0)),
                        },
                    )
                )

        return events

    def summarise_events(self, events: list[LogAnalysis]) -> list[LogAnalysis]:
        """Group events that overlap in time to compare the IMUs."""
        windows: list[list[LogAnalysis]] = []
        window_end = 0.0
        for event in sorted(events, key=lambda item: item.timestamp_us or 0):
            if (event.value or 0) < _VIBE_ACCEPTABLE_THRESHOLD:
                continue
            if not windows or (event.timestamp_us or 0) > window_end:
                windows.append([])
            windows[-1].append(event)
            window_end = max(window_end, event.end_timestamp_us or 0)

        instances = sorted({event.instance for event in events if event.instance is not None})
        summary: list[LogAnalysis] = []
        for window in windows:
            start = min(event.timestamp_us or 0 for event in window)
            end = max(event.end_timestamp_us or 0 for event in window)
            top = max(event.value or 0 for event in window)

            if top >= _VIBE_SEVERE_THRESHOLD:
                status = _("SEVERE")
            elif top >= _VIBE_WARNING_THRESHOLD:
                status = _("HIGH")
            else:
                status = _("raised, within limit")

            parts = []
            for instance in instances:
                own = [event for event in window if event.instance == instance]
                if not own:
                    continue
                peak = max(event.value or 0 for event in own)
                clips = sum((event.evidence or {}).get("new_clips", 0) for event in own)
                parts.append(
                    _("IMU {instance} peak {peak:.1f} with {clips:.0f} clips").format(
                        instance=instance, peak=peak, clips=clips
                    )
                )

            summary.append(
                LogAnalysis(
                    message=_("From {start:.1f} to {end:.1f} seconds, {status}. {imus}.").format(
                        start=start / 1e6,
                        end=end / 1e6,
                        status=status,
                        imus=", ".join(parts),
                    ),
                    timestamp_us=start,
                    end_timestamp_us=end,
                    value=top,
                )
            )
        return summary

    def check_clipping(self) -> list[LogAnalysis]:
        """Report total accelerometer clipping events for each IMU."""
        outcomes: list[LogAnalysis] = []

        for series in sensor_series(self.log_data, "VIBE", ("Clip",)):
            new_clips = np.diff(series.fields["Clip"])
            new_clips = np.where(new_clips > 0, new_clips, 0)
            total_clips = float(new_clips.sum())
            if total_clips == 0:
                continue

            worst_idx = int(np.argmax(new_clips))

            outcomes.append(
                LogAnalysis(
                    message=_("IMU {instance}: accelerometer reported {count:.0f} clipping event(s) during the log.").format(
                        instance=series.instance, count=total_clips
                    ),
                    timestamp_us=float(series.times[worst_idx] * 1e6),
                    value=total_clips,
                    instance=series.instance,
                )
            )

        return outcomes
