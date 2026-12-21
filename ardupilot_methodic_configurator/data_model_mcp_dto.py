"""
Build MCP results and serialize their text and structured representations together.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum, StrEnum
from math import isfinite
from pathlib import Path
from typing import Any

from numpy import generic


class McpErrorCode(StrEnum):
    """Stable machine-readable reasons for a failed editor request."""

    NO_ACTIVE_EDITOR = "NO_ACTIVE_EDITOR"
    EDITOR_CHANGED = "EDITOR_CHANGED"
    STEP_CHANGED = "STEP_CHANGED"
    BUSY = "BUSY"
    FC_NOT_CONNECTED = "FC_NOT_CONNECTED"
    MAVFTP_NOT_SUPPORTED = "MAVFTP_NOT_SUPPORTED"
    PARAMETER_NOT_FOUND = "PARAMETER_NOT_FOUND"
    PARAMETER_NOT_IN_STEP = "PARAMETER_NOT_IN_STEP"
    PARAMETER_ALREADY_IN_STEP = "PARAMETER_ALREADY_IN_STEP"
    PARAMETER_NOT_EDITABLE = "PARAMETER_NOT_EDITABLE"
    PARAMETER_READONLY = "PARAMETER_READONLY"
    INVALID_VALUE = "INVALID_VALUE"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    USER_DECLINED = "USER_DECLINED"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    REMOTE_ERROR = "REMOTE_ERROR"
    LOG_MISMATCH = "LOG_MISMATCH"
    LOG_ANALYSIS_FAILED = "LOG_ANALYSIS_FAILED"
    TIMEOUT = "TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    STEP_NOT_FOUND = "STEP_NOT_FOUND"
    AT_LAST_STEP = "AT_LAST_STEP"
    COMPONENT_PATH_NOT_FOUND = "COMPONENT_PATH_NOT_FOUND"


class McpRequestError(ValueError):
    """Report a stable error code alongside a human-readable explanation."""

    def __init__(self, code: McpErrorCode, message: str, **details: object) -> None:
        super().__init__(message)
        self.code = code
        self.result = WireResult.failure(code, message, details=details)


def to_jsonable(value: object) -> Any:  # noqa: ANN401 - recursive heterogeneous wire data
    """Copy tool output into strict JSON values before crossing threads."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, generic):
        return to_jsonable(value.item())
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set)):
        return [to_jsonable(item) for item in value]
    return None if isinstance(value, float) and not isfinite(value) else value


@dataclass(frozen=True, slots=True)
class WireResult:
    """A detached JSON payload and the matching MCP text content."""

    data: dict[str, Any]
    text: str

    @property
    def is_error(self) -> bool:
        return not self.data["ok"]

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "WireResult":
        # ASCII escaping makes the string length equal to its UTF-8 byte length.
        return cls(data, json.dumps(data, allow_nan=False, ensure_ascii=True))

    @classmethod
    def success(cls, **payload: object) -> "WireResult":
        return cls.from_jsonable(to_jsonable({**payload, "ok": True}))

    @classmethod
    def failure(
        cls, code: McpErrorCode, message: str, *, details: Mapping[str, object] | None = None, **payload: object
    ) -> "WireResult":
        return cls.from_jsonable(
            to_jsonable({**payload, "ok": False, "code": code, "message": message, "details": details or {}})
        )

    @classmethod
    def from_exception(cls, tool_name: str, error: Exception) -> "WireResult":
        """Preserve expected tool errors and keep unexpected exception details in the local log."""
        if isinstance(error, McpRequestError):
            return error.result
        logging.error("MCP tool failed: %s", tool_name, exc_info=error)
        return cls.failure(McpErrorCode.INTERNAL_ERROR, "AMC could not complete this operation.")
