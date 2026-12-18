#!/usr/bin/env python3

"""
Unit tests for how the battery monitor plugin is wired into the configuration steps.

These tests cover the model the plugin factory creates and the battery monitor steps' BATT_VOLT_MULT rules.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.plugins.frontend_tkinter_battery_monitor import _create_battery_monitor_model
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "ardupilot_methodic_configurator"


class TestPluginWiring:
    """Every vehicle's battery monitor step can stage the multiplier."""

    def test_plugin_model_receives_parameter_editor(self) -> None:
        """
        Plugin model receives parameter editor.

        GIVEN: The plugin factory context
        WHEN: The battery monitor model is created
        THEN: It holds the parameter editor needed to stage the multiplier.
        """
        editor = MagicMock()
        context = PluginModelContext(MagicMock(spec=FlightController), MagicMock(), editor)
        assert _create_battery_monitor_model(context).parameter_editor is editor

    @pytest.mark.parametrize("vehicle", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
    def test_battery_monitor_step_adds_voltage_multiplier_for_analog_monitors(self, vehicle: str) -> None:
        """
        Battery monitor step adds voltage multiplier for analog monitors.

        GIVEN: A vehicle's configuration steps
        WHEN: The battery monitor plugin's step is found
        THEN: It adds BATT_VOLT_MULT to the table for analog monitors.
        """
        steps = json.loads((PACKAGE_DIR / f"configuration_steps_{vehicle}.json").read_text(encoding="utf-8"))["steps"]
        plugin_steps = [step for step in steps.values() if step.get("plugin", {}).get("name") == "battery_monitor"]
        assert len(plugin_steps) == 1
        assert "BATT_VOLT_MULT" in plugin_steps[0]["add_parameters"]

    @pytest.mark.parametrize("vehicle", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
    @pytest.mark.parametrize(
        ("connection", "kept"),
        [
            ({"Type": "Analog", "Protocol": "Analog Voltage and Current"}, True),
            ({"Type": "I2C2", "Protocol": "AD7091R5"}, True),
            ({"Type": "I2C2", "Protocol": "INA2XX"}, False),
        ],
    )
    def test_voltage_multiplier_row_follows_monitors_that_use_it(
        self, vehicle: str, connection: dict[str, str], kept: bool
    ) -> None:
        """
        AD7091R5 monitors scale their voltage with BATT_VOLT_MULT just like analog ones.

        Delete rules apply to their own step's file, so only the battery monitor plugin step's rules decide whether its file
        keeps the row; later steps delete it from their own files.

        GIVEN: A battery monitor connection in the component editor
        WHEN: The battery monitor step's BATT_VOLT_MULT rules are evaluated as the application evaluates them
        THEN: Analog and AD7091R5 monitors get the row and the step does not delete it; other monitors lose it
        """
        steps = json.loads((PACKAGE_DIR / f"configuration_steps_{vehicle}.json").read_text(encoding="utf-8"))["steps"]
        names = {"vehicle_components": {"Battery Monitor": {"FC Connection": connection}}}
        (step,) = [step for step in steps.values() if step.get("plugin", {}).get("name") == "battery_monitor"]

        def rule_passes(section: str) -> bool | None:
            # A missing rule is None; a rule without an "if" always passes
            rule = step.get(section, {}).get("BATT_VOLT_MULT")
            return None if rule is None else ConfigurationSteps._condition_passes(rule, names)  # pylint: disable=protected-access

        assert rule_passes("add_parameters") is kept
        assert rule_passes("delete_parameters") is (not kept)
