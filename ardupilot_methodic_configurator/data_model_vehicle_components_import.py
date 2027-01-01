"""
Data model for vehicle components import from FC parameters.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass

# from logging import debug as logging_debug
from logging import error as logging_error
from logging import warning as logging_warning
from math import isnan
from typing import Any

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import get_frame_info
from ardupilot_methodic_configurator.battery_cell_voltages import (
    BATTERY_CELL_VOLTAGE_TYPES,
    BATTERY_DEFAULT_CHEMISTRY,
    BatteryCell,
)
from ardupilot_methodic_configurator.data_model_flight_controller_ports import CAN_PORTS, I2C_PORTS, SERIAL_PORTS
from ardupilot_methodic_configurator.data_model_rangefinder import (
    RANGEFINDER_CONNECTION,
    RANGEFINDER_SERIAL_PROTOCOL,
    get_rangefinder_protocol_names,
    is_rangefinder_protocol_rename,
    rangefinder_can_port,
    rangefinder_parameter_integer,
    rangefinder_ports_for_type,
)
from ardupilot_methodic_configurator.data_model_vehicle_components_base import SYSTEM_ID_PATH, ComponentDataModelBase
from ardupilot_methodic_configurator.data_model_vehicle_components_validation import (
    BATT_MONITOR_CONNECTION,
    ELRS_MAVLINK_BAUD_VALUES,
    ESC_TELEMETRY_ONLY_PROTOCOLS,
    GNSS_RECEIVER_CONNECTION,
    MAVLINK2_SERIAL_PROTOCOL,
    PWM_OUT_PORTS,
    RC_MAVLINK2_PROTOCOL,
    RC_PROTOCOLS_DICT,
    RCIN_SERIAL_PROTOCOL,
    SERIAL_PROTOCOLS_DICT,
    SERVO_FUNCTION_ESC_CONTROL,
    ComponentDataModelValidation,
    get_esc_connection_sub_dict,
    get_frame_class_as_protocol_dict,
    get_motor_pwm_type_param_name,
)


def is_single_bit_set(value: int) -> bool:
    """
    Check if exactly one bit is set in a bitmask (value is a power of 2 and non-zero).

    Args:
        value: Integer value to check

    Returns:
        True if value is a power of 2 (exactly one bit set), False otherwise

    Examples:
        >>> is_single_bit_set(1)   # 0b0001
        True
        >>> is_single_bit_set(4)   # 0b0100
        True
        >>> is_single_bit_set(5)   # 0b0101 (multiple bits)
        False
        >>> is_single_bit_set(0)   # no bits set
        False

    """
    return value > 0 and value & (value - 1) == 0


@dataclass
class BatteryVoltageSpecs:
    """Data class to hold battery voltage specifications for import processing."""

    estimated_cell_count: int
    limit_min: float
    limit_max: float
    detected_chemistry: str
    fc_parameters: dict[str, float]


MOTOR_BATTERY_VOLTAGE_PARAMETERS = {
    "Volt per cell max": ("Q_M_BAT_VOLT_MAX", "MOT_BAT_VOLT_MAX"),
    "Volt per cell min": ("Q_M_BAT_VOLT_MIN", "MOT_BAT_VOLT_MIN"),
}


class ComponentDataModelImport(ComponentDataModelBase):
    """
    A class to handle component data import from FC parameters separate from UI logic.

    This improves testability by isolating data operations.
    """

    def is_fc_manufacturer_valid(self, manufacturer: str) -> bool:
        """Is flight controller manufacturer data valid."""
        return bool(manufacturer and manufacturer not in (_("Unknown"), "ArduPilot"))

    def is_fc_model_valid(self, model: str) -> bool:
        """Is flight controller model data valid."""
        return bool(model and model not in (_("Unknown"), "MAVLink"))

    @staticmethod
    def _reverse_key_search(
        doc: dict[str, dict[str, dict[str, float]]], param_name: str, values: list[float], fallbacks: list[int]
    ) -> list[int]:
        """
        Search for keys in documentation that have specified values.

        Used to find parameter keys from parameter values.
        """
        retv = [int(key) for key, value in doc[param_name]["values"].items() if value in values]
        if len(values) != len(fallbacks):
            logging_error(_("Length of values %u and fallbacks %u differ for %s"), len(values), len(fallbacks), param_name)
        if retv:
            return retv
        logging_error(_("No values found for %s in the metadata"), param_name)
        return fallbacks

    def _is_protocol_rename_exception(self, code_protocol: str, doc_protocol: str) -> bool:
        """Check if a protocol mismatch is due to a known ArduPilot version rename."""
        return (
            (code_protocol == "Septentrio(SBF)" and doc_protocol == "SBF")
            or (code_protocol == "Trimble(GSOF)" and doc_protocol == "GSOF")
            or (code_protocol == "MAVLink" and doc_protocol == "MAV")
            or (code_protocol == "Septentrio-DualAntenna(SBF)" and doc_protocol == "SBF-DualAntenna")
            or (code_protocol == "Gimbal" and doc_protocol == "SToRM32 Gimbal Serial")
            or (code_protocol == "INA2XX" and doc_protocol == "INA2XX (INA226 INA228 INA238 INA231 INA260)")
            or is_rangefinder_protocol_rename(code_protocol, doc_protocol)
        )

    def _verify_dict_is_uptodate(
        self, doc: dict[str, Any], dict_to_check: dict[str, dict[str, Any]], doc_key: str, doc_dict: str
    ) -> bool:
        """
        Verify that a dictionary is up-to-date with the apm.pdef.xml documentation metadata.

        Returns True if valid, False if there are discrepancies.
        Note: Logs warnings (not errors) when firmware has protocols not in code dictionaries,
        as this is expected when ArduPilot firmware is updated with new features.

        For bitmask parameters (doc_dict == "Bitmask"), the documentation key represents a bit position,
        but our dictionary keys are the actual bitmask values (2^bit_position), so we convert for comparison.
        """
        is_valid = True
        if not doc or doc_key not in doc or not doc[doc_key] or doc_dict not in doc[doc_key]:
            return False

        is_bitmask = doc_dict == "Bitmask"

        for key, doc_protocol in doc[doc_key][doc_dict].items():
            # For bitmask parameters, convert bit position to bitmask value (2^bit_position)
            # e.g., bit position "0" -> value "1", bit position "9" -> value "512"
            if is_bitmask:
                try:
                    check_key = str(2 ** int(key))
                except (ValueError, TypeError):
                    logging_warning(_("Invalid bit position %s in %s metadata"), key, doc_key)
                    continue
            else:
                check_key = key

            if check_key in dict_to_check:
                code_protocol = dict_to_check[check_key].get("protocol", None)
                if code_protocol is not None and code_protocol != doc_protocol:
                    if self._is_protocol_rename_exception(code_protocol, doc_protocol):
                        continue
                    logging_warning(_("Protocol %s does not match %s in %s metadata"), code_protocol, doc_protocol, doc_key)
                    is_valid = False
            else:
                logging_warning(
                    _("Protocol %s (%s) not found in %s code dictionary (firmware may be newer)"), doc_protocol, key, doc_key
                )
                is_valid = False
        return is_valid

    def process_fc_parameters(
        self,
        fc_parameters: dict[str, float],
        doc: dict[str, Any],
    ) -> None:
        """
        Process flight controller parameters and update the data model accordingly.

        This method consolidates all parameter processing logic in one place.
        It is only used for new projects, whose system ID can only come from the vehicle template.
        """
        # First verify dictionaries match documentation
        self._verify_dict_is_uptodate(doc, SERIAL_PROTOCOLS_DICT, "SERIAL1_PROTOCOL", "values")
        self._verify_dict_is_uptodate(doc, BATT_MONITOR_CONNECTION, "BATT_MONITOR", "values")
        # GPS_TYPE was renamed to GPS1_TYPE in ArduPilot 4.6
        if "GPS1_TYPE" in doc:
            self._verify_dict_is_uptodate(doc, GNSS_RECEIVER_CONNECTION, "GPS1_TYPE", "values")
        elif "GPS_TYPE" in doc:
            self._verify_dict_is_uptodate(doc, GNSS_RECEIVER_CONNECTION, "GPS_TYPE", "values")
        fw_type = str(self.get_component_value(("Flight Controller", "Firmware", "Type")) or "")
        self._verify_dict_is_uptodate(
            doc, get_esc_connection_sub_dict(fw_type), get_motor_pwm_type_param_name(fw_type), "values"
        )
        self._verify_dict_is_uptodate(doc, RC_PROTOCOLS_DICT, "RC_PROTOCOLS", "Bitmask")
        if "RNGFND1_TYPE" in doc:
            self._verify_dict_is_uptodate(doc, RANGEFINDER_CONNECTION, "RNGFND1_TYPE", "values")

        # Compute frame class dict once for both verification and label lookup
        frame_class_dict = get_frame_class_as_protocol_dict(fw_type)
        # ArduPlane uses Q_FRAME_CLASS in documentation; other types use FRAME_CLASS
        frame_class_doc_key = "Q_FRAME_CLASS" if fw_type == "ArduPlane" else "FRAME_CLASS"
        self._verify_dict_is_uptodate(doc, frame_class_dict, frame_class_doc_key, "values")

        # Process frame information if FRAME_CLASS or Q_FRAME_CLASS is present in FC parameters.
        # A regular ArduPlane does not have a multirotor frame class; when the log
        # contains no frame-class parameter, do not retain a Quad value from the
        # generic empty template.
        if "FRAME_CLASS" in fc_parameters or "Q_FRAME_CLASS" in fc_parameters:
            frame_class, _ = get_frame_info(fc_parameters, fw_type)
            frame_class_entry = frame_class_dict.get(str(frame_class))
            frame_class_label = frame_class_entry.get("protocol") if isinstance(frame_class_entry, dict) else "Undefined"
            self.set_component_value(("Frame", "Specifications", "Frame class"), frame_class_label)
        elif fw_type == "ArduPlane" and not float(fc_parameters.get("Q_ENABLE", 0)):
            self.set_component_value(("Frame", "Specifications", "Frame class"), "Undefined")

        # Process parameters in sequence
        self._set_gnss_type_from_fc_parameters(fc_parameters)
        self._set_rangefinder_type_from_fc_parameters(fc_parameters, doc)
        esc_is_serial = self._set_serial_type_from_fc_parameters(fc_parameters)
        if not esc_is_serial:
            self._set_esc_type_from_fc_parameters(fc_parameters, doc)

        self.set_system_id_from_fc_parameters(fc_parameters, replace_existing=True)
        self._set_battery_type_from_fc_parameters(fc_parameters)
        self._set_motor_poles_from_fc_parameters(fc_parameters)

    def set_system_id_from_fc_parameters(self, fc_parameters: dict[str, float], replace_existing: bool = False) -> None:
        """
        Take the system ID of the flight controller, unless the project or the user already has one.

        A new project only has the ID of its vehicle template, use replace_existing to not keep that one.
        """
        has_id = self._has_own_system_id or self.get_component_value(SYSTEM_ID_PATH) not in (None, "", 1)
        if has_id and not replace_existing:
            return
        # MAV_SYSID was called SYSID_THISMAV before ArduPilot 4.7
        param_name = "MAV_SYSID" if "MAV_SYSID" in fc_parameters else "SYSID_THISMAV"
        if param_name not in fc_parameters:
            return
        try:
            system_id = int(fc_parameters[param_name])
        except (ValueError, TypeError):
            logging_error(_("Invalid non-integer value for %s: %s"), param_name, fc_parameters[param_name])
            return
        if 1 <= system_id <= 255:
            self.set_component_value(SYSTEM_ID_PATH, system_id)
            self._has_own_system_id = True

    def _set_gnss_type_from_fc_parameters(self, fc_parameters: dict) -> None:
        """Process GNSS receiver parameters and update the data model."""
        # GPS_TYPE was renamed to GPS1_TYPE in ArduPilot 4.6, check for both
        gps1_type = fc_parameters.get("GPS1_TYPE", fc_parameters.get("GPS_TYPE", 0))
        param_name = "GPS1_TYPE" if "GPS1_TYPE" in fc_parameters else "GPS_TYPE"
        try:
            gps1_type = int(gps1_type)
        except (ValueError, TypeError):
            logging_error(_("Invalid non-integer value for %s: %s"), param_name, gps1_type)
            gps1_type = 0

        if str(gps1_type) in GNSS_RECEIVER_CONNECTION:
            gps1_connection_type = GNSS_RECEIVER_CONNECTION[str(gps1_type)].get("type")
            gps1_connection_protocol = GNSS_RECEIVER_CONNECTION[str(gps1_type)].get("protocol")
            # Normalize gps1_connection_type to a tuple for consistent handling
            if isinstance(gps1_connection_type, str):
                gps1_connection_type = (gps1_connection_type,)
            # gps1_connection_type is now a tuple of possible connection types
            if gps1_connection_type == ("None",):
                self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "None")
                self.set_component_value(("GNSS Receiver", "FC Connection", "Protocol"), "None")
            elif gps1_connection_type and any(conn_type in SERIAL_PORTS for conn_type in gps1_connection_type):
                # GNSS connection type will be detected later in set_serial_type_from_fc_parameters
                self.set_component_value(("GNSS Receiver", "FC Connection", "Protocol"), str(gps1_connection_protocol))
            elif gps1_connection_type and any(conn_type in CAN_PORTS for conn_type in gps1_connection_type):
                if (
                    "CAN_D1_PROTOCOL" in fc_parameters
                    and fc_parameters["CAN_D1_PROTOCOL"] == 1
                    and "CAN_P1_DRIVER" in fc_parameters
                    and fc_parameters["CAN_P1_DRIVER"] == 1
                ):
                    self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "CAN1")
                elif (
                    "CAN_D2_PROTOCOL" in fc_parameters
                    and fc_parameters["CAN_D2_PROTOCOL"] == 1
                    and "CAN_P2_DRIVER" in fc_parameters
                    and fc_parameters["CAN_P2_DRIVER"] == 1
                ):
                    self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "CAN2")
                else:
                    logging_error(
                        _("Invalid CAN_Dx_PROTOCOL %s and CAN_Px_DRIVER %s for GNSS Receiver"),
                        fc_parameters.get("CAN_D1_PROTOCOL"),
                        fc_parameters.get("CAN_P1_DRIVER"),
                    )
                    self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "None")
                self.set_component_value(("GNSS Receiver", "FC Connection", "Protocol"), str(gps1_connection_protocol))
            else:
                logging_error("Invalid GNSS connection type %s", gps1_connection_type)
                self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "None")
        else:
            logging_error("%s value %u not in GNSS_RECEIVER_CONNECTION", param_name, gps1_type)
            self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), "None")

    def _set_rangefinder_type_from_fc_parameters(self, fc_parameters: dict, doc: dict[str, Any]) -> None:
        """
        Fill the Rangefinder component from RNGFND1_TYPE.

        The component is created only when the flight controller has a rangefinder configured.
        An existing component is set to None when it does not.
        """
        if "RNGFND1_TYPE" not in fc_parameters:
            return
        type_nr = rangefinder_parameter_integer(fc_parameters["RNGFND1_TYPE"])
        if type_nr is None:
            logging_error(_("Invalid non-integer value for RNGFND1_TYPE %s"), fc_parameters["RNGFND1_TYPE"])
            return

        components = self._data.setdefault("Components", {})
        protocol = get_rangefinder_protocol_names(doc).get(str(type_nr))
        if type_nr == 0 or protocol is None:
            if type_nr != 0:
                logging_error(_("RNGFND1_TYPE value %u is not supported"), type_nr)
            if "Rangefinder" in components:
                self._set_rangefinder_connection("None", "None")
            return

        port_types = rangefinder_ports_for_type(type_nr)
        current_type = str(self.get_component_value(("Rangefinder", "FC Connection", "Type")) or "")
        if port_types == SERIAL_PORTS:
            # SERIALn_PROTOCOL 9 selects a rangefinder; ArduPilot gives the first such port to RNGFND1
            ports = [port for port in SERIAL_PORTS if fc_parameters.get(f"{port}_PROTOCOL") == RANGEFINDER_SERIAL_PROTOCOL]
            if not ports:
                logging_error(_("No serial port is set to Rangefinder although RNGFND1_TYPE is %u"), type_nr)
                if "Rangefinder" in components:
                    self._set_rangefinder_connection("None", "None")
                return
            connection = ports[0]
        elif port_types == CAN_PORTS:
            connection = rangefinder_can_port(fc_parameters, type_nr)
        else:
            # RNGFND1_TYPE does not tell which I2C bus is used, so keep the bus the user chose
            connection = current_type if current_type in port_types else port_types[0]

        components.setdefault("Rangefinder", {"Product": {"Manufacturer": "", "Model": ""}})
        self._set_rangefinder_connection(connection, protocol)

    def _set_rangefinder_connection(self, connection_type: str, protocol: str) -> None:
        """Store the Rangefinder connection type and protocol."""
        self.set_component_value(("Rangefinder", "FC Connection", "Type"), connection_type)
        self.set_component_value(("Rangefinder", "FC Connection", "Protocol"), protocol)

    def _set_serial_type_from_fc_parameters(self, fc_parameters: dict) -> bool:
        """Process serial port parameters and update the data model. Returns True if ESC is serial controlled."""
        self._process_rc_protocols(fc_parameters)
        return self._process_serial_components(fc_parameters)

    def _is_elrs_mavlink_receiver_port(self, serial: str, fc_parameters: dict) -> bool:
        """
        Tell if the project has an ExpressLRS MAVLink receiver on this port, and the flight controller agrees.

        Such a port has SERIALx_PROTOCOL 2 and RC_PROTOCOLS 1, which look like a telemetry port and an
        auto-detecting receiver, so the saved choice in the project must win over the flight controller values.
        If the port does not run at 460800 baud and another port is set to RCIN, the receiver is on that other port.
        """
        if fc_parameters.get(f"{serial}_BAUD", 460) not in ELRS_MAVLINK_BAUD_VALUES and any(
            fc_parameters.get(f"{port}_PROTOCOL") == RCIN_SERIAL_PROTOCOL for port in SERIAL_PORTS
        ):
            return False
        return (
            self.get_component_value(("RC Receiver", "FC Connection", "Type")) == serial
            and self.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == RC_MAVLINK2_PROTOCOL
            and fc_parameters.get(f"{serial}_PROTOCOL") == MAVLINK2_SERIAL_PROTOCOL
            # any other RC protocol means the receiver was changed outside this software
            and fc_parameters.get("RC_PROTOCOLS", 1) == 1
        )

    def _process_rc_protocols(self, fc_parameters: dict) -> None:
        """Process RC_PROTOCOLS parameter and set RC receiver protocol and type."""
        rc_type = str(self.get_component_value(("RC Receiver", "FC Connection", "Type")) or "")
        if self._is_elrs_mavlink_receiver_port(rc_type, fc_parameters):
            return
        if "RC_PROTOCOLS" in fc_parameters:
            try:
                rc_protocols_nr = int(fc_parameters["RC_PROTOCOLS"])
            except (ValueError, TypeError):
                logging_error(_("Invalid non-integer value for RC_PROTOCOLS %s"), fc_parameters["RC_PROTOCOLS"])
                rc_protocols_nr = 0

            if rc_protocols_nr > 0:
                # Set the type to RCin/SBUS if not already set by serial processing
                current_rc_type = self.get_component_value(("RC Receiver", "FC Connection", "Type"))
                if current_rc_type is None or current_rc_type == "":
                    self.set_component_value(("RC Receiver", "FC Connection", "Type"), "RCin/SBUS")

                # RC_PROTOCOLS is a bitmask where each bit represents an enabled protocol
                # Only set a specific protocol if exactly one bit is set (power of 2)
                # If multiple bits are set, we can't determine which protocol is actually in use
                if is_single_bit_set(rc_protocols_nr):
                    # Exactly one bit is set (power of 2) - use the value directly as the key
                    rc_value = str(rc_protocols_nr)
                    if rc_value in RC_PROTOCOLS_DICT:
                        protocol = RC_PROTOCOLS_DICT[rc_value].get("protocol")
                        self.set_component_value(("RC Receiver", "FC Connection", "Protocol"), str(protocol))
                else:
                    # Multiple bits are set - cannot determine which protocol is active
                    logging_error(
                        _("RC_PROTOCOLS has multiple protocols enabled (%d). Cannot determine active protocol."),
                        rc_protocols_nr,
                    )

    def _set_rcin_receiver_port(self, serial: str) -> None:
        """Connect the RC receiver to a port that is set to RCIN."""
        self.set_component_value(("RC Receiver", "FC Connection", "Type"), serial)
        # Protocol is set by RC_PROTOCOLS processing, not SERIAL_PROTOCOLS,
        # but a receiver on an RCIN port is not an ExpressLRS MAVLink receiver (anymore)
        if self.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == RC_MAVLINK2_PROTOCOL:
            self.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "All")

    def _process_serial_components(self, fc_parameters: dict) -> bool:  # pylint: disable=too-many-branches
        """Process serial port components and return True if ESC is serial controlled."""
        telem = gnss = 1
        # esc counts FC->ESC *control* serial protocols only (FETtecOneWire, Torqeedo, CoDevESC).
        # Telemetry-only protocols (ESC Telemetry=16, Scripting=28) do NOT count here because
        # FC->ESC is still PWM/DShot/BDShot in those cases and _set_esc_type_from_fc_parameters must run.
        esc = 1
        esc_telemetry_set = False  # True once ESC->FC Telemetry is populated from a serial port
        # Look for the ExpressLRS MAVLink receiver before any port can change the receiver connection Type
        elrs_port = next((port for port in SERIAL_PORTS if self._is_elrs_mavlink_receiver_port(port, fc_parameters)), None)
        rc = 2 if elrs_port else 1  # 2: the receiver is taken, another RCIN port must not replace it
        for serial in SERIAL_PORTS:
            if serial + "_PROTOCOL" not in fc_parameters:
                continue
            serial_protocol_nr = 0
            try:
                serial_protocol_nr = int(fc_parameters[serial + "_PROTOCOL"])
            except (ValueError, TypeError):
                msg = _("Invalid non-integer value for {serial}_PROTOCOL {serial_protocol_nr}")
                logging_error(msg.format(serial=serial, serial_protocol_nr=fc_parameters[serial + "_PROTOCOL"]))
                continue

            if serial_protocol_nr == 0:
                continue  # zero is an invalid protocol

            index_str = str(serial_protocol_nr)
            if index_str not in SERIAL_PROTOCOLS_DICT:
                continue

            component = SERIAL_PROTOCOLS_DICT[index_str].get("component")
            protocol = SERIAL_PROTOCOLS_DICT[index_str].get("protocol")
            # MAVLink2 on the ExpressLRS receiver port is not a telemetry radio
            if component is None or serial == elrs_port:
                continue

            if component == "RC Receiver" and rc == 1:
                self._set_rcin_receiver_port(serial)
                rc += 1
            elif component == "Telemetry" and telem == 1:
                self.set_component_value(("Telemetry", "FC Connection", "Type"), serial)
                self.set_component_value(("Telemetry", "FC Connection", "Protocol"), protocol)
                telem += 1
            elif component == "GNSS Receiver" and gnss == 1:
                # Only set GNSS Type from SERIAL if it hasn't been set to a CAN port already
                # Processing order dependency: _set_gnss_type_from_fc_parameters() is called first,
                # which sets CAN ports based on GPS_TYPE/GPS1_TYPE parameter. This check prevents
                # overwriting CAN configuration with SERIAL when a GNSS uses CAN for connection.
                current_gnss_type = self.get_component_value(("GNSS Receiver", "FC Connection", "Type"))
                if current_gnss_type not in CAN_PORTS:
                    self.set_component_value(("GNSS Receiver", "FC Connection", "Type"), serial)
                gnss += 1
            elif component == "ESC":
                if protocol in ESC_TELEMETRY_ONLY_PROTOCOLS:
                    # Serial ESC->FC telemetry only (DShot with UART feedback, or Hobbywing Datalink v2).
                    # FC->ESC connection is still PWM/DShot; _set_esc_type_from_fc_parameters handles it.
                    # Do NOT increment esc so that function is still called.
                    if not esc_telemetry_set:
                        self.set_component_value(("ESC", "ESC->FC Telemetry", "Type"), serial)
                        self.set_component_value(("ESC", "ESC->FC Telemetry", "Protocol"), protocol)
                        esc_telemetry_set = True
                else:
                    # FC->ESC serial control protocol (FETtecOneWire, Torqeedo, CoDevESC):
                    # the same serial port carries both directions.
                    if esc == 1:
                        self.set_component_value(("ESC", "FC->ESC Connection", "Type"), serial)
                        self.set_component_value(("ESC", "FC->ESC Connection", "Protocol"), protocol)
                        self.set_component_value(("ESC", "ESC->FC Telemetry", "Type"), serial)
                        self.set_component_value(("ESC", "ESC->FC Telemetry", "Protocol"), protocol)
                    esc += 1

        return esc >= 2

    def _set_esc_type_from_fc_parameters(self, fc_parameters: dict[str, float], doc: dict[str, Any]) -> None:
        """Process ESC parameters and update the data model."""
        fw_type = str(self.get_component_value(("Flight Controller", "Firmware", "Type")) or "")
        pwm_type_param = get_motor_pwm_type_param_name(fw_type)
        mot_pwm_type = fc_parameters.get(pwm_type_param, 0)
        try:
            mot_pwm_type = int(mot_pwm_type)
        except (ValueError, TypeError):
            logging_error(_("Invalid non-integer value for %s %s"), pwm_type_param, mot_pwm_type)
            mot_pwm_type = 0

        aio_functions = [fc_parameters.get("SERVO" + str(i) + "_FUNCTION", 0) for i in range(9, 15)]

        # if any element of aio_functions is in SERVO_FUNCTION_ESC_CONTROL then ESC is connected to AIO
        if any(servo_function in SERVO_FUNCTION_ESC_CONTROL for servo_function in aio_functions):
            self.set_component_value(("ESC", "FC->ESC Connection", "Type"), "AIO")
        else:
            self.set_component_value(("ESC", "FC->ESC Connection", "Type"), "Main Out")

        protocol = ""
        if pwm_type_param in doc and "values" in doc[pwm_type_param]:
            protocol = doc[pwm_type_param]["values"].get(str(mot_pwm_type), "")
            if protocol:
                self.set_component_value(("ESC", "FC->ESC Connection", "Protocol"), protocol)
        # Fallback to ESC_CONNECTION_DICT if doc is not available
        else:
            esc_conn_sub = get_esc_connection_sub_dict(fw_type)
            if str(mot_pwm_type) in esc_conn_sub:
                protocol = str(esc_conn_sub[str(mot_pwm_type)]["protocol"])
                self.set_component_value(("ESC", "FC->ESC Connection", "Protocol"), protocol)

        # Set ESC->FC Telemetry: DShot supports BDShot telemetry on the same PWM wire.
        # However, if _set_serial_type_from_fc_parameters already found a dedicated serial telemetry
        # port (SERIAL*_PROTOCOL=16 or 28), that takes priority and must not be overwritten.
        esc_conn_type = self.get_component_value(("ESC", "FC->ESC Connection", "Type"))
        current_telemetry_type = self.get_component_value(("ESC", "ESC->FC Telemetry", "Type"))
        if protocol and protocol.startswith("DShot"):
            if current_telemetry_type not in SERIAL_PORTS and current_telemetry_type not in CAN_PORTS:
                # No dedicated serial/CAN telemetry port detected; fall back to BDShotOnly on the PWM wire
                self.set_component_value(("ESC", "ESC->FC Telemetry", "Type"), esc_conn_type)
                self.set_component_value(("ESC", "ESC->FC Telemetry", "Protocol"), "BDShotOnly")
        elif not current_telemetry_type or (
            current_telemetry_type not in SERIAL_PORTS and current_telemetry_type not in CAN_PORTS
        ):
            self.set_component_value(("ESC", "ESC->FC Telemetry", "Type"), "None")
            self.set_component_value(("ESC", "ESC->FC Telemetry", "Protocol"), "None")

    def _set_battery_type_from_fc_parameters(self, fc_parameters: dict[str, float]) -> None:  # pylint: disable=too-many-branches
        """Process battery monitor parameters and update the data model."""
        if "BATT_MONITOR" in fc_parameters:  # pylint: disable=too-many-nested-blocks
            try:
                batt_monitor = int(fc_parameters["BATT_MONITOR"])
                batt_monitor_str = str(batt_monitor)

                if batt_monitor_str not in BATT_MONITOR_CONNECTION:
                    logging_error(_("BATT_MONITOR value %s not found in BATT_MONITOR_CONNECTION"), batt_monitor)
                    return

                fc_conn_type = BATT_MONITOR_CONNECTION[batt_monitor_str].get("type", "None")
                fc_conn_protocol = BATT_MONITOR_CONNECTION[batt_monitor_str].get("protocol", "Disabled")

                # Handle list of possible connection types
                if isinstance(fc_conn_type, tuple):
                    # Check if it's I2C ports - need to determine which bus
                    if set(fc_conn_type) <= set(I2C_PORTS):  # subset of I2C ports
                        # Use BATT_I2C_BUS to determine the actual I2C bus
                        # BATT_I2C_BUS: 0=I2C1, 1=I2C2, 2=I2C3, 3=I2C4, 4=I2C_INTERNAL (if exists)
                        if "BATT_I2C_BUS" in fc_parameters:
                            try:
                                i2c_bus = int(fc_parameters["BATT_I2C_BUS"])
                                if 0 <= i2c_bus < len(fc_conn_type):
                                    fc_conn_type = fc_conn_type[i2c_bus]
                                else:
                                    logging_warning(
                                        _("BATT_I2C_BUS value %d out of range (0-%d), defaulting to first bus"),
                                        i2c_bus,
                                        len(fc_conn_type) - 1,
                                    )
                                    fc_conn_type = fc_conn_type[0]
                            except (ValueError, TypeError):
                                logging_warning(_("Invalid BATT_I2C_BUS value, defaulting to first bus"))
                                fc_conn_type = fc_conn_type[0]
                        else:
                            # Default to first I2C bus if BATT_I2C_BUS not specified
                            fc_conn_type = fc_conn_type[0]
                    else:
                        # For other list types, take first element
                        fc_conn_type = fc_conn_type[0]

                if isinstance(fc_conn_protocol, tuple):
                    fc_conn_protocol = fc_conn_protocol[0]

                self.set_component_value(("Battery Monitor", "FC Connection", "Type"), fc_conn_type)
                self.set_component_value(("Battery Monitor", "FC Connection", "Protocol"), fc_conn_protocol)
            except (ValueError, KeyError, TypeError) as e:
                logging_error(_("Error processing BATT_MONITOR parameter: %s"), str(e))
        else:
            logging_warning(_("BATT_MONITOR parameter not found in fc_parameters"))

        # Detect battery chemistry from voltage parameters before estimating cell count
        # Only update if current chemistry is clearly wrong or not set
        current_chemistry = str(self.get_component_value(("Battery", "Specifications", "Chemistry")))
        detected_chemistry = self._detect_battery_chemistry_from_voltages(fc_parameters, current_chemistry)
        if detected_chemistry and detected_chemistry != current_chemistry:
            self.set_component_value(("Battery", "Specifications", "Chemistry"), detected_chemistry)

        # if chemistry detection fails, use current chemistry if valid, otherwise default to BATTERY_DEFAULT_CHEMISTRY
        final_chemistry = detected_chemistry or current_chemistry or BATTERY_DEFAULT_CHEMISTRY
        if final_chemistry not in BatteryCell.chemistries():
            final_chemistry = BATTERY_DEFAULT_CHEMISTRY

        specs = BatteryVoltageSpecs(
            estimated_cell_count=self._estimate_battery_cell_count(fc_parameters, final_chemistry),
            limit_min=BatteryCell.limit_min_voltage(final_chemistry),
            limit_max=BatteryCell.limit_max_voltage(final_chemistry),
            detected_chemistry=final_chemistry,
            fc_parameters=fc_parameters,
        )
        self._import_bat_values_from_fc(specs)

    def _import_bat_values_from_fc(self, specs: BatteryVoltageSpecs) -> None:
        fc_parameters = specs.fc_parameters

        if "BATT_CAPACITY" in fc_parameters:
            try:
                batt_capacity = int(fc_parameters["BATT_CAPACITY"])
                if batt_capacity > 0:
                    self.set_component_value(("Battery", "Specifications", "Capacity mAh"), batt_capacity)
                else:
                    logging_warning(_("BATT_CAPACITY is zero or negative: %s"), batt_capacity)
            except (ValueError, TypeError) as e:
                logging_error(_("Error processing BATT_CAPACITY parameter: %s"), str(e))
        if specs.estimated_cell_count > 0:
            self.import_bat_voltage(
                specs, self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell max"), "Volt per cell max"
            )
            self.import_bat_voltage(specs, "BATT_ARM_VOLT", "Volt per cell arm")
            self.import_bat_voltage(specs, "BATT_LOW_VOLT", "Volt per cell low")
            self.import_bat_voltage(specs, "BATT_CRT_VOLT", "Volt per cell crit")
            self.import_bat_voltage(
                specs, self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell min"), "Volt per cell min"
            )
        else:
            self.set_component_value(("Battery", "Specifications", "Volt per cell max"), "0")
            self.set_component_value(("Battery", "Specifications", "Volt per cell arm"), "0")
            self.set_component_value(("Battery", "Specifications", "Volt per cell low"), "0")
            self.set_component_value(("Battery", "Specifications", "Volt per cell crit"), "0")
            self.set_component_value(("Battery", "Specifications", "Volt per cell min"), "0")

    @staticmethod
    def _get_motor_battery_voltage_parameter(fc_parameters: dict[str, float], voltage_type: str) -> str:
        """Return the available QuadPlane or Copter motor battery-voltage parameter for a voltage type."""
        return next(
            (
                parameter_name
                for parameter_name in MOTOR_BATTERY_VOLTAGE_PARAMETERS[voltage_type]
                if parameter_name in fc_parameters
            ),
            "",
        )

    def import_bat_voltage(self, specs: BatteryVoltageSpecs, param_name: str, voltage_type: str) -> None:
        if param_name in specs.fc_parameters:
            try:
                if voltage_type not in BATTERY_CELL_VOLTAGE_TYPES:
                    logging_error(_("Invalid voltage type %s for battery voltage import"), voltage_type)
                    return
                cell = round(specs.fc_parameters[param_name] / specs.estimated_cell_count, 4)
                if specs.limit_min <= cell <= specs.limit_max:
                    self.set_component_value(("Battery", "Specifications", voltage_type), cell)
                else:
                    logging_warning(
                        _("Calculated  %s voltage %.2f V is out of expected range for %s chemistry (%.2f - %.2f V)"),
                        voltage_type,
                        cell,
                        specs.detected_chemistry,
                        specs.limit_min,
                        specs.limit_max,
                    )
            except (ValueError, TypeError) as e:
                logging_error(_("Error processing %s parameter: %s"), param_name, str(e))

    def _detect_battery_chemistry_from_voltages(
        self, fc_parameters: dict[str, float], current_chemistry: str | None = None
    ) -> str | None:
        """
        Detect battery chemistry from voltage parameter ratios.

        Analyzes voltage parameters and compares them against known chemistry profiles
        to determine the most likely battery chemistry type. Only suggests a change if
        the current chemistry is clearly inconsistent with the parameters.

        Args:
            fc_parameters: Dictionary of flight controller parameters
            current_chemistry: Currently configured chemistry (if any)

        Returns:
            Detected chemistry string (e.g., "LiIon", "Lipo") or None if detection fails
            or current chemistry is acceptable

        """
        # FC param → voltage type mapping, in priority order
        # Priority: Q_M_BAT_VOLT_MAX/MOT_BAT_VOLT_MAX > BATT_LOW_VOLT > BATT_CRT_VOLT > BATT_ARM_VOLT >
        # Q_M_BAT_VOLT_MIN/MOT_BAT_VOLT_MIN
        voltage_params = [
            (self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell max"), "Volt per cell max"),
            ("BATT_LOW_VOLT", "Volt per cell low"),
            ("BATT_CRT_VOLT", "Volt per cell crit"),
            (
                "BATT_ARM_VOLT",
                "Volt per cell arm",
            ),  # lower priority, less commonly set, but can provide additional clues if available
            (self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell min"), "Volt per cell min"),
            # lowest priority, but can be a last resort for detection
        ]

        # Try each voltage parameter in priority order
        for param_name, voltage_type in voltage_params:
            if param_name not in fc_parameters:
                continue

            try:
                total_voltage = float(fc_parameters[param_name])
            except (ValueError, TypeError):
                continue

            if total_voltage <= 0:
                continue

            # Check if current chemistry is consistent with this parameter
            if current_chemistry and current_chemistry in BatteryCell.chemistries():
                score = BatteryCell.chemistry_voltage_score(current_chemistry, total_voltage, voltage_type)
                if isnan(score):
                    logging_warning(
                        _("Current chemistry %s does not have valid volt per cell for %s, ignoring current chemistry"),
                        current_chemistry,
                        voltage_type,
                    )
                    continue
                # If current chemistry gives acceptable results (<40% error), keep it
                # This very conservative threshold prevents changing chemistry unless clearly wrong
                if score < 0.40:
                    return None  # Keep current chemistry

            result = BatteryCell.best_chemistry_for_voltage(total_voltage, voltage_type)
            if result is not None:
                return result

        return None

    def _estimate_cells_from_voltage_param_default(
        self, param_name: str, param_value: float, volt_per_cell_spec: str, chemistry: str
    ) -> int | None:
        """
        Estimate cell count from a voltage parameter using the chemistry-specific default per-cell voltages.

        Args:
            param_name: Name of the parameter for logging
            param_value: Value of the voltage parameter
            volt_per_cell_spec: Battery specification name (e.g., "Volt per cell max")
            chemistry: Battery chemistry to use for default per-cell voltages

        Returns:
            Estimated cell count or None if estimation failed

        """
        # Get default per-cell voltage for this chemistry and spec
        volt_per_cell = BatteryCell.recommended_cell_voltage(chemistry, volt_per_cell_spec)
        if isnan(volt_per_cell) or volt_per_cell <= 0:
            logging_error(_("No recommended voltage for %s %s"), chemistry, volt_per_cell_spec)
            return None

        try:
            voltage = float(param_value)
            if voltage <= 0:
                logging_warning(_("Voltage value for %s is zero or invalid: %s"), param_name, param_value)
                return None
            estimated_cells = round(voltage / volt_per_cell)
            # Validate reasonable range
            if 1 <= estimated_cells <= 50:  # Reasonable range for battery packs
                return estimated_cells
            logging_warning(_("Estimated cell count %d from %s seems unreasonable"), estimated_cells, param_name)
        except (ValueError, TypeError) as e:
            logging_error(_("Error processing %s parameter: %s"), param_name, str(e))
        return None

    def _estimate_battery_cell_count(self, fc_parameters: dict[str, float], chemistry: str = BATTERY_DEFAULT_CHEMISTRY) -> int:
        """
        Estimate battery cell count from voltage parameters.

        Uses Q_M_BAT_VOLT_MAX/MOT_BAT_VOLT_MAX, BATT_LOW_VOLT, BATT_CRT_VOLT, BATT_ARM_VOLT, or
        Q_M_BAT_VOLT_MIN/MOT_BAT_VOLT_MIN
        along with default volt-per-cell values for the given chemistry to estimate the number of cells.

        Args:
            fc_parameters: Dictionary of flight controller parameters
            chemistry: Battery chemistry to use for default per-cell voltages

        """
        # Try to estimate cell count from available voltage parameters
        # Priority: Q_M_BAT_VOLT_MAX/MOT_BAT_VOLT_MAX > BATT_LOW_VOLT > BATT_CRT_VOLT > BATT_ARM_VOLT >
        # Q_M_BAT_VOLT_MIN/MOT_BAT_VOLT_MIN
        estimated_cells = None

        max_voltage_parameter = self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell max")
        if max_voltage_parameter:
            estimated_cells = self._estimate_cells_from_voltage_param_default(
                max_voltage_parameter, fc_parameters[max_voltage_parameter], "Volt per cell max", chemistry
            )

        if estimated_cells is None and "BATT_LOW_VOLT" in fc_parameters:
            estimated_cells = self._estimate_cells_from_voltage_param_default(
                "BATT_LOW_VOLT", fc_parameters["BATT_LOW_VOLT"], "Volt per cell low", chemistry
            )

        if estimated_cells is None and "BATT_CRT_VOLT" in fc_parameters:
            estimated_cells = self._estimate_cells_from_voltage_param_default(
                "BATT_CRT_VOLT", fc_parameters["BATT_CRT_VOLT"], "Volt per cell crit", chemistry
            )

        # lower prio, because less often used
        if estimated_cells is None and "BATT_ARM_VOLT" in fc_parameters:
            estimated_cells = self._estimate_cells_from_voltage_param_default(
                "BATT_ARM_VOLT", fc_parameters["BATT_ARM_VOLT"], "Volt per cell arm", chemistry
            )

        min_voltage_parameter = self._get_motor_battery_voltage_parameter(fc_parameters, "Volt per cell min")
        if estimated_cells is None and min_voltage_parameter:
            estimated_cells = self._estimate_cells_from_voltage_param_default(
                min_voltage_parameter, fc_parameters[min_voltage_parameter], "Volt per cell min", chemistry
            )

        # Sparse imported parameter files may not contain any battery voltage values because
        # those values are already present in the selected vehicle template. Preserve the
        # template's validated cell count instead of destroying its battery specifications.
        if estimated_cells is None:
            cell_path = ("Battery", "Specifications", "Number of cells")
            try:
                existing_cells = int(float(str(self.get_component_value(cell_path))))
            except (ValueError, TypeError):
                existing_cells = 0

            if cell_path in ComponentDataModelValidation.VALIDATION_RULES:
                _type, (min_cells, max_cells), _doc = ComponentDataModelValidation.VALIDATION_RULES[cell_path]
                if min_cells <= existing_cells <= max_cells:
                    return existing_cells

            logging_error(_("All volt per cell values are zero or invalid; cannot estimate battery cell count"))
            return 0

        # Validate and set the estimated cell count
        cell_path = ("Battery", "Specifications", "Number of cells")
        if cell_path in ComponentDataModelValidation.VALIDATION_RULES:
            _type, (min_cells, max_cells), _doc = ComponentDataModelValidation.VALIDATION_RULES[cell_path]
            if min_cells <= estimated_cells <= max_cells:
                self.set_component_value(cell_path, estimated_cells)
                return estimated_cells
            logging_error(
                _("Estimated battery cell count %s is out of valid range (%d to %d)"),
                estimated_cells,
                min_cells,
                max_cells,
            )
        return 0

    def _set_motor_poles_from_fc_parameters(self, fc_parameters: dict[str, float]) -> None:
        """Process motor parameters and update the data model."""
        poles = 0.0
        fw_type = str(self.get_component_value(("Flight Controller", "Firmware", "Type")) or "")
        pwm_type_param = get_motor_pwm_type_param_name(fw_type)
        if pwm_type_param in fc_parameters:
            mot_pwm_type_str = str(int(fc_parameters[pwm_type_param]))
            esc_conn_sub = get_esc_connection_sub_dict(fw_type)
            entry = esc_conn_sub.get(mot_pwm_type_str)
            esc_to_fc = entry.get("ESC_to_FC") if entry is not None else None
            is_dshot = (
                entry is not None
                and isinstance(esc_to_fc, dict)
                and ("same_as_FC_to_ESC",) in esc_to_fc
                and isinstance(entry.get("type"), tuple)
                and entry["type"] == PWM_OUT_PORTS
            )
            if is_dshot:
                if fc_parameters.get("SERVO_BLH_POLES"):  # DShot ESCs
                    poles = fc_parameters["SERVO_BLH_POLES"]
            elif fc_parameters.get("SERVO_FTW_MASK") and fc_parameters.get("SERVO_FTW_POLES"):
                poles = fc_parameters["SERVO_FTW_POLES"]  # FETtec ESCs
            elif fc_parameters.get("ESC_HW_POLES"):
                poles = fc_parameters["ESC_HW_POLES"]  # Hobbywing ESCs
        if poles:
            self.set_component_value(("Motors", "Specifications", "Poles"), poles)
