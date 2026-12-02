"""
Describe the MCP file-transfer and log-analysis tools.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass
from enum import Enum, auto
from types import MappingProxyType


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


_FILE_QUERY = ToolPolicy(ToolKind.FILE_TRANSFER)
_FILE_WRITE = ToolPolicy(ToolKind.FILE_TRANSFER, read_only=False)
_FILE_REPLACE = ToolPolicy(ToolKind.FILE_TRANSFER, read_only=False, destructive=True)
_LOG_QUERY = ToolPolicy(ToolKind.LOG_ANALYSIS, open_world=True)

TOOL_POLICIES = MappingProxyType(
    {
        "amc_ftp_delete": _FILE_REPLACE,
        "amc_ftp_download": _FILE_REPLACE,
        "amc_ftp_download_last_log": _FILE_WRITE,
        "amc_ftp_list": _FILE_QUERY,
        "amc_ftp_mkdir": _FILE_WRITE,
        "amc_ftp_rename": _FILE_REPLACE,
        "amc_ftp_upload": _FILE_REPLACE,
        "amc_ftp_verify": _FILE_QUERY,
        "amc_analyze_bin_log": _LOG_QUERY,
        "amc_get_log_analysis_details": ToolPolicy(ToolKind.LOG_ANALYSIS, timeout_seconds=30),
    }
)
