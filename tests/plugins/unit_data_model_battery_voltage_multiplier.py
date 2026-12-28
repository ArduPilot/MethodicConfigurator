#!/usr/bin/env python3

"""
Unit tests for the battery monitor plugin's voltage multiplier calculation and voltage formatting.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from math import inf, nan

import pytest

from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import calculate_voltage_multiplier, format_voltage


class TestVoltageMultiplierCalculation:
    """The corrected multiplier scales the old one by measured over reported voltage."""

    def test_user_gets_multiplier_that_makes_reported_voltage_match_multimeter(self) -> None:
        """
        A low reading raises the multiplier in proportion.

        GIVEN: The FC reports 12.0 V with a multiplier of 10.1
        WHEN: The multimeter shows 12.6 V
        THEN: The new multiplier is 10.1 * 12.6 / 12.0
        """
        assert calculate_voltage_multiplier(10.1, 12.0, 12.6) == pytest.approx(10.605)

    def test_high_reading_lowers_multiplier_and_result_is_rounded(self) -> None:
        """
        A high reading lowers the multiplier, rounded to four decimals.

        GIVEN: The FC reports 16.9 V with a multiplier of 11.0
        WHEN: The multimeter shows 16.8 V
        THEN: The multiplier drops and has at most four decimals
        """
        result = calculate_voltage_multiplier(11.0, 16.9, 16.8)
        assert result < 11.0
        assert result == round(11.0 * 16.8 / 16.9, 4)

    @pytest.mark.parametrize("measured", [0.0, -12.0, nan, inf])
    def test_invalid_measured_voltage_is_refused(self, measured: float) -> None:
        """
        A non-positive or non-finite measurement cannot calibrate.

        GIVEN: A valid reading and multiplier
        WHEN: The measured voltage is zero, negative or not finite
        THEN: A ValueError asks for a positive voltage
        """
        with pytest.raises(ValueError, match="positive"):
            calculate_voltage_multiplier(10.1, 12.0, measured)

    @pytest.mark.parametrize("reported", [0.0, 0.3, -1.0, nan])
    def test_zero_or_near_zero_reported_voltage_is_refused(self, reported: float) -> None:
        """
        A near-zero reading would produce a huge multiplier.

        GIVEN: The FC reports a voltage near zero, or none
        WHEN: The multiplier is calculated
        THEN: A ValueError explains the reading is too low
        """
        with pytest.raises(ValueError, match="too low"):
            calculate_voltage_multiplier(10.1, reported, 12.6)

    @pytest.mark.parametrize("multiplier", [0.0, -10.1, nan])
    def test_invalid_current_multiplier_is_refused(self, multiplier: float) -> None:
        """
        A multiplier that is not positive cannot be scaled.

        GIVEN: The FC holds a zero, negative or NaN multiplier
        WHEN: The multiplier is calculated
        THEN: A ValueError is raised
        """
        with pytest.raises(ValueError, match="multiplier"):
            calculate_voltage_multiplier(multiplier, 12.0, 12.6)

    def test_multiplier_that_rounds_to_zero_is_refused(self) -> None:
        """
        An absurdly small measurement would stage a multiplier of zero.

        GIVEN: The FC reports 12.0 V with a multiplier of 10.1
        WHEN: The multimeter value is a tiny fraction of a volt
        THEN: A ValueError is raised instead of returning 0
        """
        with pytest.raises(ValueError, match="rounds to zero"):
            calculate_voltage_multiplier(10.1, 12.0, 0.000001)

    def test_multiplier_too_large_for_a_float32_parameter_is_refused(self) -> None:
        """
        An absurdly large measurement would stage a multiplier PARAM_SET cannot send.

        GIVEN: The FC reports 12.0 V with a multiplier of 10.1
        WHEN: The multimeter value is 1e40 V
        THEN: A ValueError is raised instead of returning a value above the float32 range
        """
        with pytest.raises(ValueError, match="too large"):
            calculate_voltage_multiplier(10.1, 12.0, 1e40)

    @pytest.mark.parametrize(("voltage", "text"), [(12.0, "12"), (12.3, "12.3"), (12.3456, "12.346"), (8.05, "8.05")])
    def test_voltages_are_shown_with_millivolt_resolution(self, voltage: float, text: str) -> None:
        """
        Voltages are not rounded to centivolts.

        GIVEN: A voltage with up to millivolt resolution
        WHEN: It is formatted for the dialog or the change reason
        THEN: Millivolts are kept and trailing zeros dropped
        """
        assert format_voltage(voltage) == text
