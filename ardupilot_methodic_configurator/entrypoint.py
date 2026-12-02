# PYTHON_ARGCOMPLETE_OK
"""
Choose the interactive GUI or the headless MCP proxy at startup.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from ardupilot_methodic_configurator.stdio_proxy_entrypoint import run_stdio_proxy_if_requested


def main() -> None:
    if not run_stdio_proxy_if_requested():
        from ardupilot_methodic_configurator.__main__ import main as gui_main  # pylint: disable=import-outside-toplevel  # noqa: PLC0415

        gui_main()
