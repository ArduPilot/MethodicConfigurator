"""
Verify packaged AMC's HTTP listener and stdio proxy without a running GUI.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# ruff: noqa: INP001 - standalone packaging check

import json
import subprocess
import sys


def main() -> None:
    app = sys.argv[1]
    subprocess.run([app, "--validate-mcp"], check=True, timeout=60)  # noqa: S603 - CI supplies the packaged executable.
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke-test", "version": "1"}},
    }
    result = subprocess.run(  # noqa: S603 - CI supplies the packaged executable under test.
        [app, "--mcp-stdio-proxy", "--mcp-port", "1"],
        input=json.dumps(request) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    reply = json.loads(result.stdout)
    error = reply.get("error", {})
    failure = error.get("data", {}).get("amcProxy")
    if reply.get("id") != 1 or error.get("code") != -32000 or failure not in {"CREDENTIAL_UNAVAILABLE", "UNAVAILABLE"}:
        message = f"Unexpected offline proxy response: {reply!r}"
        raise SystemExit(message)


if __name__ == "__main__":
    main()
