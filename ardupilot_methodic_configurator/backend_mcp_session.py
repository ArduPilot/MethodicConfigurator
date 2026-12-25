"""
Manage per-port credentials shared by the MCP server and its local proxy.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings

DEFAULT_MCP_PORT = 8735


def configured_port() -> int:
    """Use the same configured default in the server and its stdio proxy."""
    value = ProgramSettings.get_setting("mcp_server_port")
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 65535 else DEFAULT_MCP_PORT


def token_path(port: int) -> Path:
    """Locate the credential for the actual bound port, including ephemeral listeners."""
    return ProgramSettings.user_config_directory() / f"mcp_token_{port}"


def read_token(port: int) -> str:
    """Read the active session on each connection so restarts rotate credentials."""
    return token_path(port).read_text(encoding="ascii").strip()


@dataclass(frozen=True, slots=True)
class SessionToken:
    """A listener owns only the credential it published."""

    path: Path
    value: str = field(repr=False)

    @classmethod
    def issue(cls, port: int) -> "SessionToken":
        credential = cls(token_path(port), secrets.token_urlsafe(32))
        # Close before replacing on Windows. The temporary file is private on POSIX.
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", encoding="ascii", dir=credential.path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(credential.value)
            temporary.replace(credential.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return credential

    def remove(self) -> None:
        """Leave a newer listener's credential intact if this port has been reused."""
        try:
            if self.path.read_bytes() == self.value.encode("ascii"):
                self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logging.exception("Cannot remove the MCP session token file.")
