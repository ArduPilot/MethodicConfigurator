#!/usr/bin/env python3
"""
Check that ArduPlane template steps do not overwrite serial ports chosen in the component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import re
from pathlib import Path

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator"
PLANE_TEMPLATES_DIR = PACKAGE_DIR / "vehicle_templates" / "ArduPlane"
STEPS_FILE = PACKAGE_DIR / "configuration_steps_ArduPlane.json"

SERIAL_PORT_PARAM = re.compile(r"^SERIAL[1-8]_(PROTOCOL|BAUD)$")

# Step files that still hard-code a serial port without deriving it from the component editor.
# Each entry needs a reason; remove it once the step derives the port from a component.
KNOWN_HARD_CODED_SERIAL_STEPS: dict[tuple[str, str], str] = {
    ("normal_plane", "62_range_finder.param"): "example vehicle with a serial rangefinder on SERIAL1, "
    "which has no component to derive it from",
}

PLANE_TEMPLATES = sorted(d.name for d in PLANE_TEMPLATES_DIR.iterdir() if (d / "vehicle_components.json").is_file())


def _serial_port_params(param_file: Path) -> set[str]:
    """Return the SERIALn_PROTOCOL / SERIALn_BAUD names a parameter file sets."""
    names = set()
    for line in param_file.read_text(encoding="utf-8").splitlines():
        name = line.split(",", maxsplit=1)[0].strip()
        if SERIAL_PORT_PARAM.match(name):
            names.add(name)
    return names


def _steps_deriving_serial_ports() -> set[str]:
    """Return the configuration steps whose derived parameters set serial protocols from components."""
    steps = json.loads(STEPS_FILE.read_text(encoding="utf-8"))["steps"]
    return {
        name
        for name, step in steps.items()
        if any(SERIAL_PORT_PARAM.match(param) for param in step.get("derived_parameters", {}))
    }


def _step_files(template: str) -> list[Path]:
    """Return the uploadable step files of a template (00_default.param only holds firmware defaults)."""
    return sorted(f for f in (PLANE_TEMPLATES_DIR / template).glob("*.param") if f.name != "00_default.param")


@pytest.mark.parametrize("template", PLANE_TEMPLATES)
def test_only_component_derived_steps_set_serial_ports(template: str) -> None:
    """
    Serial ports are set only by steps that derive them from the component editor.

    GIVEN: An ArduPlane vehicle template and the configuration steps that derive serial protocols from components
    WHEN: The serial port parameters of every uploadable step file are inspected
    THEN: Only steps that derive serial ports, or documented known exceptions, set SERIALn_PROTOCOL or SERIALn_BAUD
    """
    deriving_steps = _steps_deriving_serial_ports()

    offenders = {
        f.name: sorted(params)
        for f in _step_files(template)
        if (params := _serial_port_params(f))
        and f.name not in deriving_steps
        and (template, f.name) not in KNOWN_HARD_CODED_SERIAL_STEPS
    }

    assert not offenders, (
        f"{template}: these steps overwrite serial ports that the component editor assigns "
        f"(SERIALn_PROTOCOL is derived only in {sorted(deriving_steps)}): {offenders}"
    )


@pytest.mark.parametrize(("template", "step_file"), sorted(KNOWN_HARD_CODED_SERIAL_STEPS))
def test_known_hard_coded_serial_steps_are_still_needed(template: str, step_file: str) -> None:
    """
    Every documented exception still applies, so the list cannot hide new problems.

    GIVEN: A step file listed as a known hard-coded serial exception
    WHEN: Its serial port parameters are inspected
    THEN: It still sets at least one serial port parameter, otherwise the exception must be removed
    """
    assert _serial_port_params(PLANE_TEMPLATES_DIR / template / step_file), (
        f"{template}/{step_file} no longer sets serial ports; remove it from KNOWN_HARD_CODED_SERIAL_STEPS"
    )


def test_empty_plane_rangefinder_step_leaves_serial1_alone() -> None:
    """
    The generic Plane template's rangefinder step does not reassign SERIAL1.

    GIVEN: The empty_4.7.x template, whose rangefinder is disabled and whose telemetry port is chosen at step 07
    WHEN: The rangefinder step file is read
    THEN: It sets no serial port parameters
    """
    step = PLANE_TEMPLATES_DIR / "empty_4.7.x" / "62_range_finder.param"
    lines = dict(line.split(",", maxsplit=1) for line in step.read_text(encoding="utf-8").splitlines() if line)

    assert lines["RNGFND1_TYPE"].strip() == "0"
    assert not _serial_port_params(step)


def test_empty_plane_compounded_steps_do_not_set_serial1_baud() -> None:
    """
    Compounding the generic Plane template leaves the SERIAL1 baud rate to the user.

    GIVEN: The empty_4.7.x template, where no step chooses a SERIAL1 baud rate on purpose
    WHEN: All of its step files are compounded in order, as AMC does when it opens the template
    THEN: SERIAL1_BAUD is not set by any step, so a baud rate the user chose is not reset later
    """
    # Loading a template this way is shared with test_vehicle_template_param_files.py
    # pylint: disable=duplicate-code
    filesystem = LocalFilesystem(
        str(PLANE_TEMPLATES_DIR / "empty_4.7.x"),
        "ArduPlane",
        "4.7.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.file_parameters = filesystem.read_params_from_files()

    compounded, _first_step = filesystem.compound_params()
    # pylint: enable=duplicate-code

    assert "SERIAL1_BAUD" not in compounded


@pytest.mark.parametrize("template", ["empty_4.7.x", "normal_plane"])
def test_generic_plane_gnss_step_does_not_assign_serial_protocol(template: str) -> None:
    """
    GIVEN a generic Plane template, WHEN Step 18 is read, THEN no serial protocol is assigned.

    Detect unwanted regeneration of fixed UART settings independently of the derived step rules.
    """
    step = PLANE_TEMPLATES_DIR / template / "18_gnss.param"
    names = [line.split(",", maxsplit=1)[0].strip() for line in step.read_text(encoding="utf-8").splitlines()]
    assert not any(re.fullmatch(r"SERIAL\d+_PROTOCOL", name) for name in names)
