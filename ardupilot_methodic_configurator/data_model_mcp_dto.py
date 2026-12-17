"""
Build MCP results and serialize their text and structured representations together.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum, StrEnum
from math import isfinite
from pathlib import Path
from typing import Any

from numpy import generic


class McpErrorCode(StrEnum):
    """Stable machine-readable reasons for a failed editor request."""

    NO_ACTIVE_EDITOR = "NO_ACTIVE_EDITOR"
    BUSY = "BUSY"
    FC_NOT_CONNECTED = "FC_NOT_CONNECTED"
    MAVFTP_NOT_SUPPORTED = "MAVFTP_NOT_SUPPORTED"
    INVALID_VALUE = "INVALID_VALUE"
    USER_DECLINED = "USER_DECLINED"
    PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    REMOTE_ERROR = "REMOTE_ERROR"
    LOG_MISMATCH = "LOG_MISMATCH"
    LOG_ANALYSIS_FAILED = "LOG_ANALYSIS_FAILED"
    TIMEOUT = "TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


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


_MAX_REPORT_BYTES = 500_000


@dataclass(frozen=True, slots=True)
class WireResult:
    """A detached JSON payload and the matching MCP text content."""

    data: dict[str, Any]
    text: str

    @property
    def is_error(self) -> bool:
        return not self.data["ok"]

    @classmethod
    def _encode(cls, data: dict[str, Any]) -> "WireResult":
        # ASCII escaping makes the string length equal to its UTF-8 byte length.
        return cls(data, json.dumps(data, allow_nan=False, ensure_ascii=True))

    @classmethod
    def success(cls, **payload: object) -> "WireResult":
        return cls._encode(to_jsonable({**payload, "ok": True}))

    @classmethod
    def failure(
        cls, code: McpErrorCode, message: str, *, details: Mapping[str, object] | None = None, **payload: object
    ) -> "WireResult":
        return cls._encode(to_jsonable({**payload, "ok": False, "code": code, "message": message, "details": details or {}}))

    @classmethod
    def log_report(cls, report: dict[str, Any], *, detail: str, check_request: Callable[[], None]) -> "WireResult":
        """Limit only log reports, leaving the cached analysis intact for detail requests."""
        data = to_jsonable({**report, "ok": True, "truncated": False})
        if detail == "summary":
            for entry in data["analysis"]:
                if len(entry["outcomes"]) > 20:
                    del entry["outcomes"][20:]
                    data["truncated"] = True
        result = cls._encode(data)
        if len(result.text) <= _MAX_REPORT_BYTES:
            return result

        data["truncated"] = True
        data.pop("hardware", None)
        data.pop("related_parameter_values", None)
        for entry in data["analysis"]:
            del entry["outcomes"][5:]
        del data["suggested_parameter_changes"][100:]
        while True:
            check_request()
            result = cls._encode(data)
            if len(result.text) <= _MAX_REPORT_BYTES:
                return result
            sections = [v for v in data.values() if isinstance(v, list) and v]
            if not sections:
                return cls._encode({"ok": True, "log": data["log"], "truncated": True})
            largest = max(sections, key=lambda section: len(json.dumps(section)))
            del largest[len(largest) // 2 :]
