"""
Parameter upgrade mappings and functions for ArduPilot firmware version transitions.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import re
from logging import warning as logging_warning

from packaging.version import InvalidVersion, Version

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict

# Upgrade parameter names for ArduPilot 4.6 firmware (name-only renames, same units)
PARAM_UPGRADE_DICT_46: dict[str, str] = {
    "GPS_CAN_NODEID1": "GPS1_CAN_NODEID",
    "GPS_CAN_NODEID2": "GPS2_CAN_NODEID",
    "GPS_COM_PORT": "GPS1_COM_PORT",
    "GPS_COM_PORT2": "GPS2_COM_PORT",
    "GPS_DELAY_MS": "GPS1_DELAY_MS",
    "GPS_DELAY_MS2": "GPS2_DELAY_MS",
    "GPS_GNSS_MODE": "GPS1_GNSS_MODE",
    "GPS_GNSS_MODE2": "GPS2_GNSS_MODE",
    "GPS_MB1_TYPE": "GPS1_MB_TYPE",
    "GPS_MB2_TYPE": "GPS2_MB_TYPE",
    "GPS_POS1_X": "GPS1_POS_X",
    "GPS_POS1_Y": "GPS1_POS_Y",
    "GPS_POS1_Z": "GPS1_POS_Z",
    "GPS_POS2_X": "GPS2_POS_X",
    "GPS_POS2_Y": "GPS2_POS_Y",
    "GPS_POS2_Z": "GPS2_POS_Z",
    "GPS_RATE_MS": "GPS1_RATE_MS",
    "GPS_RATE_MS2": "GPS2_RATE_MS",
    "GPS_TYPE": "GPS1_TYPE",
    "GPS_TYPE2": "GPS2_TYPE",
}

# Upgrade parameter names and values for ArduPilot 4.7 firmware.
# Tuple is (new_name, scale_factor). Scale factor converts old units to new units.
PARAM_UPGRADE_DICT_47: dict[str, tuple[str, float]] = {
    # name-only renames (same units, scale=1.0)
    "EK3_MAX_FLOW": ("EK3_FLOW_MAX", 1.0),
    "PHLD_BRAKE_RATE": ("PHLD_BRK_RATE", 1.0),
    "PSC_ACCZ_D_FF": ("PSC_D_ACC_D_FF", 1.0),
    "PSC_ACCZ_FF": ("PSC_D_ACC_FF", 1.0),
    "PSC_ACCZ_FLTD": ("PSC_D_ACC_FLTD", 1.0),
    "PSC_ACCZ_FLTE": ("PSC_D_ACC_FLTE", 1.0),
    "PSC_ACCZ_FLTT": ("PSC_D_ACC_FLTT", 1.0),
    "PSC_ACCZ_NEF": ("PSC_D_ACC_NEF", 1.0),
    "PSC_ACCZ_NTF": ("PSC_D_ACC_NTF", 1.0),
    "PSC_ACCZ_PDMX": ("PSC_D_ACC_PDMX", 1.0),
    "PSC_ACCZ_SMAX": ("PSC_D_ACC_SMAX", 1.0),
    "PSC_JERK_XY": ("PSC_NE_JERK", 1.0),
    "PSC_JERK_Z": ("PSC_D_JERK", 1.0),
    "PSC_POSXY_P": ("PSC_NE_POS_P", 1.0),
    "PSC_POSZ_P": ("PSC_D_POS_P", 1.0),
    "PSC_VELXY_D": ("PSC_NE_VEL_D", 1.0),
    "PSC_VELXY_FF": ("PSC_NE_VEL_FF", 1.0),
    "PSC_VELXY_FLTD": ("PSC_NE_VEL_FLTD", 1.0),
    "PSC_VELXY_FLTE": ("PSC_NE_VEL_FLTE", 1.0),
    "PSC_VELXY_I": ("PSC_NE_VEL_I", 1.0),
    "PSC_VELXY_P": ("PSC_NE_VEL_P", 1.0),
    "PSC_VELZ_D": ("PSC_D_VEL_D", 1.0),
    "PSC_VELZ_FF": ("PSC_D_VEL_FF", 1.0),
    "PSC_VELZ_FLTD": ("PSC_D_VEL_FLTD", 1.0),
    "PSC_VELZ_FLTE": ("PSC_D_VEL_FLTE", 1.0),
    "PSC_VELZ_I": ("PSC_D_VEL_I", 1.0),
    "PSC_VELZ_P": ("PSC_D_VEL_P", 1.0),
    "SYSID_MYGCS": ("MAV_GCS_SYSID", 1.0),
    "SYSID_THISMAV": ("MAV_SYSID", 1.0),
    "TELEM_DELAY": ("MAV_TELEM_DELAY", 1.0),
    "WPNAV_JERK": ("WP_JERK", 1.0),
    "WPNAV_RFND_USE": ("WP_RFND_USE", 1.0),
    "WPNAV_TER_MARGIN": ("WP_TER_MARGIN", 1.0),
    # renames with /100 scaling (cm→m, cm/s→m/s, centideg→deg, cm/s²→m/s², etc.)
    "ANGLE_MAX": ("ATC_ANGLE_MAX", 0.01),
    "ATC_ACCEL_P_MAX": ("ATC_ACC_P_MAX", 0.01),
    "ATC_ACCEL_R_MAX": ("ATC_ACC_R_MAX", 0.01),
    "ATC_ACCEL_Y_MAX": ("ATC_ACC_Y_MAX", 0.01),
    "ATC_SLEW_YAW": ("ATC_RATE_WPY_MAX", 0.01),
    "AVOID_ANGLE_MAX": ("AVOID_ANG_MAX", 0.01),
    "CIRCLE_RADIUS": ("CIRCLE_RADIUS_M", 0.01),
    "LAND_ALT_LOW": ("LAND_ALT_LOW_M", 0.01),
    "LAND_SPEED": ("LAND_SPD_MS", 0.01),
    "LAND_SPEED_HIGH": ("LAND_SPD_HIGH_MS", 0.01),
    "LOIT_ACC_MAX": ("LOIT_ACC_MAX_M", 0.01),
    "LOIT_BRK_ACCEL": ("LOIT_BRK_ACC_M", 0.01),
    "LOIT_BRK_JERK": ("LOIT_BRK_JRK_M", 0.01),
    "LOIT_SPEED": ("LOIT_SPEED_MS", 0.01),
    "PHLD_BRAKE_ANGLE": ("PHLD_BRK_ANGLE", 0.01),
    "PILOT_ACCEL_Z": ("PILOT_ACC_Z", 0.01),
    "PILOT_SPEED_DN": ("PILOT_SPD_DN", 0.01),
    "PILOT_SPEED_UP": ("PILOT_SPD_UP", 0.01),
    "PILOT_TKOFF_ALT": ("PILOT_TKO_ALT_M", 0.01),
    "PSC_VELXY_IMAX": ("PSC_NE_VEL_IMAX", 0.01),
    "PSC_VELZ_IMAX": ("PSC_D_VEL_IMAX", 0.01),
    "RNGFND1_GNDCLEAR": ("RNGFND1_GNDCLR", 0.01),
    "RNGFND1_MAX_CM": ("RNGFND1_MAX", 0.01),
    "RNGFND1_MIN_CM": ("RNGFND1_MIN", 0.01),
    "RNGFND2_GNDCLEAR": ("RNGFND2_GNDCLR", 0.01),
    "RNGFND2_MAX_CM": ("RNGFND2_MAX", 0.01),
    "RNGFND2_MIN_CM": ("RNGFND2_MIN", 0.01),
    "RNGFND3_GNDCLEAR": ("RNGFND3_GNDCLR", 0.01),
    "RNGFND3_MAX_CM": ("RNGFND3_MAX", 0.01),
    "RNGFND3_MIN_CM": ("RNGFND3_MIN", 0.01),
    "RNGFND4_GNDCLEAR": ("RNGFND4_GNDCLR", 0.01),
    "RNGFND4_MAX_CM": ("RNGFND4_MAX", 0.01),
    "RNGFND4_MIN_CM": ("RNGFND4_MIN", 0.01),
    "RNGFND5_GNDCLEAR": ("RNGFND5_GNDCLR", 0.01),
    "RNGFND5_MAX_CM": ("RNGFND5_MAX", 0.01),
    "RNGFND5_MIN_CM": ("RNGFND5_MIN", 0.01),
    "RNGFND6_GNDCLEAR": ("RNGFND6_GNDCLR", 0.01),
    "RNGFND6_MAX_CM": ("RNGFND6_MAX", 0.01),
    "RNGFND6_MIN_CM": ("RNGFND6_MIN", 0.01),
    "RNGFND7_GNDCLEAR": ("RNGFND7_GNDCLR", 0.01),
    "RNGFND7_MAX_CM": ("RNGFND7_MAX", 0.01),
    "RNGFND7_MIN_CM": ("RNGFND7_MIN", 0.01),
    "RNGFND8_GNDCLEAR": ("RNGFND8_GNDCLR", 0.01),
    "RNGFND8_MAX_CM": ("RNGFND8_MAX", 0.01),
    "RNGFND8_MIN_CM": ("RNGFND8_MIN", 0.01),
    "RNGFND9_GNDCLEAR": ("RNGFND9_GNDCLR", 0.01),
    "RNGFND9_MAX_CM": ("RNGFND9_MAX", 0.01),
    "RNGFND9_MIN_CM": ("RNGFND9_MIN", 0.01),
    "RNGFNDA_GNDCLEAR": ("RNGFNDA_GNDCLR", 0.01),
    "RNGFNDA_MAX_CM": ("RNGFNDA_MAX", 0.01),
    "RNGFNDA_MIN_CM": ("RNGFNDA_MIN", 0.01),
    "RTL_ALT": ("RTL_ALT_M", 0.01),
    "RTL_ALT_FINAL": ("RTL_ALT_FINAL_M", 0.01),
    "RTL_CLIMB_MIN": ("RTL_CLIMB_MIN_M", 0.01),
    "RTL_SPEED": ("RTL_SPEED_MS", 0.01),
    "WPNAV_ACCEL": ("WP_ACC", 0.01),
    "WPNAV_ACCEL_C": ("WP_ACC_CNR", 0.01),
    "WPNAV_ACCEL_Z": ("WP_ACC_Z", 0.01),
    "WPNAV_RADIUS": ("WP_RADIUS_M", 0.01),
    "WPNAV_SPEED": ("WP_SPD", 0.01),
    "WPNAV_SPEED_DN": ("WP_SPD_DN", 0.01),
    "WPNAV_SPEED_UP": ("WP_SPD_UP", 0.01),
    # PSC_ACCZ → PSC_D_ACC: P, I and D scale by /10, IMAX by /1000
    "PSC_ACCZ_P": ("PSC_D_ACC_P", 0.1),
    "PSC_ACCZ_I": ("PSC_D_ACC_I", 0.1),
    "PSC_ACCZ_D": ("PSC_D_ACC_D", 0.1),
    "PSC_ACCZ_IMAX": ("PSC_D_ACC_IMAX", 0.001),
}


def _process_sr_parameter(
    name: str,
    par: Par,
) -> tuple[bool, str, Par]:
    """
    Process a single SR parameter for 4.7 upgrade.

    In ArduPilot 4.6 and earlier, the index n in SRn_ identifies the MAVLink
    channel (_gcs.chan_parameters[n] in Copter-4.6.3 Parameters.cpp:504-511),
    not the SERIALn port number. In ArduPilot 4.7, _chan[n] is exposed as
    MAV(n+1)_ (GCS.cpp:82-87), so SRn_ maps directly to MAV(n+1)_.

    Args:
        name: Parameter name (e.g., "SR0_RAW_SENS")
        par: Parameter object

    Returns:
        Tuple of (is_sr_param, new_name, new_par)

    """
    # Match SR{channel}_{suffix} pattern
    match = re.match(r"^SR(\d+)_(.+)$", name)
    if not match:
        return False, "", par

    mav_index = int(match.group(1)) + 1
    sr_suffix = match.group(2)
    return True, f"MAV{mav_index}_{sr_suffix}", par


def upgrade_file_parameters_46(file_parameters: dict[str, ParDict]) -> None:
    """
    Upgrade parameter names in-place for ArduPilot 4.6 firmware.

    Renames parameters according to PARAM_UPGRADE_DICT_46. All values and
    comments are preserved unchanged.

    Args:
        file_parameters: Mapping of filename to ParDict, modified in-place.

    """
    logging_warning("Upgrading parameter names for ArduPilot 4.6 firmware...")
    for filename, params in file_parameters.items():
        upgraded: dict[str, Par] = {}
        for name, par in params.items():
            new_name = PARAM_UPGRADE_DICT_46.get(name, name)
            if name != new_name and new_name in params:
                # The already-upgraded new name already exists in the original file; skip this rename
                logging_warning(
                    _(
                        "Parameter collision in '%s': both old name '%s' and new name '%s' map to '%s'. "
                        "Keeping the already-upgraded entry."
                    ),
                    filename,
                    name,
                    new_name,
                    new_name,
                )
            else:
                upgraded[new_name] = par
        file_parameters[filename] = ParDict(upgraded)


def upgrade_file_parameters_47(file_parameters: dict[str, ParDict]) -> None:
    """
    Upgrade parameter names and values in-place for ArduPilot 4.7 firmware.

    Renames parameters according to PARAM_UPGRADE_DICT_47, applying the
    associated scale factor to each value. Stream rate parameters with the
    SRn_ prefix are remapped directly to MAV(n+1)_ regardless of
    SERIAL*_PROTOCOL configuration. Comments are preserved unchanged.

    Args:
        file_parameters: Mapping of filename to ParDict, modified in-place.

    """
    logging_warning("Upgrading parameter names and values for ArduPilot 4.7 firmware...")

    for filename, params in file_parameters.items():
        upgraded: dict[str, Par] = {}
        for name, par in params.items():
            if name in PARAM_UPGRADE_DICT_47:
                # Handle explicit parameter renames and scaling
                new_name, scale = PARAM_UPGRADE_DICT_47[name]
                if new_name in params:
                    # The already-upgraded new name already exists in the original file; skip this rename
                    logging_warning(
                        _(
                            "Parameter collision in '%s': both old name '%s' and already-present '%s' map to '%s'. "
                            "Keeping the already-upgraded entry."
                        ),
                        filename,
                        name,
                        new_name,
                        new_name,
                    )
                else:
                    upgraded[new_name] = Par(par.value * scale, par.comment)
            elif name.startswith("SERIAL") and name.endswith("_PROTOCOL"):
                # Preserve SERIAL*_PROTOCOL parameters unchanged
                upgraded[name] = par
            else:
                # Check if this is an SR parameter and process accordingly
                is_sr_param, new_name, new_par = _process_sr_parameter(name, par)

                if is_sr_param:
                    if new_name in params:
                        # The already-upgraded MAV param already exists in the original file; skip the SR rename
                        logging_warning(
                            _(
                                "Parameter collision in '%s': both SR param '%s' and already-present '%s'. "
                                "Keeping the already-upgraded entry."
                            ),
                            filename,
                            name,
                            new_name,
                        )
                    else:
                        upgraded[new_name] = new_par
                else:
                    # Non-SR, non-upgrade parameters - keep unchanged
                    upgraded[name] = par

        file_parameters[filename] = ParDict(upgraded)


def upgrade_parameters_for_firmware_version(
    parameter_files_version_str: str,
    flight_controller_version_str: str,
    file_parameters: dict[str, ParDict],
) -> set[str]:
    """
    Upgrade parameters from parameter files version to flight controller version.

    Applies appropriate parameter upgrades by comparing parameter files version with
    FC version. Only upgrades that bridge the version gap are applied.
    Handles empty/invalid version strings gracefully with warnings.

    Args:
        parameter_files_version_str: Parameter files firmware version string (may be empty)
        flight_controller_version_str: Flight controller firmware version string (may be empty)
        file_parameters: File parameters dict to upgrade in-place

    Returns:
        Names of the files whose content changed and therefore must be saved to disk

    """
    # Validate that both version strings are non-empty
    if not parameter_files_version_str:
        logging_warning(
            _(
                "Parameter files firmware version is unknown. Parameter file upgrades will be skipped. "
                "Please ensure the parameter files match the target flight controller firmware version."
            )
        )
        return set()

    if not flight_controller_version_str:
        logging_warning(
            _(
                "Flight controller firmware version is unknown. Parameter file upgrades will be skipped. "
                "Please ensure the parameter files match the target flight controller firmware version."
            )
        )
        return set()

    try:
        param_fw_version = Version(parameter_files_version_str)
        fc_fw_version = Version(flight_controller_version_str)
    except InvalidVersion:
        logging_warning(
            _("Invalid firmware version string(s): param_files='%s', fc='%s'. Parameter upgrades will be skipped."),
            parameter_files_version_str,
            flight_controller_version_str,
        )
        return set()

    original = {filename: ParDict(params) for filename, params in file_parameters.items()}

    # Only upgrade if FC is newer than parameter files
    if fc_fw_version > param_fw_version:
        # Apply 4.6 upgrade if files are older than 4.6 but FC is 4.6 or newer
        if param_fw_version < Version("4.6") <= fc_fw_version:
            upgrade_file_parameters_46(file_parameters)

        # Apply 4.7 upgrade if files are older than 4.7 but FC is 4.7 or newer
        if param_fw_version < Version("4.7") <= fc_fw_version:
            upgrade_file_parameters_47(file_parameters)

    return {filename for filename, params in file_parameters.items() if params != original[filename]}
