"""
Describe each MCP tool's request policy for the server and Tk adapters.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum, auto
from types import MappingProxyType

from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError


class ToolKind(Enum):
    """Tool families that need different handling by the editor adapter."""

    EDITOR = auto()
    STATUS = auto()
    CONTROLLER_PARAMETERS = auto()
    FILE_TRANSFER = auto()
    LOG_ANALYSIS = auto()
    COMPONENT_EDIT = auto()


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """Static request rules; the adapter supplies settings and checks live state."""

    read_only: bool = True
    requires_editor_session: bool = False
    destructive: bool = False
    kind: ToolKind = ToolKind.EDITOR
    timeout_seconds: int = 30
    timeout_setting: str | None = None
    optional_confirmation: str | None = None

    def is_live_read(self, arguments: Mapping[str, object]) -> bool:
        """Identify controller reads that touch the live link instead of the cache."""
        return self.kind is ToolKind.CONTROLLER_PARAMETERS and arguments.get("source") == "live"

    def confirmation_for(self, *, live_read: bool) -> str | None:
        """Return the optional confirmation setting for this invocation."""
        return "live_read" if live_read else self.optional_confirmation


_QUERY = ToolPolicy()
_EDIT = ToolPolicy(read_only=False, requires_editor_session=True, timeout_seconds=600)
_FILE_QUERY = ToolPolicy(kind=ToolKind.FILE_TRANSFER, timeout_seconds=600)
_FILE_EDIT = replace(_EDIT, kind=ToolKind.FILE_TRANSFER)

# Only listed operations are exposed. Names are the public MCP tool identifiers.
TOOL_POLICIES: Mapping[str, ToolPolicy] = MappingProxyType(
    {
        "amc_add_parameters": replace(_EDIT, optional_confirmation="add_parameter"),
        "amc_analyze_bin_log": ToolPolicy(
            kind=ToolKind.LOG_ANALYSIS, timeout_seconds=600, optional_confirmation="log_analysis"
        ),
        "amc_delete_parameters": replace(_EDIT, destructive=True),
        "amc_ftp_delete": replace(_FILE_EDIT, destructive=True),
        "amc_ftp_download": _FILE_EDIT,
        "amc_ftp_download_last_log": _FILE_EDIT,
        "amc_ftp_list": _FILE_QUERY,
        "amc_ftp_mkdir": _FILE_EDIT,
        "amc_ftp_rename": replace(_FILE_EDIT, destructive=True),
        "amc_ftp_upload": replace(_FILE_EDIT, destructive=True),
        "amc_ftp_verify": _FILE_QUERY,
        "amc_get_current_step": _QUERY,
        "amc_get_fc_parameters": ToolPolicy(kind=ToolKind.CONTROLLER_PARAMETERS, timeout_seconds=600),
        "amc_get_firmware_defaults": _QUERY,
        "amc_get_log_analysis_details": _QUERY,
        "amc_get_param_info": _QUERY,
        "amc_get_parameter_documentation": _QUERY,
        "amc_get_parameter_provenance": _QUERY,
        "amc_get_project_overview": _QUERY,
        "amc_get_status": ToolPolicy(kind=ToolKind.STATUS),
        "amc_get_step_diffs": _QUERY,
        "amc_get_step_parameters": _QUERY,
        "amc_get_steps": _QUERY,
        "amc_get_upload_preview": _QUERY,
        "amc_get_vehicle_components": _QUERY,
        "amc_navigate": replace(_EDIT, timeout_setting="mcp_navigation_timeout_s"),
        "amc_search_parameters": _QUERY,
        "amc_set_change_reasons": replace(_EDIT, optional_confirmation="reason_edit"),
        "amc_set_manual_override": replace(_EDIT, optional_confirmation="flag_edit"),
        "amc_set_parameter_values": replace(_EDIT, optional_confirmation="value_edit"),
        "amc_set_upload_flags": replace(_EDIT, optional_confirmation="flag_edit"),
        "amc_set_vehicle_component_values": replace(_EDIT, kind=ToolKind.COMPONENT_EDIT),
        "amc_validate_current_step": _QUERY,
        "amc_validate_step": _QUERY,
    }
)


def tool_policy(name: str) -> ToolPolicy:
    """Look up an exposed tool, rejecting unlisted operations."""
    try:
        return TOOL_POLICIES[name]
    except KeyError as exc:
        raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown MCP tool.") from exc
