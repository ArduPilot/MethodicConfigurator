#!/usr/bin/env python3

"""
Behavior-driven datatype tests for vehicle_components translation helpers.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import runpy
from pathlib import Path

from gettext_capture_helper import capture_gettext_calls

from ardupilot_methodic_configurator import vehicle_components


class TestVehicleComponentsTranslationHelpers:
    """BDD coverage for vehicle component translation helpers."""

    def test_translatable_strings_forward_literals_to_gettext(self, monkeypatch) -> None:
        """
        translatable_strings forwards every literal to gettext.

        GIVEN: translatable_strings simply enumerates literal strings
        WHEN: The shared gettext capture helper records inputs
        THEN: The recorder captures non-empty strings exclusively
        """
        captured_values = capture_gettext_calls(
            monkeypatch,
            vehicle_components,
            vehicle_components.translatable_strings,
        )

        assert captured_values
        assert all(isinstance(value, str) and value for value in captured_values)

    def test_translatable_descriptions_forward_literals_to_gettext(self, monkeypatch) -> None:
        """
        translatable_descriptions forwards schema literals to gettext.

        GIVEN: translatable_descriptions iterates strings from the schema definition
        WHEN: The helper intercepts gettext invocations
        THEN: The recorder receives only non-empty strings
        """
        captured_values = capture_gettext_calls(
            monkeypatch,
            vehicle_components,
            vehicle_components.translatable_descriptions,
        )

        assert captured_values
        assert all(isinstance(value, str) and value for value in captured_values)

    def test_every_schema_component_name_is_translatable(self, monkeypatch) -> None:
        """
        Every component the editor can show has a translatable name.

        GIVEN: The schema defines the components, some of which no vehicle template contains
        WHEN: The translatable strings are enumerated
        THEN: Each component name from the schema is among them
        """
        schema_file = Path(vehicle_components.__file__).with_name("vehicle_components_schema.json")
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        component_names = set(schema["properties"]["Components"]["properties"])

        captured_values = capture_gettext_calls(
            monkeypatch,
            vehicle_components,
            vehicle_components.translatable_strings,
        )

        assert component_names - set(captured_values) == set()

    def test_every_schema_specification_name_is_translatable(self, monkeypatch) -> None:
        """
        Every specification the editor can show has a translatable name.

        GIVEN: The schema defines specifications, some of which no vehicle template contains
        WHEN: The translation file generator reads them from the schema
        THEN: Each of them is among the translatable strings
        """
        schema_file = Path(vehicle_components.__file__).with_name("vehicle_components_schema.json")
        generator_file = Path(__file__).resolve().parent.parent / "update_vehicle_components_translation.py"

        names = runpy.run_path(str(generator_file))["extract_specification_names_from_schema"](str(schema_file))
        captured_values = capture_gettext_calls(monkeypatch, vehicle_components, vehicle_components.translatable_strings)

        assert "MAVLink System ID" in names
        assert not set(names) - set(captured_values)
