"""
Describe the MCP editor, file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Any, Literal

from ardupilot_methodic_configurator.data_model_mcp_dto import WireResult, to_jsonable
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, EditorOperations
from ardupilot_methodic_configurator.data_model_mcp_services import Result


class ToolKind(Enum):
    """Tool families offered by the application entry points."""

    FILE_TRANSFER = auto()
    LOG_ANALYSIS = auto()
    EDITOR = auto()


FileTarget = Literal["local", "remote"]


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """Describe tool effects, opt-in confirmation and request time limits."""

    kind: ToolKind
    writes: FileTarget | None = None
    destructive: bool = False
    timeout_seconds: int = 600
    open_world: bool = False
    requires_editor_session: bool = False
    optional_confirmation: str | None = None

    @property
    def read_only(self) -> bool:
        return self.writes is None and not self.requires_editor_session


@dataclass(frozen=True, slots=True)
class Tool:
    """Bind the public MCP identifier to the exact method used for schema and dispatch."""

    name: str
    method: Callable[..., WireResult | Result]
    policy: ToolPolicy

    def public_signature(self) -> inspect.Signature:
        """Dispatch supplies self positionally and the client supplies named arguments."""
        signature = inspect.signature(self.method)
        parameters = list(signature.parameters.values())
        if (
            not parameters
            or parameters[0].name != "self"
            or parameters[0].kind not in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ):
            message = f"{self.name} requires an unbound operations method with self first"
            raise TypeError(message)
        for parameter in parameters[1:]:
            if parameter.name == "context" or parameter.kind not in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                message = f"{self.name} has an unsupported tool argument: {parameter.name}"
                raise TypeError(message)
        return signature.replace(parameters=parameters[1:])

    def prepare_handler(self, handler: Callable[..., Any]) -> None:
        """Expose the operation's arguments and docs with the SDK handler's context and result types."""
        signature = self.public_signature()
        adapter = inspect.signature(handler)
        context = adapter.parameters["context"].replace(kind=inspect.Parameter.KEYWORD_ONLY)
        handler.__doc__ = self.method.__doc__
        handler.__annotations__ = {
            **self.method.__annotations__,
            "context": context.annotation,
            "return": adapter.return_annotation,
        }
        parameters = list(signature.parameters.values())
        if self.policy.requires_editor_session:
            parameters.append(inspect.Parameter("editor_session_id", inspect.Parameter.KEYWORD_ONLY, annotation=str))
            handler.__annotations__["editor_session_id"] = str
        vars(handler)["__signature__"] = signature.replace(
            parameters=[*parameters, context], return_annotation=adapter.return_annotation
        )

    def invoke(
        self, operations: AmcMcpOperations | EditorOperations, arguments: dict[str, Any], **metadata: object
    ) -> WireResult:
        result = self.method(operations, **arguments)
        if isinstance(result, WireResult):
            return result
        return WireResult.from_jsonable(to_jsonable({**result, **metadata}))


_FILE_QUERY = ToolPolicy(ToolKind.FILE_TRANSFER)
_REMOTE_CREATE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="remote")
_REMOTE_CHANGE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="remote", destructive=True)
_LOCAL_CREATE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="local")
_LOCAL_CHANGE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="local", destructive=True)

_QUERY = ToolPolicy(ToolKind.EDITOR, timeout_seconds=30)
_EDIT = ToolPolicy(ToolKind.EDITOR, requires_editor_session=True)

TOOLS = (
    Tool("amc_add_parameters", EditorOperations.amc_add_parameters, replace(_EDIT, optional_confirmation="add_parameter")),
    Tool("amc_delete_parameters", EditorOperations.amc_delete_parameters, replace(_EDIT, destructive=True)),
    Tool("amc_get_current_step", EditorOperations.amc_get_current_step, _QUERY),
    Tool("amc_get_fc_parameters", EditorOperations.amc_get_fc_parameters, ToolPolicy(ToolKind.EDITOR)),
    Tool("amc_get_firmware_defaults", EditorOperations.amc_get_firmware_defaults, _QUERY),
    Tool("amc_get_param_info", EditorOperations.amc_get_param_info, _QUERY),
    Tool("amc_get_parameter_documentation", EditorOperations.amc_get_parameter_documentation, _QUERY),
    Tool("amc_get_parameter_provenance", EditorOperations.amc_get_parameter_provenance, _QUERY),
    Tool("amc_get_project_overview", EditorOperations.amc_get_project_overview, _QUERY),
    Tool("amc_get_status", EditorOperations.amc_get_status, _QUERY),
    Tool("amc_get_step_diffs", EditorOperations.amc_get_step_diffs, _QUERY),
    Tool("amc_get_step_parameters", EditorOperations.amc_get_step_parameters, _QUERY),
    Tool("amc_get_steps", EditorOperations.amc_get_steps, _QUERY),
    Tool("amc_get_upload_preview", EditorOperations.amc_get_upload_preview, _QUERY),
    Tool("amc_get_vehicle_components", EditorOperations.amc_get_vehicle_components, _QUERY),
    Tool("amc_navigate", EditorOperations.amc_navigate, _EDIT),
    Tool("amc_search_parameters", EditorOperations.amc_search_parameters, _QUERY),
    Tool(
        "amc_set_change_reasons", EditorOperations.amc_set_change_reasons, replace(_EDIT, optional_confirmation="reason_edit")
    ),
    Tool(
        "amc_set_manual_override", EditorOperations.amc_set_manual_override, replace(_EDIT, optional_confirmation="flag_edit")
    ),
    Tool(
        "amc_set_parameter_values",
        EditorOperations.amc_set_parameter_values,
        replace(_EDIT, optional_confirmation="value_edit"),
    ),
    Tool("amc_set_upload_flags", EditorOperations.amc_set_upload_flags, replace(_EDIT, optional_confirmation="flag_edit")),
    Tool("amc_set_vehicle_component_values", EditorOperations.amc_set_vehicle_component_values, _EDIT),
    Tool("amc_set_vehicle_usecase", EditorOperations.amc_set_vehicle_usecase, _EDIT),
    Tool("amc_validate_current_step", EditorOperations.amc_validate_current_step, _QUERY),
    Tool("amc_validate_step", EditorOperations.amc_validate_step, _QUERY),
    Tool("amc_ftp_delete", AmcMcpOperations.amc_ftp_delete, _REMOTE_CHANGE),
    Tool("amc_ftp_download", AmcMcpOperations.amc_ftp_download, _LOCAL_CHANGE),
    Tool("amc_ftp_download_last_log", AmcMcpOperations.amc_ftp_download_last_log, _LOCAL_CREATE),
    Tool("amc_ftp_list", AmcMcpOperations.amc_ftp_list, _FILE_QUERY),
    Tool("amc_ftp_mkdir", AmcMcpOperations.amc_ftp_mkdir, _REMOTE_CREATE),
    Tool("amc_ftp_rename", AmcMcpOperations.amc_ftp_rename, _REMOTE_CHANGE),
    Tool("amc_ftp_upload", AmcMcpOperations.amc_ftp_upload, _REMOTE_CHANGE),
    Tool("amc_ftp_verify", AmcMcpOperations.amc_ftp_verify, _FILE_QUERY),
    Tool(
        "amc_analyze_bin_log",
        AmcMcpOperations.amc_analyze_bin_log,
        ToolPolicy(ToolKind.LOG_ANALYSIS, open_world=True, optional_confirmation="log_analysis"),
    ),
    Tool(
        "amc_get_log_analysis_details",
        AmcMcpOperations.amc_get_log_analysis_details,
        ToolPolicy(ToolKind.LOG_ANALYSIS, timeout_seconds=30),
    ),
)
