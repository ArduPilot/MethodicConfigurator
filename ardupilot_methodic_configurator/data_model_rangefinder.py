"""
Rangefinder type, connection, and firmware naming rules.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Mapping
from logging import info as logging_info
from typing import Any, cast

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_flight_controller_ports import (
    ANALOG_PORTS,
    CAN_PORTS,
    I2C_PORTS,
    OTHER_PORTS,
    PWM_IN_PORTS,
    SERIAL_PORTS,
)

RANGEFINDER_SERIAL_PROTOCOL = 9
RANGEFINDER_PWM_TYPES = (5, 22)

# RNGFND1_TYPE values. The connection type follows RangeFinder::detect_instance() in ArduPilot.
# Protocol names are those of ArduPilot 4.7; the names in the loaded parameter metadata take precedence
# because some changed between releases.
RANGEFINDER_CONNECTION: dict[str, dict[str, tuple[str, ...] | str]] = {
    "0": {"type": ("None",), "protocol": "None"},
    "1": {"type": ANALOG_PORTS, "protocol": "Analog"},
    "2": {"type": I2C_PORTS, "protocol": "MaxbotixI2C"},
    "3": {"type": I2C_PORTS, "protocol": "LidarLite-I2C"},
    "5": {"type": PWM_IN_PORTS, "protocol": "PWM"},
    "6": {"type": OTHER_PORTS, "protocol": "BBB-PRU"},
    "7": {"type": I2C_PORTS, "protocol": "LightWareI2C"},
    "8": {"type": SERIAL_PORTS, "protocol": "LightWareSerial"},
    "9": {"type": OTHER_PORTS, "protocol": "Bebop"},
    "10": {"type": OTHER_PORTS, "protocol": "MAVLink"},
    "11": {"type": SERIAL_PORTS, "protocol": "USD1_Serial"},
    "12": {"type": SERIAL_PORTS, "protocol": "LeddarOne"},
    "13": {"type": SERIAL_PORTS, "protocol": "MaxbotixSerial"},
    "14": {"type": I2C_PORTS, "protocol": "TeraRangerI2C"},
    "15": {"type": I2C_PORTS, "protocol": "LidarLiteV3-I2C"},
    "16": {"type": I2C_PORTS, "protocol": "VL53L0X or VL53L1X"},
    "17": {"type": SERIAL_PORTS, "protocol": "NMEA"},
    "18": {"type": SERIAL_PORTS, "protocol": "WASP-LRF"},
    "19": {"type": SERIAL_PORTS, "protocol": "BenewakeTF02"},
    "20": {"type": SERIAL_PORTS, "protocol": "BenewakeTFmini-Serial"},
    "21": {"type": I2C_PORTS, "protocol": "LidarLightV3HP"},
    "22": {"type": PWM_IN_PORTS, "protocol": "PWM"},
    "23": {"type": SERIAL_PORTS, "protocol": "BlueRoboticsPing"},
    "24": {"type": CAN_PORTS, "protocol": "DroneCAN"},
    "25": {"type": I2C_PORTS, "protocol": "BenewakeTFmini-I2C"},
    "26": {"type": SERIAL_PORTS, "protocol": "LanbaoPSK-CM8JL65-CC5"},
    "27": {"type": SERIAL_PORTS, "protocol": "BenewakeTF03"},
    "28": {"type": I2C_PORTS, "protocol": "VL53L1X-ShortRange"},
    "29": {"type": SERIAL_PORTS, "protocol": "LeddarVu8-Serial"},
    "30": {"type": OTHER_PORTS, "protocol": "HC-SR04"},
    "31": {"type": SERIAL_PORTS, "protocol": "GYUS42v2"},
    "32": {"type": OTHER_PORTS, "protocol": "MSP"},
    "33": {"type": CAN_PORTS, "protocol": "USD1_CAN"},
    "34": {"type": CAN_PORTS, "protocol": "Benewake_CAN"},
    "35": {"type": SERIAL_PORTS, "protocol": "TeraRangerSerial"},
    "36": {"type": OTHER_PORTS, "protocol": "Lua_Scripting"},
    "37": {"type": SERIAL_PORTS, "protocol": "NoopLoop_TOFSense"},
    "38": {"type": CAN_PORTS, "protocol": "NoopLoop_TOFSense_CAN"},
    "39": {"type": CAN_PORTS, "protocol": "NRA24_CAN"},
    "40": {"type": I2C_PORTS, "protocol": "NoopLoop_TOFSenseF_I2C"},
    "41": {"type": SERIAL_PORTS, "protocol": "JRE_Serial"},
    "42": {"type": SERIAL_PORTS, "protocol": "Ainstein_LR_D1"},
    "43": {"type": SERIAL_PORTS, "protocol": "RDS02UF"},
    "44": {"type": CAN_PORTS, "protocol": "HexsoonRadar"},
    "45": {"type": SERIAL_PORTS, "protocol": "LightWare-GRF"},
    "46": {"type": I2C_PORTS, "protocol": "BenewakeTFS20L"},
    "47": {"type": SERIAL_PORTS, "protocol": "DTS6012M"},
    "48": {"type": I2C_PORTS, "protocol": "LightWare-GRF-I2C"},
    "100": {"type": OTHER_PORTS, "protocol": "SITL"},
}

# Rangefinder types whose sensor name differs between ArduPilot versions
RANGEFINDER_RENAMED_PROTOCOLS: dict[str, tuple[str, ...]] = {
    "20": ("BenewakeTFmini-Serial", "Benewake-Serial"),  # renamed in ArduPilot 4.7
    "25": ("BenewakeTFmini-I2C", "BenewakeTFminiPlus-I2C"),  # renamed in ArduPilot 4.7
    "46": ("BenewakeTFS20L", "BenewakeTFS20L-I2C"),  # renamed after ArduPilot 4.7
    "47": ("DTS6012M", "DTS6012M-Serial"),  # renamed after ArduPilot 4.7
}

# CAN_Dn_PROTOCOL value that each CAN rangefinder type needs, see AP_CAN::Protocol in ArduPilot
RANGEFINDER_CAN_PROTOCOLS: dict[str, int] = {
    "24": 1,  # DroneCAN
    "33": 7,  # USD1
    "34": 11,  # Benewake
    "38": 13,  # TOFSenseP
    "39": 14,  # RadarCAN
    "44": 14,  # RadarCAN
}

# Connection types that do not occupy an exclusive flight controller port
SHARED_RANGEFINDER_PORTS: tuple[str, ...] = ANALOG_PORTS + PWM_IN_PORTS + OTHER_PORTS


def get_rangefinder_protocol_names(doc: dict[str, Any]) -> dict[str, str]:
    """Map RNGFND1_TYPE values to protocol names, preferring the names in the parameter metadata."""
    names = {code: str(entry["protocol"]) for code, entry in RANGEFINDER_CONNECTION.items()}
    doc_values = (doc.get("RNGFND1_TYPE") or {}).get("values") or {}
    if doc_values:
        # Only offer the types this firmware knows about
        known = {str(code): str(name) for code, name in doc_values.items()}
        names = {code: known[code] for code in names if code in known}
    return names


def migrate_renamed_rangefinder_protocol(components: dict[str, Any], names: Mapping[str, str]) -> None:
    """
    Give a Rangefinder sensor saved under another ArduPilot version's name the name in ``names``.

    Args:
        components: The "Components" part of the vehicle components data, changed in place
        names: RNGFND1_TYPE values mapped to the sensor names of the loaded firmware

    """
    rangefinder = components.get("Rangefinder")
    connection = rangefinder.get("FC Connection") if isinstance(rangefinder, dict) else None
    if not isinstance(connection, dict):
        return
    protocol = connection.get("Protocol")
    if not names or protocol in names.values():
        return
    for code, aliases in RANGEFINDER_RENAMED_PROTOCOLS.items():
        if protocol in aliases and code in names:
            logging_info(_("Rangefinder sensor %s is called %s in this firmware"), protocol, names[code])
            connection["Protocol"] = names[code]
            return


def rangefinder_parameter_integer(value: object) -> int | None:
    """Read a sensor type or driver number without truncating fractional or non-finite values."""
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return int(number) if number.is_integer() else None


def rangefinder_can_port(fc_parameters: Mapping[str, object], type_nr: int) -> str:
    """Return the first CAN port whose driver speaks the sensor's protocol, else the first one in use, else CAN1."""
    drivers = {
        port: driver
        for port in CAN_PORTS
        if (driver := rangefinder_parameter_integer(fc_parameters.get(f"CAN_P{port[-1]}_DRIVER"))) is not None and driver > 0
    }
    protocol = RANGEFINDER_CAN_PROTOCOLS[str(type_nr)]
    # Each driver can have a second protocol, which uses 11-bit addressing
    matching = [
        port
        for port, driver in drivers.items()
        if protocol in {fc_parameters.get(f"CAN_D{driver}_PROTOCOL{slot}") for slot in ("", "2")}
    ]
    return next(iter((*matching, *drivers)), CAN_PORTS[0])


def rangefinder_ports_for_type(type_number: int) -> tuple[str, ...]:
    """Return the allowed connections for a sensor type, or an empty tuple for an unknown type."""
    return cast("tuple[str, ...]", RANGEFINDER_CONNECTION.get(str(type_number), {}).get("type", ()))


def rangefinder_protocol_choices(port: str, names: Mapping[str, str]) -> tuple[str, ...]:
    """Return the firmware's named sensors that can use this connection."""
    if port == "None":
        return ("None",)
    choices = dict.fromkeys(name for code, name in names.items() if port in rangefinder_ports_for_type(int(code)))
    return tuple(choices) or ("None",)


def is_rangefinder_protocol_rename(old: str, new: str) -> bool:
    """Return whether the two names are known aliases for the same sensor type."""
    return any(old in aliases and new in aliases for aliases in RANGEFINDER_RENAMED_PROTOCOLS.values())


def add_unset_rangefinder(components: dict[str, Any]) -> None:
    """Add the default Rangefinder to existing component data when absent."""
    if components:
        components.setdefault(
            "Rangefinder",
            {"Product": {"Manufacturer": "", "Model": ""}, "FC Connection": {"Type": "None", "Protocol": "None"}},
        )
