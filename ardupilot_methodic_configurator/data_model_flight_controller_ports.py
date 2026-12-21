"""
Flight controller connection names shared by hardware models.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

ANALOG_PORTS: tuple[str, ...] = ("Analog",)
SERIAL_PORTS: tuple[str, ...] = ("SERIAL1", "SERIAL2", "SERIAL3", "SERIAL4", "SERIAL5", "SERIAL6", "SERIAL7", "SERIAL8")
CAN_PORTS: tuple[str, ...] = ("CAN1", "CAN2")
I2C_PORTS: tuple[str, ...] = ("I2C1", "I2C2", "I2C3", "I2C4")
PWM_IN_PORTS: tuple[str, ...] = ("PWM",)
OTHER_PORTS: tuple[str, ...] = ("other",)
