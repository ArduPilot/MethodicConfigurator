"""
Dispatch the headless MCP proxy before importing the GUI.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import sys


def run_stdio_proxy_if_requested() -> bool:
    """Run the stdio proxy when its startup flag is present."""
    if "--mcp-stdio-proxy" not in sys.argv[1:]:
        return False
    from ardupilot_methodic_configurator.backend_mcp_stdio_proxy import main as proxy_main  # pylint: disable=import-outside-toplevel  # noqa: PLC0415

    proxy_main([arg for arg in sys.argv[1:] if arg != "--mcp-stdio-proxy"])
    return True
