"""
Describe the MCP file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from ardupilot_methodic_configurator.data_model_mcp_dto import WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations


class ToolKind(Enum):
    """Tool families offered by the application entry points."""

    FILE_TRANSFER = auto()
    LOG_ANALYSIS = auto()


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """Describe tool side effects and how long a request may run."""

    kind: ToolKind
    read_only: bool = True
    destructive: bool = False
    timeout_seconds: int = 600
    open_world: bool = False


@dataclass(frozen=True, slots=True)
class Tool:
    """Bind the public MCP identifier to the exact method used for schema and dispatch."""

    name: str
    method: Callable[..., WireResult]
    policy: ToolPolicy

    def invoke(self, operations: AmcMcpOperations, arguments: dict[str, Any]) -> WireResult:
        return self.method(operations, **arguments)


_FILE_QUERY = ToolPolicy(ToolKind.FILE_TRANSFER)
_FILE_WRITE = ToolPolicy(ToolKind.FILE_TRANSFER, read_only=False)
_FILE_REPLACE = ToolPolicy(ToolKind.FILE_TRANSFER, read_only=False, destructive=True)
_LOG_QUERY = ToolPolicy(ToolKind.LOG_ANALYSIS, open_world=True)

TOOLS = (
    Tool("amc_ftp_delete", AmcMcpOperations.amc_ftp_delete, _FILE_REPLACE),
    Tool("amc_ftp_download", AmcMcpOperations.amc_ftp_download, _FILE_REPLACE),
    Tool("amc_ftp_download_last_log", AmcMcpOperations.amc_ftp_download_last_log, _FILE_WRITE),
    Tool("amc_ftp_list", AmcMcpOperations.amc_ftp_list, _FILE_QUERY),
    Tool("amc_ftp_mkdir", AmcMcpOperations.amc_ftp_mkdir, _FILE_WRITE),
    Tool("amc_ftp_rename", AmcMcpOperations.amc_ftp_rename, _FILE_REPLACE),
    Tool("amc_ftp_upload", AmcMcpOperations.amc_ftp_upload, _FILE_REPLACE),
    Tool("amc_ftp_verify", AmcMcpOperations.amc_ftp_verify, _FILE_QUERY),
    Tool("amc_analyze_bin_log", AmcMcpOperations.amc_analyze_bin_log, _LOG_QUERY),
    Tool(
        "amc_get_log_analysis_details",
        AmcMcpOperations.amc_get_log_analysis_details,
        ToolPolicy(ToolKind.LOG_ANALYSIS, timeout_seconds=30),
    ),
)
