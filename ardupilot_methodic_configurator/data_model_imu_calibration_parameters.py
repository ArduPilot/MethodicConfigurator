"""
ArduPilot parameter names and temperature span rules for IMU temperature calibration.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass
from typing import Literal

ImuSensor = Literal["ACC", "GYR"]
AXES = ("X", "Y", "Z")
MIN_TEMPERATURE_SPAN = 10.0


@dataclass(frozen=True)
class ImuCalibrationParameters:
    """Names used by ArduPilot for a one-based IMU instance."""

    instance: int

    @property
    def _auxiliary(self) -> bool:
        return self.instance > 3

    @property
    def _legacy_suffix(self) -> str:
        return "" if self.instance == 1 else str(self.instance)

    def tcal(self, field: str) -> str:
        """Return the temperature correction parameter for a field in the TCAL group."""
        stem = f"INS{self.instance}_TCAL" if self._auxiliary else f"INS_TCAL{self.instance}"
        return f"{stem}_{field}"

    def calibration_temperature(self, sensor: ImuSensor) -> str:
        """Return the temperature at which the sensor offsets were calibrated."""
        if self._auxiliary:
            return f"INS{self.instance}_{sensor}_CALTEMP"
        return f"INS_{sensor}{self.instance}_CALTEMP"

    def offset(self, sensor: ImuSensor, axis: str) -> str:
        """Return the ArduPilot sensor offset parameter for an axis."""
        if self._auxiliary:
            return f"INS{self.instance}_{sensor}OFFS_{axis}"
        return f"INS_{sensor}{self._legacy_suffix}OFFS_{axis}"

    def accel_scale(self, axis: str) -> str:
        """Return the accelerometer scale parameter for an axis."""
        if self._auxiliary:
            return f"INS{self.instance}_ACCSCAL_{axis}"
        return f"INS_ACC{self._legacy_suffix}SCAL_{axis}"

    def device_id(self, sensor: ImuSensor) -> str:
        """Return the sensor identification parameter."""
        if self._auxiliary:
            return f"INS{self.instance}_{sensor}_ID"
        return f"INS_{sensor}{self._legacy_suffix}_ID"

    @property
    def use(self) -> str:
        """Return the IMU enable parameter name."""
        return f"INS{self.instance}_USE" if self._auxiliary else f"INS_USE{self._legacy_suffix}"

    def position(self, axis: str) -> str:
        """Return the position offset parameter for an axis."""
        stem = f"INS{self.instance}_POS" if self._auxiliary else f"INS_POS{self.instance}"
        return f"{stem}_{axis}"


IMU_CALIBRATION_PARAMETERS = tuple(ImuCalibrationParameters(instance) for instance in range(1, 6))


def temperature_span_below_minimum(span: float, *, tolerance: float = 0.0) -> bool:
    """Check a span against the firmware minimum, with optional readback tolerance."""
    return span < MIN_TEMPERATURE_SPAN - tolerance
