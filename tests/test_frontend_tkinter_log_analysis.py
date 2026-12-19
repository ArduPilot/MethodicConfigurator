#!/usr/bin/env python3

"""
Tests for frontend_tkinter_log_analysis.py.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

import sys
from argparse import Namespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, call, patch

import pytest

from ardupilot_methodic_configurator.frontend_tkinter_log_analysis import (
    LogAnalysisReportWindow,
    _collect_links,
    _format_component,
    argument_parser,
    main,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_mock import MockerFixture

    from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysisResult
    from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityResult

MODULE = "ardupilot_methodic_configurator.frontend_tkinter_log_analysis"

# pylint: disable=too-many-lines, protected-access, redefined-outer-name, use-implicit-booleaness-not-comparison


def _make_availability_issue(message: str = "issue", config_step: str | None = None) -> MagicMock:
    issue = MagicMock()
    issue.message = message
    issue.config_step = config_step
    return issue


def _make_availability_result(  # pylint: disable=too-many-arguments
    *,
    name: str = "Battery",
    available: bool = True,
    reason: str = "Battery data present and good for analysis",
    issues: list[MagicMock] | None = None,
    related_step: str = "",
    subsystem_key: str | None = "battery",
) -> MagicMock:
    result = MagicMock()
    result.name = name
    result.available = available
    result.reason = reason
    result.issues = issues or []
    result.related_step = related_step
    result.subsystem_key = subsystem_key
    return result


def _make_outcome(
    *,
    message: str = "finding",
    timestamp_us: float | None = None,
    param_name: str | None = None,
    suggested_value: float | None = None,
    group: str | None = None,
) -> MagicMock:
    outcome = MagicMock()
    outcome.message = message
    outcome.timestamp_us = timestamp_us
    outcome.param_name = param_name
    outcome.suggested_value = suggested_value
    outcome.group = group
    return outcome


def _make_analysis_result(
    *,
    name: str = "Battery Analysis",
    available: bool = True,
    outcomes: list[MagicMock] | None = None,
    reason: str = "Battery analysis complete",
    subsystem_key: str | None = "battery",
) -> MagicMock:
    result = MagicMock()
    result.name = name
    result.available = available
    result.outcomes = outcomes if outcomes is not None else []
    result.reason = reason
    result.subsystem_key = subsystem_key
    result.apply_together = False
    return result


def _make_summary(availability_results: list[MagicMock], analysis_results: list[MagicMock]) -> LogSummary:
    return LogSummary(
        flight_duration_sec=None,
        file_size_bytes=0,
        total_messages=0,
        message_types=0,
        parameter_count=0,
        pm_status=None,
        pm_validation=None,
        availability_results=cast("list[LogAvailabilityResult]", availability_results),
        analysis_results=cast("list[LogAnalysisResult]", analysis_results),
        step_results=[],
        hardware_report=MagicMock(),
        analysis_subsystem_keys=tuple(result.subsystem_key for result in analysis_results if result.subsystem_key is not None)
        or ("battery",),
    )


class TestPairedAvailabilityAndAnalysisResults:
    """Cover stable-key pairing between availability and analysis results."""

    def test_pairs_available_availability_with_its_analysis_result(self) -> None:
        """
        Availability models with an analysis counterpart are paired when data is available.

        GIVEN: Battery has an analysis class and its availability check was available
        WHEN: Results are paired
        THEN: The availability result is paired with the corresponding analysis result
        """
        availability = _make_availability_result(name="Battery", available=True)
        analysis = _make_analysis_result(name="Battery Analysis")
        summary = _make_summary([availability], [analysis])

        pairs = summary.paired_availability_and_analysis_results()

        assert pairs == [(availability, analysis)]

    def test_pairs_unavailable_availability_with_none(self) -> None:
        """
        Availability models whose data was unavailable pair with None instead of an analysis result.

        GIVEN: Battery has an analysis class but the availability check reported unavailable
        WHEN: Results are paired
        THEN: The analysis side of the pair is None
        AND: No analysis result is consumed from the iterator
        """
        availability = _make_availability_result(name="ESC telemetry", available=False)
        summary = _make_summary([availability], [])

        pairs = summary.paired_availability_and_analysis_results()

        assert pairs == [(availability, None)]

    def test_skips_availability_models_with_no_analysis_class(self) -> None:
        """
        Subsystems with no analysis model (analysis_cls is None) are excluded entirely.

        GIVEN: GPS has no analysis class registered
        WHEN: Results are paired
        THEN: GPS does not appear in the paired output at all
        """
        availability = _make_availability_result(name="GPS", available=True, subsystem_key="gps")
        summary = _make_summary([availability], [])

        pairs = summary.paired_availability_and_analysis_results()

        assert not pairs

    def test_ignores_unregistered_prepended_availability_result(self) -> None:
        """
        A single extra availability result (e.g. System Performance) prepended by analyze_log().

        GIVEN: the extra result has no subsystem key
        WHEN: Results are paired
        THEN: the keyed Battery entry is paired, independently of list position
        """
        prepended = _make_availability_result(name="System Performance", available=True, subsystem_key=None)
        battery_availability = _make_availability_result(name="Battery", available=True)
        analysis = _make_analysis_result(name="Battery Analysis")
        summary = _make_summary([prepended, battery_availability], [analysis])

        pairs = summary.paired_availability_and_analysis_results()

        assert pairs == [(battery_availability, analysis)]

    def test_ignores_results_without_a_registered_subsystem_key(self) -> None:
        """
        Unknown or legacy result entries do not affect keyed pairing.

        GIVEN: availability results have no registered subsystem keys
        WHEN: Results are paired
        THEN: no positional pairing is attempted
        """
        summary = _make_summary(
            [
                _make_availability_result(subsystem_key=None),
                _make_availability_result(subsystem_key=None),
                _make_availability_result(subsystem_key=None),
            ],
            [],
        )

        assert summary.paired_availability_and_analysis_results() == []


class TestCollectLinks:
    """Cover step_info link de-duplication across availability issues and analysis outcomes."""

    def test_collects_link_from_availability_issue_step_info(self) -> None:
        """
        A availability issue's step_info with a wiki_url is included in the collected links.

        GIVEN: One availability issue carries step_info with a wiki_url
        WHEN: Links are collected
        THEN: That step_info dict is present in the returned list
        """
        step_info = {"wiki_url": "https://ardupilot.org/wiki", "wiki_text": "Wiki"}
        availability_dict = {"issues": [{"step_info": step_info}]}

        links = _collect_links(availability_dict, None)

        assert links == [step_info]

    def test_collects_link_from_analysis_outcome_step_info(self) -> None:
        """
        An analysis outcome's step_info with a blog_url is included in the collected links.

        GIVEN: One analysis outcome carries step_info with a blog_url
        WHEN: Links are collected
        THEN: That step_info dict is present in the returned list
        """
        step_info = {"blog_url": "https://example.com/guide", "blog_text": "Guide"}
        analysis_dict = {"outcomes": [{"step_info": step_info}]}

        links = _collect_links(None, analysis_dict)

        assert links == [step_info]

    def test_deduplicates_identical_links_across_multiple_findings(self) -> None:
        """
        The same (wiki_url, blog_url) pair appearing on multiple findings is only listed once.

        GIVEN: Two availability issues reference the same step_info wiki_url and blog_url
        WHEN: Links are collected
        THEN: Only one entry appears in the result
        """
        step_info = {"wiki_url": "https://ardupilot.org/wiki", "blog_url": None}
        availability_dict = {"issues": [{"step_info": step_info}, {"step_info": dict(step_info)}]}

        links = _collect_links(availability_dict, None)

        assert len(links) == 1

    def test_ignores_step_info_with_no_urls_at_all(self) -> None:
        """
        A step_info dict with neither wiki_url nor blog_url set is not treated as a real link.

        GIVEN: step_info exists but both wiki_url and blog_url are None
        WHEN: Links are collected
        THEN: No links are returned
        """
        availability_dict = {"issues": [{"step_info": {"wiki_url": None, "blog_url": None}}]}

        links = _collect_links(availability_dict, None)

        assert links == []

    def test_returns_empty_list_when_no_availability_or_analysis_dicts_given(self) -> None:
        """
        Missing availability/analysis dicts (e.g. pending subsystem) produce no links, not an error.

        GIVEN: Both availability_dict and analysis_dict are None
        WHEN: Links are collected
        THEN: An empty list is returned
        """
        links = _collect_links(None, None)

        assert links == []

    def test_ignores_issues_or_outcomes_missing_step_info_key(self) -> None:
        """
        Findings that never had step_info attached (e.g. no related_step) are skipped safely.

        GIVEN: An issue dict with no "step_info" key at all
        WHEN: Links are collected
        THEN: No exception is raised and no link is added
        """
        availability_dict = {"issues": [{"message": "no step info here"}]}

        links = _collect_links(availability_dict, None)

        assert links == []


class TestFormatComponent:
    """Cover the vehicle_components -> readable-lines formatter."""

    def test_formats_manufacturer_and_model_as_one_line(self) -> None:
        """
        Product manufacturer and model are joined into a single readable line.

        GIVEN: A component with Product.Manufacturer and Product.Model set
        WHEN: The component is formatted
        THEN: One line combines both, space-separated
        """
        component = {"Product": {"Manufacturer": "GEN X POWER", "Model": "6S"}}

        lines = _format_component(component)

        assert "GEN X POWER 6S" in lines

    def test_skips_empty_manufacturer_and_model(self) -> None:
        """
        An empty Product block produces no name line.

        GIVEN: Product.Manufacturer and Product.Model are both empty strings
        WHEN: The component is formatted
        THEN: No blank or whitespace-only line is added
        """
        component = {"Product": {"Manufacturer": "", "Model": ""}}

        lines = _format_component(component)

        assert lines == []

    def test_formats_firmware_type_and_version(self) -> None:
        """
        Firmware type and version are combined into a single "Firmware: ..." line.

        GIVEN: A component with Firmware.Type and Firmware.Version set
        WHEN: The component is formatted
        THEN: A line starting with "Firmware:" contains both values
        """
        component = {"Firmware": {"Type": "AM32", "Version": "F421"}}

        lines = _format_component(component)

        assert any(line.startswith("Firmware:") and "AM32" in line and "F421" in line for line in lines)

    def test_formats_connection_fields_by_key_name(self) -> None:
        """
        Any dict key containing "Connection" is formatted as "<key>: <Type> / <Protocol>".

        GIVEN: A component with an "FC->ESC Connection" dict containing Type and Protocol
        WHEN: The component is formatted
        THEN: A line named after that exact key includes both values
        """
        component = {"FC->ESC Connection": {"Type": "Analog", "Protocol": "Analog Voltage and Current"}}

        lines = _format_component(component)

        assert any(line.startswith("FC->ESC Connection:") for line in lines)
        assert any("Analog" in line for line in lines)

    def test_formats_notes_when_present(self) -> None:
        """
        A non-empty Notes field produces a "Notes: ..." line.

        GIVEN: A component with Notes set to a non-empty string
        WHEN: The component is formatted
        THEN: A line starting with "Notes:" contains that text
        """
        component = {"Notes": "Built into ESC"}

        lines = _format_component(component)

        assert any(line.startswith("Notes:") and "Built into ESC" in line for line in lines)

    def test_returns_empty_list_for_completely_empty_component(self) -> None:
        """
        A component dict with no recognizable fields produces no lines at all.

        GIVEN: An empty component dict
        WHEN: The component is formatted
        THEN: The result is an empty list
        """
        assert _format_component({}) == []

    def test_ignores_non_dict_connection_like_values(self) -> None:
        """
        A key containing "Connection" whose value is not a dict is skipped safely.

        GIVEN: A component where "FC Connection" maps to a plain string, not a dict
        WHEN: The component is formatted
        THEN: No exception is raised and no line is produced for that key
        """
        component = {"FC Connection": "not-a-dict"}

        lines = _format_component(component)

        assert lines == []


@pytest.fixture
def patched_widgets(mocker: MockerFixture) -> dict[str, MagicMock]:
    """Patch every Tkinter widget class LogAnalysisReportWindow touches during construction."""
    patches = {
        "frame": mocker.patch(f"{MODULE}.ttk.Frame", return_value=MagicMock()),
        "label": mocker.patch(f"{MODULE}.ttk.Label", return_value=MagicMock(pack=MagicMock())),
        "label_frame": mocker.patch(f"{MODULE}.ttk.LabelFrame", return_value=MagicMock(pack=MagicMock())),
        "button": mocker.patch(f"{MODULE}.ttk.Button", return_value=MagicMock(pack=MagicMock(), configure=MagicMock())),
        "combobox": mocker.patch(f"{MODULE}.AutoResizeCombobox", return_value=MagicMock()),
        "scroll_frame": mocker.patch(
            f"{MODULE}.ScrollFrame", return_value=MagicMock(view_port=MagicMock(winfo_children=MagicMock(return_value=[])))
        ),
        "show_tooltip": mocker.patch(f"{MODULE}.show_tooltip"),
    }
    return patches  # noqa: RET504


@pytest.fixture
def bare_window() -> LogAnalysisReportWindow:
    """Build an uninitialized window instance, bypassing the real BaseWindow.__init__."""
    window = LogAnalysisReportWindow.__new__(LogAnalysisReportWindow)
    window.root = MagicMock()
    window.main_frame = MagicMock()
    window.summary = MagicMock(related_parameter_values={})
    window.logged_parameter_values = {}
    window.current_parameter_values = None
    return window


class TestWindowConstruction:
    """Cover LogAnalysisReportWindow's full __init__ flow with widgets mocked."""

    def _build_window(
        self,
        mocker: MockerFixture,
        patched_widgets: dict[str, MagicMock],
        availability_results: list[MagicMock],
        analysis_results: list[MagicMock],
        **window_kwargs: object,
    ) -> LogAnalysisReportWindow:
        _ = patched_widgets  # Keep the widget patches active while constructing the window.
        mocker.patch.object(LogAnalysisReportWindow, "calculate_scaled_geometry", return_value="1050x800")
        mocker.patch.object(LogAnalysisReportWindow, "center_window")
        summary = _make_summary(availability_results, analysis_results)

        root = MagicMock()

        def _fake_base_init(self: LogAnalysisReportWindow, root_tk: object) -> None:
            self.root = root_tk
            self.main_frame = MagicMock()

        mocker.patch(f"{MODULE}.BaseWindow.__init__", _fake_base_init)
        return LogAnalysisReportWindow(root, summary, **window_kwargs)

    def test_window_keeps_the_controller_value_source(
        self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """The window keeps its caller's source of current controller values for reviewing fixes."""
        current_parameter_values = MagicMock(return_value={})

        window = self._build_window(mocker, patched_widgets, [], [], current_parameter_values=current_parameter_values)

        assert window.current_parameter_values is current_parameter_values

    def test_close_waits_for_report_reservation_even_on_failure(
        self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]
    ) -> None:
        window = self._build_window(mocker, patched_widgets, [], [])
        destroy = mocker.patch.object(window.root, "destroy")
        after_idle = mocker.patch.object(window.root, "after_idle")

        def fail_during_analysis() -> None:
            with window.reserve_operation() as available:
                assert available
                with window.reserve_operation() as nested:
                    assert not nested
                window.close()
                window.close()
                destroy.assert_not_called()
                after_idle.assert_not_called()
                message = "analysis failed"
                raise RuntimeError(message)

        with pytest.raises(RuntimeError, match="analysis failed"):
            fail_during_analysis()
        after_idle.assert_called_once_with(destroy)

    def test_window_keeps_the_logged_values_apart_from_later_uploads(
        self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        Keep the values the log recorded when an upload from the report updates the summary.

        GIVEN: an analysis window opened on a summary
        WHEN: an applied fix later updates the summary's parameter values
        THEN: the window's logged values are unchanged
        """
        window = self._build_window(mocker, patched_widgets, [], [])

        window.summary.related_parameter_values["MOT_SPIN_MIN"] = 0.15

        assert window.logged_parameter_values == {}

    def test_window_keeps_the_logged_values_it_is_given(
        self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        Start from the availability report's logged values, which fixes applied there have not changed.

        GIVEN: logged values passed in by the availability report, which differ from the summary's current ones
        WHEN: the analysis window opens
        THEN: it keeps its own copy of the values it was given
        """
        logged_parameter_values = {"MOT_SPIN_MIN": 0.1}

        window = self._build_window(mocker, patched_widgets, [], [], logged_parameter_values=logged_parameter_values)

        assert window.logged_parameter_values == {"MOT_SPIN_MIN": 0.1}
        assert window.logged_parameter_values is not logged_parameter_values

    def test_selector_defaults_to_first_subsystem(self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]) -> None:
        """
        The subsystem selector is preset to the first available subsystem on open.

        GIVEN: Two availability/analysis pairs are present, Battery first
        WHEN: The window is constructed
        THEN: The selector's set() is called with the first subsystem's name
        """
        availability_battery = _make_availability_result(name="Battery", subsystem_key="battery")
        availability_imu = _make_availability_result(name="IMU", subsystem_key="imu")
        analysis_battery = _make_analysis_result(name="Battery Analysis", subsystem_key="battery")
        analysis_imu = _make_analysis_result(name="IMU Analysis", subsystem_key="imu")

        self._build_window(mocker, patched_widgets, [availability_battery, availability_imu], [analysis_battery, analysis_imu])

        patched_widgets["combobox"].return_value.set.assert_called_once_with("Battery")

    def test_no_selector_default_when_no_subsystems_present(
        self, mocker: MockerFixture, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        An empty pairing list does not attempt to set a selector value.

        GIVEN: No availability/analysis pairs exist (empty registry)
        WHEN: The window is constructed
        THEN: The selector's set() is never called
        """
        self._build_window(mocker, patched_widgets, [], [])

        patched_widgets["combobox"].return_value.set.assert_not_called()


class TestResponsiveWrapping:
    """Cover width-responsive wrapping used by report text labels."""

    def test_wraplength_tracks_allocated_label_width(self) -> None:
        """Keep a small edge inset while using the label's available width."""
        label = MagicMock()

        LogAnalysisReportWindow._set_wraplength(label, MagicMock(width=600))

        label.configure.assert_called_once_with(wraplength=585)

    def test_wraplength_has_a_safe_minimum(self) -> None:
        """Avoid invalid wrapping when a label receives an initial tiny width."""
        label = MagicMock()

        LogAnalysisReportWindow._set_wraplength(label, MagicMock(width=1))

        label.configure.assert_called_once_with(wraplength=10)

    @pytest.mark.parametrize(
        ("timestamp_us", "expected_text"),
        [
            (65_400_000, "1:05.4  Finding"),
            (3_600_000_000, "1:00:00.0  Finding"),
            (8_263_200_000, "2:17:43.2  Finding"),
        ],
    )
    def test_outcome_timestamp_precedes_message_without_mutating_evidence(
        self,
        bare_window: LogAnalysisReportWindow,
        patched_widgets: dict[str, MagicMock],
        timestamp_us: int,
        expected_text: str,
    ) -> None:
        """Format the timestamp first while retaining the original microseconds."""
        outcome = _make_outcome(message="Finding", timestamp_us=timestamp_us)
        bare_window.body_frame = MagicMock()

        bare_window._outcome_line(outcome)

        assert patched_widgets["label"].call_args.kwargs["text"] == expected_text
        assert outcome.timestamp_us == timestamp_us

    def test_untimestamped_outcome_renders_message_without_placeholder(
        self,
        bare_window: LogAnalysisReportWindow,
        patched_widgets: dict[str, MagicMock],
    ) -> None:
        """Leave untimestamped outcome text clean and unchanged."""
        outcome = _make_outcome(message="Static finding")
        bare_window.body_frame = MagicMock()

        bare_window._outcome_line(outcome)

        assert patched_widgets["label"].call_args.kwargs["text"] == "Static finding"
        assert outcome.timestamp_us is None


class TestOutcomeGrouping:
    """Cover optional consecutive grouping in the shared outcome renderer."""

    def test_event_interval_severity_and_measurements_are_visible(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """GIVEN a GNSS event WHEN rendered THEN its interval, severity and measurements remain reviewable."""
        bare_window.body_frame = MagicMock()
        event = LogAnalysis(
            "Receiver warning", timestamp_us=1e6, end_timestamp_us=3e6, severity="critical", evidence={"status": 3.0}
        )
        bare_window._outcome_line(event)
        labels = [item.kwargs for item in patched_widgets["label"].call_args_list]
        assert any(item.get("text") == "0:01.0 - 0:03.0  Receiver warning" for item in labels)
        assert any(item.get("foreground") == "red3" for item in labels)
        assert any(item.args[1] == "status: 3" for item in patched_widgets["show_tooltip"].call_args_list)

    def test_evidence_tooltip_preserves_integer_masks(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """Display integer masks exactly while keeping fractional measurements concise."""
        bare_window.body_frame = MagicMock()
        event = LogAnalysis("Receiver warning", evidence={"first": 1024.0, "second": 1025.0, "ratio": 1.23456})

        bare_window._outcome_line(event)

        assert any(
            item.args[1] == "first: 1024\nsecond: 1025\nratio: 1.23" for item in patched_widgets["show_tooltip"].call_args_list
        )

    def test_ungrouped_outcomes_render_without_headings(self, bare_window: LogAnalysisReportWindow) -> None:
        """Preserve the rendering behavior of analyses that do not provide groups."""
        outcomes = [_make_outcome(message="first"), _make_outcome(message="second")]

        with (
            patch.object(bare_window, "_group_heading") as group_heading,
            patch.object(bare_window, "_outcome_line") as outcome_line,
        ):
            bare_window._render_outcomes(outcomes)

        group_heading.assert_not_called()
        assert outcome_line.call_args_list == [call(outcomes[0]), call(outcomes[1])]

    def test_consecutive_same_group_renders_one_heading(self, bare_window: LogAnalysisReportWindow) -> None:
        """Share one heading between consecutive outcomes with the same group."""
        outcomes = [_make_outcome(group="Summary"), _make_outcome(group="Summary")]

        with (
            patch.object(bare_window, "_group_heading") as group_heading,
            patch.object(bare_window, "_outcome_line"),
        ):
            bare_window._render_outcomes(outcomes)

        group_heading.assert_called_once_with("Summary")

    def test_group_change_renders_new_heading(self, bare_window: LogAnalysisReportWindow) -> None:
        """Render a heading whenever the current outcome's group changes."""
        outcomes = [_make_outcome(group="Summary"), _make_outcome(group="Flare")]

        with (
            patch.object(bare_window, "_group_heading") as group_heading,
            patch.object(bare_window, "_outcome_line"),
        ):
            bare_window._render_outcomes(outcomes)

        assert group_heading.call_args_list == [call("Summary"), call("Flare")]

    def test_returning_to_previous_group_renders_heading_again(self, bare_window: LogAnalysisReportWindow) -> None:
        """Follow list order instead of globally collecting outcomes by group."""
        outcomes = [
            _make_outcome(group="Summary"),
            _make_outcome(group="Flare"),
            _make_outcome(group="Summary"),
        ]

        with (
            patch.object(bare_window, "_group_heading") as group_heading,
            patch.object(bare_window, "_outcome_line"),
        ):
            bare_window._render_outcomes(outcomes)

        assert group_heading.call_args_list == [call("Summary"), call("Flare"), call("Summary")]

    def test_user_reviews_and_uploads_the_complete_notch_proposal(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock], mocker: MockerFixture
    ) -> None:
        """
        Keep an enabled notch's fitted parameters together.

        GIVEN an enabled notch with a different mode, frequency and reference and a filter-budget warning,
        WHEN the user reviews the proposal and retries a failed upload,
        THEN one action presents every fitted value and each attempt sends the complete proposal.
        """
        window = bare_window
        window.body_frame = MagicMock()
        window.is_fc_connected = True
        upload = MagicMock(side_effect=[False, True])
        window.upload_callback = upload
        current = {"INS_HNTCH_ENABLE": 1.0, "INS_HNTCH_MODE": 1.0, "INS_HNTCH_FREQ": 100.0, "INS_HNTCH_REF": 0.2}
        window.summary.related_parameter_values = current.copy()
        proposed = {
            "INS_HNTCH_ENABLE": 1.0,
            "INS_HNTCH_MODE": 3.0,
            "INS_HNTCH_FREQ": 80.0,
            "INS_HNTCH_BW": 40.0,
            "INS_HNTCH_ATT": 40.0,
            "INS_HNTCH_REF": 1.0,
            "INS_HNTCH_FM_RAT": 1.0,
            "INS_HNTCH_HMNCS": 255.0,
            "INS_HNTCH_OPTS": 2.0,
        }
        outcomes = [LogAnalysis(name, param_name=name, suggested_value=value) for name, value in proposed.items()]
        warning = "The proposed configuration is estimated to allocate 32 notch filters."
        outcomes.append(LogAnalysis(warning, severity="warning"))
        dialog = mocker.patch(f"{MODULE}.tk.Toplevel").return_value
        mocker.patch.object(window, "calculate_scaled_geometry", return_value="520x504")
        mocker.patch.object(window, "center_window")

        window._render_outcomes(outcomes, apply_together=True)

        assert [item.kwargs["text"] for item in patched_widgets["button"].call_args_list] == ["Review Proposal"]
        patched_widgets["button"].call_args.kwargs["command"]()
        labels = {item.kwargs["text"] for item in patched_widgets["label"].call_args_list}
        assert {*proposed, warning, "Unknown", "Current value → Fitted value"} <= labels
        upload_proposal = patched_widgets["button"].call_args.kwargs["command"]
        upload_proposal()
        assert window.summary.related_parameter_values == current
        dialog.destroy.assert_not_called()
        upload_proposal()

        assert [{name: par.value for name, par in item.args[0].items()} for item in upload.call_args_list] == [
            proposed,
            proposed,
        ]
        assert window.summary.related_parameter_values == proposed
        dialog.destroy.assert_called_once()


class TestRenderSubsystem:
    """Cover _render_subsystem's section building for a selected subsystem."""

    def _window_for_render(self, bare_window: LogAnalysisReportWindow) -> LogAnalysisReportWindow:
        bare_window.body_frame = MagicMock(winfo_children=MagicMock(return_value=[]))
        return bare_window

    def test_shows_pending_message_for_unpaired_analysis(self, bare_window: LogAnalysisReportWindow) -> None:
        """
        A subsystem with no analysis result (pending) shows its availability reason as the analysis text.

        GIVEN: A subsystem paired with None (availability gate not yet passed)
        WHEN: That subsystem is rendered
        THEN: The Analysis section body includes the availability result's reason
        """
        window = self._window_for_render(bare_window)
        availability = _make_availability_result(name="ESC telemetry", reason="ESC telemetry not logged")
        window.pairs = [(availability, None)]
        window.report = None
        window._report_availability_by_name = {}
        window._report_analysis_by_name = {}

        with (
            patch.object(window, "_section_heading") as mock_heading,
            patch.object(window, "_section_body") as mock_body,
        ):
            window._render_subsystem("ESC telemetry")

        mock_heading.assert_any_call("Analysis")
        assert any("ESC telemetry not logged" in call.args[0] for call in mock_body.call_args_list)

    def test_shows_no_findings_message_for_clean_subsystem(self, bare_window: LogAnalysisReportWindow) -> None:
        """
        A completed analysis with zero outcomes shows a "No findings." message.

        GIVEN: An analysis result with an empty outcomes list
        WHEN: That subsystem is rendered
        THEN: The Analysis section body includes "No findings."
        """
        window = self._window_for_render(bare_window)
        availability = _make_availability_result(name="VIBE", reason="VIBE data present and good for analysis")
        analysis = _make_analysis_result(name="Vibration Analysis", outcomes=[])
        window.pairs = [(availability, analysis)]
        window.report = None
        window._report_availability_by_name = {}
        window._report_analysis_by_name = {}

        with (
            patch.object(window, "_section_heading"),
            patch.object(window, "_section_body") as mock_body,
        ):
            window._render_subsystem("VIBE")

        assert any("No findings." in call.args[0] for call in mock_body.call_args_list)

    def test_renders_each_outcome_as_an_outcome_line(self, bare_window: LogAnalysisReportWindow) -> None:
        """
        Every outcome in a completed analysis is rendered via _outcome_line.

        GIVEN: An analysis result with two outcomes
        WHEN: That subsystem is rendered
        THEN: _outcome_line is called once per outcome
        """
        window = self._window_for_render(bare_window)
        outcomes = [_make_outcome(message="first"), _make_outcome(message="second")]
        availability = _make_availability_result(name="Battery")
        analysis = _make_analysis_result(name="Battery Analysis", outcomes=outcomes)
        window.pairs = [(availability, analysis)]
        window.report = None
        window._report_availability_by_name = {}
        window._report_analysis_by_name = {}

        with (
            patch.object(window, "_section_heading"),
            patch.object(window, "_section_body"),
            patch.object(window, "_outcome_line") as mock_outcome_line,
        ):
            window._render_subsystem("Battery")

        assert mock_outcome_line.call_count == 2
        mock_outcome_line.assert_any_call(outcomes[0])
        mock_outcome_line.assert_any_call(outcomes[1])

    def test_gps_analysis_shows_its_reason_and_all_findings(self, bare_window: LogAnalysisReportWindow) -> None:
        """GPS assessment limitations and findings remain visible together."""
        window = self._window_for_render(bare_window)
        outcomes = [_make_outcome(group="GNSS consistency"), _make_outcome(group="Coverage")]
        reason = "GNSS assessment complete; undetected spoofing remains possible."
        window.pairs = [
            (
                _make_availability_result(name="GPS", subsystem_key="gps"),
                _make_analysis_result(reason=reason, outcomes=outcomes),
            )
        ]
        window.report = None
        window._report_availability_by_name = {}
        window._report_analysis_by_name = {}
        with (
            patch.object(window, "_section_heading"),
            patch.object(window, "_section_body") as body,
            patch.object(window, "_group_heading"),
            patch.object(window, "_outcome_line") as outcome_line,
        ):
            window._render_subsystem("GPS")
        body.assert_any_call(reason)
        assert outcome_line.call_args_list == [call(item) for item in outcomes]

    def test_actionable_outcome_exposes_a_parameter_fix(self, bare_window: LogAnalysisReportWindow) -> None:
        """Analysis recommendations should use the same parameter-fix workflow as availability issues."""
        outcome = _make_outcome(param_name="MOT_SPIN_MIN", suggested_value=0.15)
        bare_window.summary.related_parameter_values = {"MOT_SPIN_MIN": 0.1}

        fixes = bare_window._fix_for_outcome(outcome)

        assert fixes == [("MOT_SPIN_MIN", 0.1, 0.15, ["finding"])]

    @pytest.mark.parametrize(
        ("controller_value", "expected_fixes"),
        [
            pytest.param(0.12, [("MOT_SPIN_MIN", 0.12, 0.15, ["finding"])], id="controller-changed-since-flight"),
            pytest.param(0.15, [], id="controller-already-fixed"),
            pytest.param(0.0, [("MOT_SPIN_MIN", 0.0, 0.15, ["finding"])], id="controller-value-zero"),
        ],
    )
    def test_outcome_fix_starts_from_the_controller_value(
        self,
        bare_window: LogAnalysisReportWindow,
        controller_value: float,
        expected_fixes: list[tuple[str, float, float, list[str]]],
    ) -> None:
        """
        Propose an analysis fix from the controller's current value rather than the logged one.

        GIVEN: a parameter logged as 0.1 that has been changed on the controller since the flight
        WHEN: the fix for an outcome suggesting 0.15 is calculated
        THEN: the proposal starts from the controller value, even zero, and none is offered if it already matches
        """
        outcome = _make_outcome(param_name="MOT_SPIN_MIN", suggested_value=0.15)
        bare_window.summary.related_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.current_parameter_values = lambda: {"MOT_SPIN_MIN": controller_value}

        assert bare_window._fix_for_outcome(outcome) == expected_fixes

    def test_outcome_fix_is_worked_out_when_the_user_clicks_it(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        Review a finding's fix against the controller value at the time of the click, not when the row was drawn.

        GIVEN: a finding for a parameter logged as 0.1, drawn with a Fix button while the controller also held 0.1
        WHEN: other uploads set the controller to 0.12 and then to 0.15, and the user clicks Fix after each
        THEN: the first click proposes 0.12 -> 0.15 and the second reports that no change remains
        """
        controller_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.summary.related_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.logged_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.current_parameter_values = lambda: controller_values
        bare_window.body_frame = MagicMock()
        bare_window._outcome_line(_make_outcome(param_name="MOT_SPIN_MIN", suggested_value=0.15))
        fix = patched_widgets["button"].call_args.kwargs["command"]

        with (
            patch.object(bare_window, "_open_review_dialog") as open_review,
            patch(f"{MODULE}.messagebox.showinfo") as show_info,
        ):
            controller_values["MOT_SPIN_MIN"] = 0.12
            fix()
            controller_values["MOT_SPIN_MIN"] = 0.15
            fix()

        open_review.assert_called_once_with([("MOT_SPIN_MIN", 0.12, 0.15, ["finding"])])
        show_info.assert_called_once()

    def test_outcome_fix_stays_offered_when_the_controller_already_had_the_value(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        Offer the fix the log called for even if the controller already had that value when the row was drawn.

        GIVEN: a finding suggesting 0.15 for a parameter logged as 0.1 that the controller already holds at 0.15
        WHEN: the row is drawn and the controller is then set back to 0.1 before the user clicks Fix
        THEN: the row has a Fix button and the review proposes 0.1 -> 0.15
        """
        controller_values = {"MOT_SPIN_MIN": 0.15}
        bare_window.summary.related_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.logged_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.current_parameter_values = lambda: controller_values
        bare_window.body_frame = MagicMock()
        bare_window._outcome_line(_make_outcome(param_name="MOT_SPIN_MIN", suggested_value=0.15))
        fix = patched_widgets["button"].call_args.kwargs["command"]

        controller_values["MOT_SPIN_MIN"] = 0.1
        with patch.object(bare_window, "_open_review_dialog") as open_review:
            fix()

        open_review.assert_called_once_with([("MOT_SPIN_MIN", 0.1, 0.15, ["finding"])])

    def test_outcome_fix_stays_offered_after_an_upload_from_this_window(
        self, bare_window: LogAnalysisReportWindow, patched_widgets: dict[str, MagicMock]
    ) -> None:
        """
        Keep offering the fix the log called for after this window uploaded it.

        GIVEN: a finding for a parameter logged as 0.1 whose fix to 0.15 was applied from this window
        WHEN: the controller is set back to 0.1 and the row is drawn again, as when the user switches subsystem
        THEN: the row still has a Fix button
        """
        bare_window.summary.related_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.logged_parameter_values = {"MOT_SPIN_MIN": 0.1}
        bare_window.current_parameter_values = lambda: {"MOT_SPIN_MIN": 0.1}
        bare_window.upload_callback = MagicMock(return_value=True)
        bare_window._apply_param_fixes([("MOT_SPIN_MIN", 0.1, 0.15, ["finding"])], MagicMock())
        bare_window.body_frame = MagicMock()

        bare_window._outcome_line(_make_outcome(param_name="MOT_SPIN_MIN", suggested_value=0.15))

        assert [item.kwargs["text"] for item in patched_widgets["button"].call_args_list] == ["Fix"]

    @pytest.mark.parametrize(
        ("controller_value", "suggested_value", "offered"),
        [
            pytest.param(0.15000000596046448, 0.15, False, id="float32-readback-of-the-suggestion"),
            pytest.param(1048574.0, 1048575.0, True, id="one-bit-short-of-a-large-mask"),
            pytest.param(0.15, 0.149999997317791, False, id="six-decimal-mavftp-readback-of-the-suggestion"),
            pytest.param(0.15, 0.150001, True, id="change-in-the-sixth-decimal"),
        ],
    )
    def test_outcome_fix_compares_values_as_the_controller_stores_them(
        self, bare_window: LogAnalysisReportWindow, controller_value: float, suggested_value: float, offered: bool
    ) -> None:
        """
        Compare values at the precision the flight controller's values are read back with.

        GIVEN: a controller value and a finding's suggested value
        WHEN: the fix for the finding is worked out
        THEN: a suggestion read back as its nearest 32-bit float, or rounded to six decimals as a MAVFTP
              download writes it, counts as applied, while a one-bit difference in a large mask or a
              change in the sixth decimal is still offered
        """
        outcome = _make_outcome(param_name="ARMING_CHECK", suggested_value=suggested_value)
        bare_window.current_parameter_values = lambda: {"ARMING_CHECK": controller_value}

        assert bool(bare_window._fix_for_outcome(outcome)) is offered

    @pytest.mark.parametrize("upload_result", [None, True])
    def test_analysis_fix_accepts_non_false_upload_result(
        self, bare_window: LogAnalysisReportWindow, upload_result: bool | None
    ) -> None:
        """
        Treat callbacks without an explicit failure result as successful.

        GIVEN a parameter-fix callback returning None or True,
        WHEN the analysis report applies a fix,
        THEN the displayed parameter state is updated and the dialog closes.
        """
        # Arrange: provide a side-effect callback and a pending parameter fix.
        bare_window.upload_callback = MagicMock(return_value=upload_result)
        fixes = [("MOT_SPIN_MIN", 0.1, 0.15, ["finding"])]
        dialog = MagicMock()

        # Act: apply the proposed change.
        bare_window._apply_param_fixes(fixes, dialog)

        # Assert: None is not mistaken for an upload failure.
        assert bare_window.summary.related_parameter_values == {"MOT_SPIN_MIN": 0.15}
        dialog.destroy.assert_called_once()

    def test_renders_no_hardware_section_when_no_component_data(self, bare_window: LogAnalysisReportWindow) -> None:
        """
        Subsystems with no matching vehicle_components entries do not show a Hardware section.

        GIVEN: The report's vehicle_components has no data for the selected subsystem
        WHEN: That subsystem is rendered
        THEN: "Hardware & Connections" is never passed to _section_heading
        """
        window = self._window_for_render(bare_window)
        availability = _make_availability_result(name="ARM")
        analysis = _make_analysis_result(name="ARM Analysis", outcomes=[])
        window.pairs = [(availability, analysis)]
        window.report = {"vehicle_components": {}}
        window._report_availability_by_name = {}
        window._report_analysis_by_name = {}

        with (
            patch.object(window, "_section_heading") as mock_heading,
            patch.object(window, "_section_body"),
        ):
            window._render_subsystem("ARM")

        headings = [call.args[0] for call in mock_heading.call_args_list]
        assert "Hardware & Connections" not in headings

    def test_returns_early_when_subsystem_name_not_found(self, bare_window: LogAnalysisReportWindow) -> None:
        """
        Selecting a name absent from self.pairs does nothing rather than raising.

        GIVEN: No pair matches the requested subsystem name
        WHEN: _render_subsystem is called with that name
        THEN: No section headings or bodies are rendered
        """
        window = self._window_for_render(bare_window)
        window.pairs = []

        with (
            patch.object(window, "_section_heading") as mock_heading,
            patch.object(window, "_section_body") as mock_body,
        ):
            window._render_subsystem("Nonexistent")

        mock_heading.assert_not_called()
        mock_body.assert_not_called()


class TestStandaloneLogAnalysis:
    """Tests for the standalone log-analysis entry point."""

    def test_argument_parser_accepts_an_omitted_logfile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Users can launch the standalone report without a command-line log path.

        GIVEN: The standalone command is launched without positional arguments
        WHEN: Its arguments are parsed
        THEN: The log-file argument is left unset so the file chooser can be displayed
        """
        # Arrange (Given): Simulate launching without a log path.
        monkeypatch.setattr(sys, "argv", ["frontend_tkinter_log_analysis.py"])

        # Act (When): Parse the command-line arguments.
        args = argument_parser()

        # Assert (Then): The main entry point can request the log interactively.
        assert args.logfile is None

    def test_main_returns_when_logfile_selection_is_cancelled(self, mocker: MockerFixture) -> None:
        """
        Users can cancel the interactive log-file selection without opening a report.

        GIVEN: The standalone report has no command-line log path
        WHEN: The user cancels the file chooser
        THEN: The temporary selector closes and no vehicle project is loaded
        """
        # Arrange (Given): Provide the minimum arguments and a cancelled selection.
        mocker.patch(f"{MODULE}.argument_parser", return_value=Namespace(logfile=None, loglevel="INFO"))
        selector_root = mocker.patch(f"{MODULE}.tk.Tk").return_value
        file_selector = mocker.patch(f"{MODULE}.filedialog.askopenfilename", return_value="")
        local_filesystem = mocker.patch(f"{MODULE}.LocalFilesystem")

        # Act (When): Start the standalone report.
        main()

        # Assert (Then): Clean up the chooser and skip all analysis work.
        selector_root.withdraw.assert_called_once()
        file_selector.assert_called_once()
        selector_root.destroy.assert_called_once()
        local_filesystem.assert_not_called()

    def test_main_analyses_selected_log_and_opens_report(self, mocker: MockerFixture, tmp_path: Path) -> None:
        """
        Users can select a log interactively and open its detailed report.

        GIVEN: The standalone report has no command-line log path and a vehicle project is available
        WHEN: The user selects an ArduPilot binary log
        THEN: The log is analysed with that project's metadata and the report opens
        """
        # Arrange (Given): Provide a selected log and representative vehicle metadata.
        args = Namespace(
            logfile=None,
            loglevel="INFO",
            vehicle_dir=str(tmp_path / "vehicle"),
            vehicle_type="ArduCopter",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )
        mocker.patch(f"{MODULE}.argument_parser", return_value=args)
        selector_root = mocker.patch(f"{MODULE}.tk.Tk").return_value
        mocker.patch(f"{MODULE}.filedialog.askopenfilename", return_value=str(tmp_path / "flight.bin"))
        filesystem = mocker.patch(f"{MODULE}.LocalFilesystem").return_value
        filesystem.vehicle_dir = args.vehicle_dir
        filesystem.vehicle_type = args.vehicle_type
        filesystem.fw_version = "4.6.0"
        filesystem.vehicle_components_fs.data = {"Components": {"Battery": {}}}
        filesystem.configuration_steps = {"01_step.param": {}}
        filesystem.doc_dict = {}
        log_data = mocker.patch(f"{MODULE}.extract_log").return_value
        summary = MagicMock()
        analyze_log_data = mocker.patch(f"{MODULE}.analyze_log_data", return_value=summary)
        report_window_class = mocker.patch(f"{MODULE}.LogAnalysisReportWindow")
        report_window = report_window_class.return_value

        # Act (When): Start the standalone report.
        main()

        # Assert (Then): Analyse the selected log and show its detailed report.
        analyze_log_data.assert_called_once_with(
            log_data,
            project_vehicle_type="ArduCopter",
            project_firmware_version="4.6.0",
            vehicle_components={"Battery": {}},
            configuration_steps={"01_step.param": {}},
            apm_doc=None,
            validate_project=False,
        )
        report_window_class.assert_called_once_with(None, summary)
        report_window.run.assert_called_once()
        selector_root.destroy.assert_called_once()
