"""
Describe the MCP file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Literal

from ardupilot_methodic_configurator.data_model_mcp_dto import WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations


class ToolKind(Enum):
    """Tool families offered by the application entry points."""

    FILE_TRANSFER = auto()
    LOG_ANALYSIS = auto()


FileTarget = Literal["local", "remote"]


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """Describe tool side effects and how long a request may run."""

    kind: ToolKind
    writes: FileTarget | None = None
    destructive: bool = False
    timeout_seconds: int = 600
    open_world: bool = False

    @property
    def read_only(self) -> bool:
        return self.writes is None


@dataclass(frozen=True, slots=True)
class Tool:
    """Bind the public MCP identifier to the exact method used for schema and dispatch."""

    name: str
    method: Callable[..., WireResult]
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
        vars(handler)["__signature__"] = signature.replace(
            parameters=[*signature.parameters.values(), context], return_annotation=adapter.return_annotation
        )

    def invoke(self, operations: AmcMcpOperations, arguments: dict[str, Any]) -> WireResult:
        return self.method(operations, **arguments)


_FILE_QUERY = ToolPolicy(ToolKind.FILE_TRANSFER)
_REMOTE_CREATE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="remote")
_REMOTE_CHANGE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="remote", destructive=True)
_LOCAL_CREATE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="local")
_LOCAL_CHANGE = ToolPolicy(ToolKind.FILE_TRANSFER, writes="local", destructive=True)
_LOG_QUERY = ToolPolicy(ToolKind.LOG_ANALYSIS, open_world=True)

TOOLS = (
    Tool("amc_ftp_delete", AmcMcpOperations.amc_ftp_delete, _REMOTE_CHANGE),
    Tool("amc_ftp_download", AmcMcpOperations.amc_ftp_download, _LOCAL_CHANGE),
    Tool("amc_ftp_download_last_log", AmcMcpOperations.amc_ftp_download_last_log, _LOCAL_CREATE),
    Tool("amc_ftp_list", AmcMcpOperations.amc_ftp_list, _FILE_QUERY),
    Tool("amc_ftp_mkdir", AmcMcpOperations.amc_ftp_mkdir, _REMOTE_CREATE),
    Tool("amc_ftp_rename", AmcMcpOperations.amc_ftp_rename, _REMOTE_CHANGE),
    Tool("amc_ftp_upload", AmcMcpOperations.amc_ftp_upload, _REMOTE_CHANGE),
    Tool("amc_ftp_verify", AmcMcpOperations.amc_ftp_verify, _FILE_QUERY),
    Tool("amc_analyze_bin_log", AmcMcpOperations.amc_analyze_bin_log, _LOG_QUERY),
    Tool(
        "amc_get_log_analysis_details",
        AmcMcpOperations.amc_get_log_analysis_details,
        ToolPolicy(ToolKind.LOG_ANALYSIS, timeout_seconds=30),
    ),
)
