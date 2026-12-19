"""
Restrict MCP file operations to the active project and configured log directories.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError


@dataclass(frozen=True, slots=True)
class LocalPathPolicy:
    """Capture additional permissions for one window without broadening the selected file to its directory."""

    directories: tuple[Path, ...] = ()
    selected_file: Path | None = None

    @classmethod
    def for_window(cls, configured: Iterable[str], selected_log: str | None = None) -> "LocalPathPolicy":
        directories = []
        for item in configured:
            try:
                path = Path(item).expanduser()
                if path.is_absolute() and "\0" not in item:
                    directories.append(path.resolve())
                    continue
            except (OSError, RuntimeError, ValueError):
                pass
            logging.warning(_("Ignoring invalid mcp_allowed_log_dirs entry: %r"), item)
        return cls(
            tuple(directories),
            Path(selected_log).resolve() if selected_log is not None else None,
        )

    def resolve(self, value: str, vehicle_dir: str) -> Path:
        if "\0" in value:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Local paths cannot contain NUL characters.")
        # Resolving a Windows UNC or device path can contact a remote host.
        if value.replace("\\", "/").startswith("//"):
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Network and device paths are not allowed.")
        root = Path(vehicle_dir).resolve(strict=True)
        path = (root / value).resolve()
        if path != self.selected_file and not any(path.is_relative_to(base) for base in (root, *self.directories)):
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "The path is outside the configured directories.")
        return path
