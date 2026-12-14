#!/usr/bin/env python3

"""
Regression tests for generic ArduPlane ESC telemetry serial defaults.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

from pathlib import Path

import pytest

from ardupilot_methodic_configurator.data_model_par_dict import ParDict


@pytest.mark.parametrize(
    ("template", "expected"),
    [("empty_4.7.x", {}), ("normal_plane", {"Q_M_PWM_TYPE": 0, "SERVO_BLH_TRATE": 10})],
)
def test_generic_esc_template_retains_only_nonserial_settings(template: str, expected: dict[str, int]) -> None:
    """GIVEN a generic Plane template, WHEN reading Step 08, THEN only its ESC settings remain."""
    directory = Path(__file__).resolve().parents[1] / "ardupilot_methodic_configurator" / "vehicle_templates" / "ArduPlane"
    parameters = ParDict.from_file(str(directory / template / "08_esc_telemetry.param"))
    assert {name: parameter.value for name, parameter in parameters.items()} == expected
