"""
Log analysis report window for the ArduPilot Methodic Configurator.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import ctypes
import tkinter as tk
from argparse import ArgumentParser, Namespace
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from enum import Enum
from functools import partial
from logging import basicConfig as logging_basicConfig
from tkinter import filedialog, messagebox, ttk
from typing import Any

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_bin_log import extract_log
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_internet import webbrowser_open_url
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer
from ardupilot_methodic_configurator.common_arguments import add_common_arguments
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import ToolKind
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.formatting import format_elapsed_time
from ardupilot_methodic_configurator.frontend_tkinter_autoresize_combobox import AutoResizeCombobox
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import BindWindow, McpWindow, report_context
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_data
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis


class Severity(Enum):
    """Severity tiers for explicitly rated findings and the legend."""

    SEVERE = "severe"
    NEEDS_ATTENTION = "needs_attention"
    INFORMATIONAL = "informational"


_SEVERITY_MARKER_COLOR = {
    Severity.SEVERE: "red3",
    Severity.NEEDS_ATTENTION: "dark orange",
    Severity.INFORMATIONAL: "gray50",
}

_SEVERITY_LABEL = {
    Severity.SEVERE: _("Severe"),
    Severity.NEEDS_ATTENTION: _("Needs attention"),
    Severity.INFORMATIONAL: _("Informational"),
}

_SEVERITY_TOOLTIP = {
    Severity.SEVERE: _("A serious issue that should be fixed before further flights"),
    Severity.NEEDS_ATTENTION: _("Worth reviewing, may or may not need action"),
    Severity.INFORMATIONAL: _("For your information only, no action expected"),
}


def _collect_links(availability_dict: dict[str, Any] | None, analysis_dict: dict[str, Any] | None) -> list[dict[str, Any]]:
    seen: set[tuple[str | None, str | None]] = set()
    links: list[dict[str, Any]] = []

    def _add(step_info: dict[str, Any] | None) -> None:
        if not step_info:
            return
        key = (step_info.get("wiki_url"), step_info.get("blog_url"))
        if key == (None, None) or key in seen:
            return
        seen.add(key)
        links.append(step_info)

    if availability_dict:
        for issue in availability_dict.get("issues", []):
            _add(issue.get("step_info"))
    if analysis_dict:
        for outcome in analysis_dict.get("outcomes", []):
            _add(outcome.get("step_info"))

    return links


def _format_component(component: dict[str, Any]) -> list[str]:  # pylint: disable=too-many-locals
    lines: list[str] = []

    product = component.get("Product", {})
    if isinstance(product, dict):
        manufacturer = str(product.get("Manufacturer") or "").strip()
        model = str(product.get("Model") or "").strip()
        name = " ".join(part for part in (manufacturer, model) if part)
        if name:
            lines.append(name)

    firmware = component.get("Firmware", {})
    if isinstance(firmware, dict):
        fw_type = str(firmware.get("Type") or "").strip()
        fw_version = str(firmware.get("Version") or "").strip()
        firmware_text = " ".join(part for part in (fw_type, fw_version) if part)
        if firmware_text:
            lines.append(_("Firmware: {text}").format(text=firmware_text))

    for key, value in component.items():
        if not isinstance(value, dict) or "Connection" not in key:
            continue
        conn_type = str(value.get("Type") or "").strip()
        conn_protocol = str(value.get("Protocol") or "").strip()
        conn_text = " / ".join(part for part in (conn_type, conn_protocol) if part)
        if conn_text:
            lines.append(f"{key}: {conn_text}")

    notes = str(component.get("Notes") or "").strip()
    if notes:
        lines.append(_("Notes: {notes}").format(notes=notes))

    return lines


def current_parameter_value(
    param_name: str,
    logged_values: Mapping[str, float],
    controller_values: Callable[[], Mapping[str, float]] | None,
) -> float | None:
    """
    Return the value that a proposed parameter fix starts from.

    The controller value is preferred because it includes every change made since the flight,
    such as a fix applied from another report window. The logged value is the fallback when
    the controller does not report the parameter, for example when none is connected.
    """
    if controller_values is not None and (value := controller_values().get(param_name)) is not None:
        return float(value)
    return logged_values.get(param_name)


def is_same_parameter_value(first: float, second: float) -> bool:
    """
    Return whether two values are equal as the flight controller's parameter values are read back.

    The controller stores the nearest 32-bit float, for example 0.15000000596 for 0.15,
    and a MAVFTP download writes that rounded to six decimals.
    """
    first_stored, second_stored = ctypes.c_float(first).value, ctypes.c_float(second).value
    return first_stored == second_stored or format(first_stored, ".6f") == format(second_stored, ".6f")


class LogAnalysisReportWindow(BaseWindow):  # pylint: disable=too-many-instance-attributes
    """Log analysis window."""

    def __init__(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        root_tk: tk.Tk | tk.Toplevel | None,
        summary: LogSummary,
        report: dict[str, Any] | None = None,
        is_fc_connected: bool = False,
        upload_callback: Callable[[dict[str, Par]], bool | None] | None = None,
        current_parameter_values: Callable[[], Mapping[str, float]] | None = None,
        logged_parameter_values: Mapping[str, float] | None = None,
    ) -> None:
        super().__init__(root_tk)
        self._operation_active = False
        self._close_pending = False
        self.summary = summary
        self.report = report
        self.is_fc_connected = is_fc_connected
        self.upload_callback = upload_callback
        self.current_parameter_values = current_parameter_values
        # Fixes applied from the report windows update the summary, so keep the values the log recorded apart.
        # The availability report passes its own copy, taken before any of its fixes were applied.
        self.logged_parameter_values = dict(
            summary.related_parameter_values if logged_parameter_values is None else logged_parameter_values
        )
        self._ai_panel_visible = False

        self.pairs = summary.paired_availability_and_analysis_results()
        self.subsystem_names = [q.name for q, _a in self.pairs]

        self._report_availability_by_name: dict[str, dict[str, Any]] = {}
        self._report_analysis_by_name: dict[str, dict[str, Any]] = {}
        if report is not None:
            for entry in report.get("data_availability", []):
                self._report_availability_by_name[entry.get("name", "")] = entry
            for entry in report.get("analysis", []):
                name = entry.get("name", "")
                self._report_analysis_by_name[name.removesuffix(" Analysis")] = entry

        self.root.title(_("Log Analysis"))
        self.root.geometry(self.calculate_scaled_geometry(1200, 800))
        self.center_window(self.root, root_tk if root_tk is not None else self.root)
        self.root.resizable(width=True, height=True)

        self._build_header()

        self.scroll_container = ScrollFrame(self.main_frame)
        self.scroll_container.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=20, pady=(6, 14))
        self.body_frame = self.scroll_container.view_port

        if self.subsystem_names:
            self.selector.set(self.subsystem_names[0])
            self._render_subsystem(self.subsystem_names[0])

    def _build_header(self) -> None:
        header = ttk.Frame(self.main_frame)
        header.pack(side=tk.TOP, fill=tk.X, padx=20, pady=(16, 4))

        left_col = ttk.Frame(header)
        left_col.pack(side=tk.LEFT, anchor=tk.NW)

        ttk.Label(left_col, text=_("Log Analysis"), font=("TkDefaultFont", 16, "bold")).pack(anchor=tk.W)

        selector_row = ttk.Frame(left_col)
        selector_row.pack(anchor=tk.W, pady=(8, 0))
        ttk.Label(selector_row, text=_("Subsystem:"), font=("TkDefaultFont", 13, "bold")).pack(side=tk.LEFT, padx=(0, 8))
        self.selector = AutoResizeCombobox(
            selector_row,
            self.subsystem_names,
            self.subsystem_names[0] if self.subsystem_names else "",
            _("Select a subsystem to view its details"),
            state="readonly",
            width=30,
        )
        self.selector.pack(side=tk.LEFT)
        self.selector.bind("<<ComboboxSelected>>", lambda _event: self._render_subsystem(self.selector.get()))

        right_col = ttk.Frame(header)
        right_col.pack(side=tk.RIGHT, anchor=tk.NE)
        self._build_legend(right_col)

    def _build_legend(self, parent: ttk.Frame) -> None:
        legend_frame = ttk.LabelFrame(parent, text=_("Legend"))
        legend_frame.pack(side=tk.LEFT, anchor=tk.N, padx=(0, 20))
        show_tooltip(legend_frame, _("Severity of a finding"), position_below=False)

        for severity in Severity:
            row = ttk.Frame(legend_frame)
            row.pack(anchor=tk.W, padx=8, pady=2)
            marker = ttk.Label(row, text="\u25a0", font=("TkDefaultFont", 12), foreground=_SEVERITY_MARKER_COLOR[severity])
            marker.pack(side=tk.LEFT, padx=(0, 6))
            label = ttk.Label(row, text=_SEVERITY_LABEL[severity], font=("TkDefaultFont", 13))
            label.pack(side=tk.LEFT)
            show_tooltip(label, _SEVERITY_TOOLTIP[severity])
            show_tooltip(marker, _SEVERITY_TOOLTIP[severity])

    def _render_subsystem(self, name: str) -> None:  # pylint: disable=too-many-locals, too-many-branches
        for widget in self.body_frame.winfo_children():
            widget.destroy()

        matching = [(q, a) for q, a in self.pairs if q.name == name]
        if not matching:
            return
        availability_result, analysis_result = matching[0]

        availability_dict = self._report_availability_by_name.get(name)
        analysis_dict = self._report_analysis_by_name.get(name)

        self._section_heading(_("Links"))
        links = _collect_links(availability_dict, analysis_dict)
        if not links:
            self._section_body(_("No linked documentation for this subsystem."))
        else:
            for link in links:
                if link.get("wiki_url"):
                    self._section_link(_("Wiki"), link.get("wiki_text") or link["wiki_url"], link["wiki_url"])
                if link.get("blog_url"):
                    self._section_link(_("Guide"), link.get("blog_text") or link["blog_url"], link["blog_url"])

        vehicle_components = (self.report or {}).get("vehicle_components") or {}
        component_keys = self.summary.component_keys_for_subsystem(availability_result.subsystem_key)
        hardware_lines: list[tuple[str, list[str]]] = []
        for key in component_keys:
            component = vehicle_components.get(key)
            if isinstance(component, dict):
                formatted = _format_component(component)
                if formatted:
                    hardware_lines.append((key, formatted))

        if hardware_lines:
            self._section_heading(_("Hardware & Connections"))
            for component_name, lines in hardware_lines:
                self._section_body(component_name, bold=True)
                for line in lines:
                    self._bullet_line(line)

        self._section_heading(_("Availability"))
        self._section_body(availability_result.reason)
        for issue in availability_result.issues:
            self._bullet_line(issue.message)

        self._section_heading(_("Analysis"))
        if analysis_result is None:
            self._section_body(_("Not yet analyzed - {reason}").format(reason=availability_result.reason))
        else:
            self._section_body(analysis_result.reason)
            if analysis_result.outcomes:
                self._render_outcomes(analysis_result.outcomes, apply_together=analysis_result.apply_together)
            else:
                self._section_body(_("No findings."))

    def _section_heading(self, text: str) -> None:
        ttk.Label(self.body_frame, text=text, font=("TkDefaultFont", 16, "bold"), foreground="#333333").pack(
            anchor=tk.W, pady=(16, 6)
        )

    @staticmethod
    def _set_wraplength(label: ttk.Label, event: tk.Event) -> None:
        """Wrap report text to the width allocated to its label."""
        label.configure(wraplength=max(10, event.width - 15))

    def _render_outcomes(self, outcomes: Sequence[LogAnalysis], *, apply_together: bool = False) -> None:
        """Render outcomes in list order with optional consecutive group headings."""
        if apply_together:
            button = ttk.Button(self.body_frame, text=_("Review Proposal"), command=partial(self._review_proposal, outcomes))
            button.pack(anchor=tk.W, padx=(10, 0), pady=5)
            show_tooltip(button, _("Review all fitted parameters before uploading them together"))
        render_outcome = partial(self._outcome_line, offer_fix=False) if apply_together else self._outcome_line
        previous_group: str | None = None
        for outcome in outcomes:
            if outcome.group is not None and outcome.group != previous_group:
                self._group_heading(outcome.group)
            render_outcome(outcome)
            previous_group = outcome.group

    def _review_proposal(self, outcomes: Sequence[LogAnalysis]) -> None:
        fixes = [fix for outcome in outcomes for fix in self._fix_for_outcome(outcome, include_all=True)]
        if fixes:
            warnings = [outcome.message for outcome in outcomes if outcome.severity == "warning"]
            self._open_review_dialog(fixes, proposal_warnings=warnings)

    def _group_heading(self, text: str) -> None:
        ttk.Label(self.body_frame, text=text, font=("TkDefaultFont", 13, "bold")).pack(anchor=tk.W, padx=(10, 0), pady=(12, 3))

    def _section_body(self, text: str, *, bold: bool = False) -> None:
        font = ("TkDefaultFont", 14, "bold") if bold else ("TkDefaultFont", 14)
        label = ttk.Label(self.body_frame, text=text, font=font, justify=tk.LEFT)
        label.pack(anchor=tk.W, pady=2, fill=tk.X)
        label.bind("<Configure>", partial(self._set_wraplength, label))

    def _bullet_line(self, text: str) -> None:
        row = ttk.Frame(self.body_frame)
        row.pack(anchor=tk.W, fill=tk.X, pady=2)

        ttk.Label(row, text="\u2022", font=("TkDefaultFont", 16), foreground="#666666").pack(
            side=tk.LEFT, padx=(10, 8), anchor=tk.N, pady=(0, 0)
        )
        label = ttk.Label(row, text=text, font=("TkDefaultFont", 14), justify=tk.LEFT)
        label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        label.bind("<Configure>", partial(self._set_wraplength, label))

    def _outcome_line(self, outcome: LogAnalysis, *, offer_fix: bool = True) -> None:
        timestamp_text = f"{format_elapsed_time(outcome.timestamp_us / 1e6)}  " if outcome.timestamp_us is not None else ""
        if isinstance(outcome.end_timestamp_us, (int, float)) and outcome.end_timestamp_us != outcome.timestamp_us:
            timestamp_text = f"{timestamp_text.strip()} - {format_elapsed_time(outcome.end_timestamp_us / 1e6)}  "
        row = ttk.Frame(self.body_frame)
        row.pack(anchor=tk.W, padx=(10, 0), pady=5, fill=tk.X)
        severity = (
            {"critical": Severity.SEVERE, "warning": Severity.NEEDS_ATTENTION, "informational": Severity.INFORMATIONAL}.get(
                outcome.severity
            )
            if isinstance(outcome.severity, str)
            else None
        )
        if severity is not None:
            marker = ttk.Label(row, text="\u25a0", foreground=_SEVERITY_MARKER_COLOR[severity])
            marker.pack(side=tk.LEFT, padx=(0, 6), anchor=tk.N)
            show_tooltip(marker, _SEVERITY_TOOLTIP[severity])
        label = ttk.Label(
            row,
            text=f"{timestamp_text}{outcome.message}",
            font=("TkDefaultFont", 14),
            justify=tk.LEFT,
        )
        label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        label.bind("<Configure>", partial(self._set_wraplength, label))

        if isinstance(outcome.evidence, dict) and outcome.evidence:
            show_tooltip(
                label,
                "\n".join(
                    f"{name}: {value:.0f}" if float(value).is_integer() else f"{name}: {value:.3g}"
                    for name, value in outcome.evidence.items()
                ),
            )

        if offer_fix and self._fix_for_outcome(outcome, from_log=True):
            fix_button = ttk.Button(row, text=_("Fix"), command=partial(self._review_fix_for_outcome, outcome))
            fix_button.pack(side=tk.RIGHT, padx=(8, 0))

    def _review_fix_for_outcome(self, outcome: LogAnalysis) -> None:
        """Review an outcome's fix against the parameter values at the click, which later uploads may have changed."""
        if fixes := self._fix_for_outcome(outcome):
            self._open_review_dialog(fixes)
        else:
            messagebox.showinfo(
                _("Review Parameter Changes"),
                _("There are no remaining parameter changes for this finding."),
                parent=self.root,
            )

    def _fix_for_outcome(
        self, outcome: LogAnalysis, *, include_all: bool = False, from_log: bool = False
    ) -> list[tuple[str, float | None, float, list[str]]]:
        """Propose the outcome's change from the current parameter value, or from the logged one when from_log is set."""
        if not isinstance(outcome.param_name, str) or not isinstance(outcome.suggested_value, (int, float)):
            return []
        current = (
            self.logged_parameter_values.get(outcome.param_name)
            if from_log
            else current_parameter_value(
                outcome.param_name, self.summary.related_parameter_values, self.current_parameter_values
            )
        )
        if not include_all and (current is None or is_same_parameter_value(float(outcome.suggested_value), current)):
            return []
        return [(outcome.param_name, current, float(outcome.suggested_value), [outcome.message])]

    def _open_review_dialog(
        self, fixes: Sequence[tuple[str, float | None, float, list[str]]], *, proposal_warnings: Sequence[str] | None = None
    ) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title(_("Review Parameter Changes"))
        dialog.geometry(self.calculate_scaled_geometry(520, 172 + 28 * len(fixes) + 80 * bool(proposal_warnings)))
        self.center_window(dialog, self.root)
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(
            dialog,
            text=_("The following parameter change(s) are proposed:")
            if proposal_warnings is None
            else _("Review all fitted values for this proposal."),
            font=("TkDefaultFont", 11, "bold"),
        ).pack(anchor=tk.W, padx=14, pady=(14, 6))
        for warning in proposal_warnings or ():
            label = ttk.Label(dialog, text=warning, justify=tk.LEFT)
            label.pack(fill=tk.X, padx=14, pady=(0, 6))
            label.bind("<Configure>", partial(self._set_wraplength, label))
        rows_frame = ttk.Frame(dialog)
        rows_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 6))
        if proposal_warnings is not None:
            ttk.Label(rows_frame, text=_("Current value → Fitted value")).pack(anchor=tk.W)
        for param_name, current, proposed, reasons in fixes:
            row = ttk.Frame(rows_frame)
            row.pack(fill=tk.X, pady=4)
            ttk.Label(row, text=param_name, width=18, font=("TkDefaultFont", 11, "bold")).pack(side=tk.LEFT)
            ttk.Label(row, text=str(current) if current is not None else _("Unknown"), foreground="gray").pack(
                side=tk.LEFT, padx=(0, 6)
            )
            ttk.Label(row, text="->").pack(side=tk.LEFT, padx=(0, 6))
            value_lbl = ttk.Label(row, text=str(proposed), foreground="darkgreen", font=("TkDefaultFont", 11, "bold"))
            value_lbl.pack(side=tk.LEFT)
            show_tooltip(value_lbl, "\n".join(f"- {reason}" for reason in reasons))

        button_row = ttk.Frame(dialog)
        button_row.pack(fill=tk.X, padx=14, pady=(6, 14))
        ttk.Button(button_row, text=_("Cancel"), command=dialog.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        upload_button = ttk.Button(
            button_row,
            text=_("Apply & Upload"),
            command=partial(self._apply_param_fixes, fixes, dialog),
        )
        upload_button.configure(state="normal" if self.is_fc_connected else "disabled")
        upload_button.pack(side=tk.RIGHT)
        if not self.is_fc_connected:
            show_tooltip(upload_button, _("No flight controller connected, upload not available"))

    def _apply_param_fixes(self, fixes: Sequence[tuple[str, float | None, float, list[str]]], dialog: tk.Toplevel) -> None:
        changes = {param_name: Par(proposed, "") for param_name, _current, proposed, _reasons in fixes}
        if self.upload_callback is not None:
            upload_result = self.upload_callback(changes)
            if upload_result is False:
                return
        self.summary.related_parameter_values.update({name: par.value for name, par in changes.items()})
        dialog.destroy()

    def _section_link(self, tag: str, text: str, url: str) -> None:
        row = ttk.Frame(self.body_frame)
        row.pack(anchor=tk.W, pady=3, padx=(10, 0))
        ttk.Label(row, text=f"[{tag}]", font=("TkDefaultFont", 13, "bold"), foreground="#777777").pack(
            side=tk.LEFT, padx=(0, 6)
        )
        link = ttk.Label(row, text=text, font=("TkDefaultFont", 14), foreground="#0055cc", cursor="hand2")
        link.pack(side=tk.LEFT)
        link.bind("<Button-1>", lambda _event: webbrowser_open_url(url))

    @contextmanager
    def reserve_operation(self) -> Generator[bool]:
        """Keep the Tk event loop alive until the report worker returns."""
        if self._operation_active or self._close_pending:
            yield False
            return
        self._operation_active = True
        try:
            yield True
        finally:
            self._operation_active = False
            if self._close_pending:
                self.root.after_idle(self.root.destroy)

    def close(self) -> None:
        if self._operation_active:
            self._close_pending = True
        elif not self._close_pending:
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


REPORT_MCP: McpWindow[LogAnalysisReportWindow] = McpWindow({ToolKind.LOG_ANALYSIS: lambda window: window.reserve_operation})


def create_argument_parser() -> ArgumentParser:
    """Build the command-line parser for the standalone log-analysis report."""
    parser = ArgumentParser(description=_("Display the detailed analysis of an ArduPilot flight log."))
    parser.add_argument(
        "logfile",
        nargs="?",
        help=_("ArduPilot binary flight log (.bin) to analyse; opens a file selector when omitted"),
    )
    parser = LocalFilesystem.add_argparse_arguments(parser)
    return add_common_arguments(AmcMcpServer.add_argparse_arguments(parser))


def argument_parser() -> Namespace:  # pragma: no cover
    """Parse command-line arguments for the standalone log-analysis report."""
    return create_argument_parser().parse_args()


def main() -> None:  # pragma: no cover
    """Open the detailed log-analysis report without starting the full application."""
    args = argument_parser()
    logging_basicConfig(level=args.loglevel, format="%(asctime)s - %(levelname)s - %(message)s")

    with REPORT_MCP.session(args) as bind:
        _run_standalone_report(args, bind)


def _run_standalone_report(args: Namespace, bind: BindWindow[LogAnalysisReportWindow]) -> None:
    logfile = args.logfile
    if not logfile:
        selector_root = tk.Tk()
        selector_root.withdraw()
        try:
            logfile = filedialog.askopenfilename(
                parent=selector_root,
                title=_("Select a flight log"),
                filetypes=[(_("ArduPilot binary log files"), "*.bin"), (_("All files"), "*.*")],
            )
        finally:
            selector_root.destroy()
        if not logfile:
            return

    filesystem = LocalFilesystem(
        args.vehicle_dir,
        args.vehicle_type,
        "",
        args.allow_editing_template_files,
        args.save_component_to_system_templates,
    )
    log_data = extract_log(logfile)
    summary = analyze_log_data(
        log_data,
        project_vehicle_type=filesystem.vehicle_type,
        project_firmware_version=filesystem.fw_version,
        vehicle_components=(filesystem.vehicle_components_fs.data or {}).get("Components", {}),
        configuration_steps=filesystem.configuration_steps,
        apm_doc=filesystem.doc_dict or None,
        validate_project=False,
    )
    window = LogAnalysisReportWindow(None, summary)
    window.root.protocol("WM_DELETE_WINDOW", window.close)
    context = partial(report_context, filesystem, logfile, partial(LogAnalysisReportWindow, window.root))
    with bind(window, context):
        window.run()


if __name__ == "__main__":  # pragma: no cover
    main()
