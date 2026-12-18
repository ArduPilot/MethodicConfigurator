#!/usr/bin/env python3

"""
Downloads the licenses of the direct and indirect dependencies of the project.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import logging
import os
from pathlib import Path

import httpx2

os.chdir(Path(__file__).parent)

# List of direct dependencies and their license URLs
direct_dependencies = [
    {"name": "uvicorn", "license_url": "https://raw.githubusercontent.com/Kludex/uvicorn/main/LICENSE.md"},
    {"name": "mcp", "license_url": "https://raw.githubusercontent.com/modelcontextprotocol/python-sdk/main/LICENSE"},
    # {"name": "tkinter", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "argparse", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "logging", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "typing", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "json", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "os", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "re", "license_url": "https://docs.python.org/3/license.html"},
    # {"name": "webbrowser", "license_url": "https://docs.python.org/3/license.html"},
    {
        "name": "argcomplete",
        "license_url": "https://raw.githubusercontent.com/kislyuk/argcomplete/refs/heads/main/LICENSE.rst",
    },
    {
        "name": "ArduPilot tempcal_IMU.py",
        "license_url": "https://raw.githubusercontent.com/ArduPilot/ardupilot/master/COPYING.txt",
    },
    {"name": "Scrollable_TK_frame", "license_url": "https://mozilla.org/MPL/2.0/"},
    {"name": "Python_Tkinter_ComboBox", "license_url": "https://mozilla.org/MPL/2.0/"},
    {"name": "defusedxml", "license_url": "https://raw.githubusercontent.com/tiran/defusedxml/main/LICENSE"},
    {"name": "Jinja2", "license_url": "https://raw.githubusercontent.com/pallets/jinja/main/LICENSE.txt"},
    {"name": "httpx2", "license_url": "https://raw.githubusercontent.com/pydantic/httpx2/main/LICENSE.md"},
    {
        "name": "jsonschema",
        "license_url": "https://raw.githubusercontent.com/python-jsonschema/jsonschema/refs/heads/main/COPYING",
    },
    {"name": "matplotlib", "license_url": "https://raw.githubusercontent.com/matplotlib/matplotlib/main/LICENSE/LICENSE"},
    {"name": "mutmut", "license_url": "https://raw.githubusercontent.com/boxed/mutmut/3.8.0/LICENSE"},
    {"name": "numpy", "license_url": "https://raw.githubusercontent.com/numpy/numpy/main/LICENSE.txt"},
    {"name": "packaging", "license_url": "https://raw.githubusercontent.com/pypa/packaging/26.4/LICENSE.BSD"},
    {"name": "pillow", "license_url": "https://raw.githubusercontent.com/python-pillow/Pillow/main/LICENSE"},
    {"name": "platformdirs", "license_url": "https://raw.githubusercontent.com/platformdirs/platformdirs/main/LICENSE"},
    {"name": "pymavlink", "license_url": "https://raw.githubusercontent.com/ArduPilot/pymavlink/master/COPYING"},
    {"name": "pyserial", "license_url": "https://raw.githubusercontent.com/pyserial/pyserial/master/LICENSE.txt"},
    {"name": "setuptools", "license_url": "https://raw.githubusercontent.com/pypa/setuptools/main/LICENSE"},
    {
        "name": "argparse_check_range",
        "license_url": "http://www.apache.org/licenses/LICENSE-2.0",
    },
    {"name": "screeninfo", "license_url": "https://raw.githubusercontent.com/rr-/screeninfo/master/LICENSE.md"},
    {"name": "selenium", "license_url": "https://raw.githubusercontent.com/SeleniumHQ/selenium/trunk/LICENSE"},
    {"name": "simpleeval", "license_url": "https://raw.githubusercontent.com/danthedeckie/simpleeval/main/LICENCE"},
    {
        "name": "skybrush-log-analyzer",
        "license_url": "https://raw.githubusercontent.com/skybrush-io/skybrush-log-analyzer-cli/main/LICENSE",
    },
]


# List of indirect dependencies and their license URLs
indirect_dependencies = [
    {"name": "click", "license_url": "https://raw.githubusercontent.com/pallets/click/main/LICENSE.txt"},
    {"name": "pycparser", "license_url": "https://raw.githubusercontent.com/eliben/pycparser/main/LICENSE"},
    {"name": "cffi", "license_url": "https://raw.githubusercontent.com/python-cffi/cffi/main/LICENSE"},
    {"name": "cryptography", "license_url": "https://raw.githubusercontent.com/pyca/cryptography/main/LICENSE.BSD"},
    {"name": "cryptography", "license_url": "https://raw.githubusercontent.com/pyca/cryptography/main/LICENSE.APACHE"},
    {"name": "cryptography", "license_url": "https://raw.githubusercontent.com/pyca/cryptography/main/LICENSE"},
    {"name": "pywin32", "license_url": "https://raw.githubusercontent.com/mhammond/pywin32/b312/win32/License.txt"},
    {"name": "pyjwt", "license_url": "https://raw.githubusercontent.com/jpadilla/pyjwt/master/LICENSE"},
    {
        "name": "opentelemetry-api",
        "license_url": "https://raw.githubusercontent.com/open-telemetry/opentelemetry-python/main/LICENSE",
    },
    {
        "name": "python-multipart",
        "license_url": "https://raw.githubusercontent.com/Kludex/python-multipart/master/LICENSE.txt",
    },
    {"name": "sse-starlette", "license_url": "https://raw.githubusercontent.com/sysid/sse-starlette/main/LICENSE"},
    {"name": "starlette", "license_url": "https://raw.githubusercontent.com/Kludex/starlette/main/LICENSE.md"},
    {"name": "mcp-types", "license_url": "https://raw.githubusercontent.com/modelcontextprotocol/python-sdk/main/LICENSE"},
    {"name": "anyio", "license_url": "https://raw.githubusercontent.com/agronholm/anyio/master/LICENSE"},
    {"name": "certifi", "license_url": "https://raw.githubusercontent.com/certifi/python-certifi/master/LICENSE"},
    {"name": "h11", "license_url": "https://raw.githubusercontent.com/python-hyper/h11/master/LICENSE.txt"},
    {"name": "httpcore2", "license_url": "https://raw.githubusercontent.com/pydantic/httpx2/main/src/httpcore2/LICENSE.md"},
    {"name": "socksio", "license_url": "https://raw.githubusercontent.com/sethmlarson/socksio/master/LICENSE"},
    {"name": "truststore", "license_url": "https://raw.githubusercontent.com/sethmlarson/truststore/main/LICENSE"},
    {"name": "future", "license_url": "https://raw.githubusercontent.com/PythonCharmers/python-future/master/LICENSE.txt"},
    {"name": "urllib3", "license_url": "https://raw.githubusercontent.com/urllib3/urllib3/main/LICENSE.txt"},
    {"name": "MarkupSafe", "license_url": "https://raw.githubusercontent.com/pallets/markupsafe/main/LICENSE.txt"},
    {"name": "lxml", "license_url": "https://raw.githubusercontent.com/lxml/lxml/master/LICENSE.txt"},
    {"name": "idna", "license_url": "https://raw.githubusercontent.com/kjd/idna/master/LICENSE.md"},
    {"name": "typer", "license_url": "https://raw.githubusercontent.com/fastapi/typer/master/LICENSE"},
    {"name": "annotated-doc", "license_url": "https://raw.githubusercontent.com/fastapi/annotated-doc/main/LICENSE"},
    {"name": "rich", "license_url": "https://raw.githubusercontent.com/Textualize/rich/master/LICENSE"},
    {
        "name": "markdown-it-py",
        "license_url": "https://raw.githubusercontent.com/executablebooks/markdown-it-py/master/LICENSE",
    },
    {"name": "mdurl", "license_url": "https://raw.githubusercontent.com/executablebooks/mdurl/master/LICENSE"},
    {"name": "pygments", "license_url": "https://raw.githubusercontent.com/pygments/pygments/master/LICENSE"},
    {"name": "shellingham", "license_url": "https://raw.githubusercontent.com/sarugaku/shellingham/master/LICENSE"},
    {
        "name": "typing_extensions",
        "license_url": "https://raw.githubusercontent.com/python/typing_extensions/main/LICENSE",
    },
    {"name": "colorama", "license_url": "https://raw.githubusercontent.com/tartley/colorama/master/LICENSE.txt"},
    {"name": "pydantic", "license_url": "https://raw.githubusercontent.com/pydantic/pydantic/main/LICENSE"},
    {
        "name": "pydantic-core",
        "license_url": "https://raw.githubusercontent.com/pydantic/pydantic/main/pydantic-core/LICENSE",
    },
    {
        "name": "annotated-types",
        "license_url": "https://raw.githubusercontent.com/annotated-types/annotated-types/main/LICENSE",
    },
    {
        "name": "typing-inspection",
        "license_url": "https://raw.githubusercontent.com/pydantic/typing-inspection/main/LICENSE",
    },
    {"name": "Inno_Setup", "license_url": "https://jrsoftware.org/files/is/license.txt"},
]


def download_license(package_name: str, license_url: str) -> None:
    try:
        response = httpx2.get(license_url, timeout=10, follow_redirects=True)
        response.raise_for_status()  # Raise an exception if the request failed
        # Use a fixed filename for the Mozilla Public License version 2.0
        if package_name in {"Scrollable_TK_frame", "Python_Tkinter_ComboBox"}:
            filename = f"{package_name}-Mozilla_Public_License_version_2.0.html"
        else:
            filename = f"{package_name}-{license_url.rsplit('/', 1)[-1]}"
        with open(filename, "wb") as f:
            f.write(response.content)
        msg = f"Downloaded {filename}"
        logging.info(msg)
    except httpx2.HTTPError as e:
        msg = f"Failed to download {package_name} license: {e}"
        logging.error(msg)


logging.basicConfig(level="INFO", format="%(asctime)s - %(levelname)s - %(message)s")

# Download each package's license
for package in direct_dependencies + indirect_dependencies:
    download_license(package["name"].replace(" ", "_"), package["license_url"])
