"""
Restrict MCP file operations to the active project and configured log directories.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from pathlib import Path

from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError


def allowed_local_path(value: str, vehicle_dir: str, allowed_dirs: list[str]) -> Path:
    # Resolving a Windows UNC or device path can contact a remote host.
    if value.replace("\\", "/").startswith("//"):
        raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Network and device paths are not allowed.")
    root = Path(vehicle_dir).resolve(strict=True)
    path = (root / value).resolve()
    roots = [root, *(Path(item).expanduser().resolve() for item in allowed_dirs if Path(item).expanduser().is_absolute())]
    if not any(path.is_relative_to(base) for base in roots):
        raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "The path is outside the configured directories.")
    return path
