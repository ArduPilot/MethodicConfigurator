#!/usr/bin/env python3

"""
Behavior-driven tests for ArduPilot parameter upgrade functionality.

This module contains comprehensive tests for firmware version parameter migrations,
including 4.6 GPS renames and 4.7+ parameter name/value transformations.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_upgrade import (
    PARAM_UPGRADE_DICT_46,
    PARAM_UPGRADE_DICT_47,
    _process_sr_parameter,
    build_sr_to_mav_mapping,
    upgrade_file_parameters_46,
    upgrade_file_parameters_47,
    upgrade_parameters_for_firmware_version,
)

# pylint: disable=redefined-outer-name, too-many-lines


@pytest.mark.parametrize(
    ("source_version", "target_version", "gps_name", "land_name", "land_value"),
    [
        ("4.5.9", "4.6", "GPS1_TYPE", "LAND_SPEED", 150.0),
        ("4.6", "4.7", "GPS_TYPE", "LAND_SPD_MS", 1.5),
        ("4.7", "4.8", "GPS_TYPE", "LAND_SPEED", 150.0),
        ("4.6", "4.6.1", "GPS_TYPE", "LAND_SPEED", 150.0),
        ("4.7", "4.7.1", "GPS_TYPE", "LAND_SPEED", 150.0),
    ],
)
def test_only_migrations_crossed_by_the_version_gap_are_applied(
    source_version: str, target_version: str, gps_name: str, land_name: str, land_value: float
) -> None:
    """
    Firmware version boundaries determine which legacy entries are migrated.

    GIVEN: A file retaining legacy GPS and landing-speed entries at a known version
    WHEN: It is upgraded across a release or within the same release series
    THEN: Only migrations newer than the source and reached by the target are applied.
    """
    parameters = {"tuning.param": ParDict({"GPS_TYPE": Par(2, "GPS"), "LAND_SPEED": Par(150, "landing speed")})}

    upgrade_parameters_for_firmware_version(source_version, target_version, parameters)

    assert set(parameters["tuning.param"]) == {gps_name, land_name}
    assert parameters["tuning.param"][gps_name] == Par(2, "GPS")
    assert parameters["tuning.param"][land_name].value == pytest.approx(land_value)
    assert parameters["tuning.param"][land_name].comment == "landing speed"


@pytest.mark.parametrize(
    ("versions", "old_name", "new_name", "conflict_description"),
    [
        (("4.5", "4.6"), "GPS_TYPE", "GPS1_TYPE", "both old name 'GPS_TYPE' and new name 'GPS1_TYPE' map to 'GPS1_TYPE'"),
        (
            ("4.6", "4.7"),
            "PSC_ACCZ_P",
            "PSC_D_ACC_P",
            "both old name 'PSC_ACCZ_P' and already-present 'PSC_D_ACC_P' map to 'PSC_D_ACC_P'",
        ),
        (
            ("4.6", "4.7"),
            "RNGFND1_MAX_CM",
            "RNGFND1_MAX",
            "both old name 'RNGFND1_MAX_CM' and already-present 'RNGFND1_MAX' map to 'RNGFND1_MAX'",
        ),
        (("4.6", "4.7"), "SR0_EXTRA1", "MAV1_EXTRA1", "both SR param 'SR0_EXTRA1' and already-present 'MAV1_EXTRA1'"),
    ],
)
def test_collision_warnings_identify_the_file_and_preserved_parameter(
    versions: tuple[str, str],
    old_name: str,
    new_name: str,
    conflict_description: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Users can locate a migration collision and see which entry was retained.

    GIVEN: An already-upgraded entry followed by a conflicting legacy entry
    WHEN: A firmware migration processes the file
    THEN: The new entry wins and a warning identifies the file and both conflicting names.
    """
    parameters = {
        "tuning.param": ParDict(
            {new_name: Par(7, "keep this tuning"), old_name: Par(100, "legacy tuning"), "SERIAL0_PROTOCOL": Par(2)}
        )
    }

    upgrade_parameters_for_firmware_version(*versions, parameters)

    assert old_name not in parameters["tuning.param"]
    assert parameters["tuning.param"][new_name] == Par(7, "keep this tuning")
    messages = [record.getMessage() for record in caplog.records if "collision" in record.getMessage().lower()]
    assert messages == [f"Parameter collision in 'tuning.param': {conflict_description}. Keeping the already-upgraded entry."]


@pytest.mark.parametrize(("source_version", "target_version"), [("invalid-source", "4.7"), ("4.6", "invalid-target")])
def test_invalid_version_warnings_identify_both_versions_without_changing_tuning(
    source_version: str, target_version: str, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Invalid version diagnostics identify the inputs that prevented migration.

    GIVEN: An invalid source or target firmware version
    WHEN: A migration is requested
    THEN: The warning includes both versions and the original tuning remains unchanged.
    """
    original = ParDict({"GPS_TYPE": Par(2, "GPS"), "LAND_SPEED": Par(150, "landing speed")})
    parameters = {"tuning.param": ParDict(original)}

    upgrade_parameters_for_firmware_version(source_version, target_version, parameters)

    assert parameters["tuning.param"] == original
    assert caplog.messages == [
        (
            f"Invalid firmware version string(s): param_files='{source_version}', fc='{target_version}'. "
            "Parameter upgrades will be skipped."
        )
    ]


@pytest.mark.parametrize(
    ("source_version", "target_version", "missing_version"),
    [
        ("", "4.7", "Parameter files"),
        ("4.6", "", "Flight controller"),
    ],
)
def test_unknown_firmware_version_warns_that_upgrades_are_skipped(
    source_version: str, target_version: str, missing_version: str, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Explain why a firmware migration cannot safely proceed.

    GIVEN: An unknown source or flight-controller firmware version
    WHEN: The parameter upgrade is requested
    THEN: The warning identifies the missing version and tells the user to verify compatibility
    AND: The original parameters remain unchanged
    """
    original = ParDict({"GPS_TYPE": Par(2, "GPS"), "LAND_SPEED": Par(150, "landing speed")})
    parameters = {"tuning.param": ParDict(original)}

    upgrade_parameters_for_firmware_version(source_version, target_version, parameters)

    assert parameters["tuning.param"] == original
    assert caplog.messages == [
        (
            f"{missing_version} firmware version is unknown. Parameter file upgrades will be skipped. "
            "Please ensure the parameter files match the target flight controller firmware version."
        )
    ]


@pytest.mark.parametrize(
    ("upgrade", "expected_notice"),
    [
        (upgrade_file_parameters_46, "Upgrading parameter names for ArduPilot 4.6 firmware..."),
        (upgrade_file_parameters_47, "Upgrading parameter names and values for ArduPilot 4.7 firmware..."),
    ],
)
def test_upgrade_reports_the_migration_being_applied(
    upgrade: Callable[[dict[str, ParDict]], None], expected_notice: str, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Users can identify which migration was applied to their parameter files.

    GIVEN: A parameter file ready for a firmware migration
    WHEN: The migration runs
    THEN: Its firmware version and migration scope are reported
    """
    parameters = {"tuning.param": ParDict({"UNRELATED": Par(1)})}

    upgrade(parameters)

    assert caplog.messages == [expected_notice]
    assert parameters["tuning.param"] == ParDict({"UNRELATED": Par(1)})


def test_mavlink_ports_are_deduplicated_and_sorted_numerically_across_files() -> None:
    """
    MAV stream names follow numeric port order regardless of file order.

    GIVEN: Unordered ports including a duplicate MAVLink port in another file
    WHEN: Stream prefixes are mapped for migration
    THEN: Each MAVLink port receives one index and non-MAVLink ports are excluded.
    """
    parameters = {
        "radio.param": ParDict({"SERIAL10_PROTOCOL": Par(2), "SERIAL2_PROTOCOL": Par(1)}),
        "defaults.param": ParDict({"SERIAL2_PROTOCOL": Par(1), "SERIAL0_PROTOCOL": Par(2), "SERIAL1_PROTOCOL": Par(3)}),
    }

    mapping, ports = build_sr_to_mav_mapping(parameters)

    assert mapping == {"SR0_": "MAV1_", "SR2_": "MAV2_", "SR10_": "MAV3_"}
    assert ports == {0, 2, 10}


@pytest.mark.parametrize(
    ("name", "mapping", "ports", "expected_is_sr_param"),
    [
        ("NOT_A_STREAM_RATE", {}, set(), False),
        ("SR3_RAW_SENS", {}, set(), True),
    ],
)
def test_stream_rate_processing_returns_no_target_when_not_remapped(
    name: str, mapping: dict[str, str], ports: set[int], expected_is_sr_param: bool
) -> None:
    """Given an unrelated or disabled SR parameter, report that no target parameter exists."""
    is_sr_param, _, new_par = _process_sr_parameter(name, Par(1), mapping, ports)

    assert is_sr_param is expected_is_sr_param
    assert new_par is None


@pytest.fixture
def sample_parameters_45() -> dict[str, ParDict]:
    """
    Fixture providing parameter files from firmware 4.5.

    Includes GPS parameters with old naming convention that need upgrading to 4.6+
    """
    return {
        "00_default.param": ParDict(
            {
                "GPS_TYPE": Par(1.0, "GPS type"),
                "GPS_TYPE2": Par(1.0, "Secondary GPS type"),
                "GPS_COM_PORT": Par(3.0, "GPS serial port"),
                "GPS_COM_PORT2": Par(4.0, "Secondary GPS serial port"),
                "GPS_DELAY_MS": Par(0.0, "GPS delay"),
                "GPS_DELAY_MS2": Par(10.0, "Secondary GPS delay"),
                "GPS_GNSS_MODE": Par(3.0, "GPS GNSS mode"),
                "GPS_GNSS_MODE2": Par(3.0, "Secondary GPS GNSS mode"),
                "GPS_RATE_MS": Par(200.0, "GPS rate"),
                "GPS_RATE_MS2": Par(200.0, "Secondary GPS rate"),
                "GPS_CAN_NODEID1": Par(0.0, "GPS CAN node ID 1"),
                "GPS_CAN_NODEID2": Par(0.0, "GPS CAN node ID 2"),
                "OTHER_PARAM": Par(42.0, "Should remain unchanged"),
            }
        ),
    }


@pytest.fixture
def sample_parameters_46() -> dict[str, ParDict]:
    """
    Fixture providing parameter files from firmware 4.6.

    Includes upgraded GPS parameters with new naming convention.
    """
    return {
        "00_default.param": ParDict(
            {
                "GPS1_TYPE": Par(1.0, "GPS type"),
                "GPS2_TYPE": Par(1.0, "Secondary GPS type"),
                "GPS1_COM_PORT": Par(3.0, "GPS serial port"),
                "GPS2_COM_PORT": Par(4.0, "Secondary GPS serial port"),
                "GPS1_DELAY_MS": Par(0.0, "GPS delay"),
                "GPS2_DELAY_MS": Par(10.0, "Secondary GPS delay"),
                "PSC_VELXY_D": Par(10.0, "XY velocity damping"),
                "PSC_VELZ_D": Par(5.0, "Z velocity damping"),
                "OTHER_PARAM": Par(42.0, "Should remain unchanged"),
            }
        ),
    }


@pytest.fixture
def sample_parameters_46_with_scaling() -> dict[str, ParDict]:
    """
    Fixture providing parameter files from firmware 4.6 with parameters that need scaling for 4.7.

    Includes PSC and other parameters that have different units in 4.7.
    Uses default SERIAL*_PROTOCOL configuration with MAVLink on SERIAL0 and SERIAL1.
    """
    return {
        "00_default.param": ParDict(
            {
                "GPS1_TYPE": Par(1.0, "GPS type"),
                # PSC_ACCZ parameters that scale by 0.1 for P/I/D, 0.001 for IMAX
                "PSC_ACCZ_P": Par(2.0, "Altitude P gain in cm/s²"),
                "PSC_ACCZ_I": Par(1.5, "Altitude I gain"),
                "PSC_ACCZ_IMAX": Par(500.0, "Altitude I max"),
                "PSC_ACCZ_D": Par(0.5, "Altitude D gain"),
                # Other 4.7 renames with /100 scaling (cm → m)
                "LAND_SPEED": Par(100.0, "Land speed in cm/s"),
                "RTL_ALT": Par(1500.0, "RTL altitude in cm"),
                "WPNAV_SPEED": Par(500.0, "Waypoint speed in cm/s"),
                # Stream rates with SR prefix (default mapping: SR0 and SR1 are MAVLink ports)
                "SERIAL0_PROTOCOL": Par(2.0, "Serial 0 protocol: MAVLink2"),
                "SERIAL1_PROTOCOL": Par(1.0, "Serial 1 protocol: MAVLink1"),
                "SERIAL2_PROTOCOL": Par(0.0, "Serial 2 protocol: Disabled"),
                "SERIAL3_PROTOCOL": Par(0.0, "Serial 3 protocol: Disabled"),
                "SR0_RAW_SENS": Par(2.0, "Raw sensors rate"),
                "SR1_EXTRA1": Par(2.0, "Secondary extra1 data rate"),
                "SR4_EXTRA1": Par(2.0, "Tertiary extra1 port 4 exceeds MAV4"),
                "OTHER_PARAM": Par(42.0, "Should remain unchanged"),
            }
        ),
    }


@pytest.fixture
def sample_parameters_46_with_mavlink_on_serial2_and_4() -> dict[str, ParDict]:
    """
    Fixture providing parameter files with MAVLink on SERIAL2 and SERIAL4 (non-sequential).

    Tests dynamic mapping: SR2 → MAV1, SR4 → MAV2
    """
    return {
        "00_default.param": ParDict(
            {
                "SERIAL0_PROTOCOL": Par(0.0, "Serial 0 protocol: Disabled"),
                "SERIAL1_PROTOCOL": Par(3.0, "Serial 1 protocol: GPS"),
                "SERIAL2_PROTOCOL": Par(2.0, "Serial 2 protocol: MAVLink2"),
                "SERIAL3_PROTOCOL": Par(3.0, "Serial 3 protocol: GPS"),
                "SERIAL4_PROTOCOL": Par(1.0, "Serial 4 protocol: MAVLink1"),
                "SR2_EXT_STAT": Par(2.0, "Extended status rate on SERIAL2"),
                "SR4_RAW_SENS": Par(4.0, "Raw sensors rate on SERIAL4"),
                "SR3_EXTRA1": Par(2.0, "Extra 1 data (should not be remapped)"),
            }
        ),
    }


class TestParameterUpgrade46:
    """Test parameter upgrade for firmware 4.6 (GPS naming updates)."""

    def test_user_can_upgrade_gps_parameters_to_4_6_naming(self, sample_parameters_45) -> None:
        """
        User GPS parameters are upgraded from 4.5 to 4.6 naming convention.

        GIVEN: Parameter files with old GPS_TYPE, GPS_COM_PORT, etc. naming
        WHEN: upgrade_file_parameters_46 is called
        THEN: Parameters are renamed to GPS1_TYPE, GPS1_COM_PORT, etc.
        AND: Parameter values and comments remain unchanged
        """
        # Arrange: Create parameters with old naming
        params = sample_parameters_45.copy()

        # Act: Upgrade parameters to 4.6
        upgrade_file_parameters_46(params)

        # Assert: Parameters renamed correctly (new names present)
        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS2_TYPE" in params["00_default.param"]
        assert "GPS1_COM_PORT" in params["00_default.param"]
        assert "GPS2_COM_PORT" in params["00_default.param"]
        assert "GPS1_DELAY_MS" in params["00_default.param"]
        assert "GPS2_DELAY_MS" in params["00_default.param"]

        # Assert: Old parameter names are removed
        assert "GPS_TYPE" not in params["00_default.param"]
        assert "GPS_TYPE2" not in params["00_default.param"]
        assert "GPS_COM_PORT" not in params["00_default.param"]
        assert "GPS_COM_PORT2" not in params["00_default.param"]
        assert "GPS_DELAY_MS" not in params["00_default.param"]
        assert "GPS_DELAY_MS2" not in params["00_default.param"]

    def test_gps_parameter_values_preserved_during_4_6_upgrade(self, sample_parameters_45) -> None:
        """
        GPS parameter values are preserved during 4.6 upgrade.

        GIVEN: Parameters with GPS values and comments
        WHEN: upgrade_file_parameters_46 is called
        THEN: Values remain identical, only names change
        """
        # Arrange
        params = sample_parameters_45.copy()
        original_value = params["00_default.param"]["GPS_TYPE"].value
        original_comment = params["00_default.param"]["GPS_TYPE"].comment

        # Act
        upgrade_file_parameters_46(params)

        # Assert
        assert params["00_default.param"]["GPS1_TYPE"].value == original_value
        assert params["00_default.param"]["GPS1_TYPE"].comment == original_comment

    def test_non_gps_parameters_unchanged_during_4_6_upgrade(self, sample_parameters_45) -> None:
        """
        Non-GPS parameters are unchanged during 4.6 upgrade.

        GIVEN: Parameters including GPS and non-GPS parameters
        WHEN: upgrade_file_parameters_46 is called
        THEN: Non-GPS parameters remain unchanged
        """
        # Arrange
        params = sample_parameters_45.copy()

        # Act
        upgrade_file_parameters_46(params)

        # Assert
        assert "OTHER_PARAM" in params["00_default.param"]
        assert params["00_default.param"]["OTHER_PARAM"].value == 42.0

    def test_all_gps_renames_from_dict_applied(self) -> None:
        """
        All GPS parameter renames from PARAM_UPGRADE_DICT_46 are applied.

        GIVEN: Parameters that need all possible 4.6 GPS renames
        WHEN: upgrade_file_parameters_46 is called
        THEN: All old GPS parameter names are replaced with new ones
        """
        # Arrange: Create parameters with all GPS rename keys
        all_gps_params = {}
        for old_name in PARAM_UPGRADE_DICT_46:
            all_gps_params[old_name] = Par(1.0, f"Test {old_name}")

        params = {"00_default.param": ParDict(all_gps_params)}

        # Act
        upgrade_file_parameters_46(params)

        # Assert: All old GPS names are gone and new names exist, with values preserved
        for old_name, new_name in PARAM_UPGRADE_DICT_46.items():
            assert old_name not in params["00_default.param"]
            assert new_name in params["00_default.param"]
            assert params["00_default.param"][new_name].value == pytest.approx(1.0)


class TestParameterUpgrade47:
    """Test parameter upgrade for firmware 4.7+ (comprehensive renames and scaling)."""

    def test_user_can_upgrade_parameters_to_4_7_naming(self, sample_parameters_46_with_scaling) -> None:
        """
        User parameters are upgraded from 4.6 to 4.7 naming convention with proper scaling.

        GIVEN: Parameter files with 4.6 naming and units (cm, cm/s, etc.)
        WHEN: upgrade_file_parameters_47 is called
        THEN: Parameters are renamed and values scaled to 4.7 units (m, m/s, etc.)
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert: PSC_ACCZ → PSC_D_ACC renamed (old names gone, new names present)
        assert "PSC_D_ACC_P" in params["00_default.param"]
        assert "PSC_D_ACC_I" in params["00_default.param"]
        assert "PSC_D_ACC_D" in params["00_default.param"]
        assert "PSC_ACCZ_P" not in params["00_default.param"]
        assert "PSC_ACCZ_I" not in params["00_default.param"]
        assert "PSC_ACCZ_D" not in params["00_default.param"]

        # Assert: Land/RTL/WP parameters renamed with /100 scaling (old names gone, new names present)
        assert "LAND_SPD_MS" in params["00_default.param"]
        assert "RTL_ALT_M" in params["00_default.param"]
        assert "WP_SPD" in params["00_default.param"]
        assert "LAND_SPEED" not in params["00_default.param"]
        assert "RTL_ALT" not in params["00_default.param"]
        assert "WPNAV_SPEED" not in params["00_default.param"]

    def test_psc_accz_p_i_scaling_by_0_1(self, sample_parameters_46_with_scaling) -> None:
        """
        PSC_ACCZ P and I parameters are scaled by 0.1 during 4.7 upgrade.

        GIVEN: PSC_ACCZ_P=2.0, PSC_ACCZ_I=1.5 from firmware 4.6
        WHEN: upgrade_file_parameters_47 is called
        THEN: PSC_D_ACC_P becomes 0.2, PSC_D_ACC_I becomes 0.15
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert
        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.2)
        assert params["00_default.param"]["PSC_D_ACC_I"].value == pytest.approx(0.15)

    def test_psc_accz_imax_scaling_by_0_001(self, sample_parameters_46_with_scaling) -> None:
        """
        PSC_ACCZ_IMAX parameter is scaled by 0.001 during 4.7 upgrade.

        GIVEN: PSC_ACCZ_IMAX=500.0 from firmware 4.6
        WHEN: upgrade_file_parameters_47 is called
        THEN: PSC_D_ACC_IMAX becomes 0.5, old name removed
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert
        assert params["00_default.param"]["PSC_D_ACC_IMAX"].value == pytest.approx(0.5)
        assert "PSC_ACCZ_IMAX" not in params["00_default.param"]

    def test_psc_accz_d_scaling_by_0_1(self, sample_parameters_46_with_scaling) -> None:
        """
        PSC_ACCZ_D parameter is scaled by 0.1, like P and I, during 4.7 upgrade.

        GIVEN: PSC_ACCZ_D=0.5 from firmware 4.6
        WHEN: upgrade_file_parameters_47 is called
        THEN: PSC_D_ACC_D becomes 0.05, old name removed
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert
        assert params["00_default.param"]["PSC_D_ACC_D"].value == pytest.approx(0.05)
        assert "PSC_ACCZ_D" not in params["00_default.param"]

    def test_cm_to_m_scaling_by_0_01(self, sample_parameters_46_with_scaling) -> None:
        """
        Parameters with cm units are scaled by 0.01 to convert to m during 4.7 upgrade.

        GIVEN: LAND_SPEED=100cm/s, RTL_ALT=1500cm, WPNAV_SPEED=500cm/s
        WHEN: upgrade_file_parameters_47 is called
        THEN: Values scaled: 100*0.01=1.0, 1500*0.01=15.0, 500*0.01=5.0
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert
        assert params["00_default.param"]["LAND_SPD_MS"].value == pytest.approx(1.0)
        assert params["00_default.param"]["RTL_ALT_M"].value == pytest.approx(15.0)
        assert params["00_default.param"]["WP_SPD"].value == pytest.approx(5.0)

    @pytest.mark.parametrize("instance", ["1", "A"])
    def test_user_keeps_rangefinder_distances_when_upgrading_to_4_7(self, instance: str) -> None:
        """
        Rangefinder distances keep their physical value when 4.7 renames them to metre parameters.

        GIVEN: A 4.6 project with rangefinder distances in centimetres for the first or the tenth (A) rangefinder
        WHEN: It is upgraded for a flight controller running 4.7
        THEN: RNGFNDn_MAX_CM, RNGFNDn_MIN_CM and RNGFNDn_GNDCLEAR become RNGFNDn_MAX, RNGFNDn_MIN and RNGFNDn_GNDCLR
        AND: The values are converted from centimetres to metres and the comments are preserved
        """
        # Arrange
        params = {
            "62_range_finder.param": ParDict(
                {
                    f"RNGFND{instance}_MAX_CM": Par(2200.0, "reliable maximum range"),
                    f"RNGFND{instance}_MIN_CM": Par(50.0, "reliable minimum range"),
                    f"RNGFND{instance}_GNDCLEAR": Par(10.0, "distance to the ground when landed"),
                }
            ),
        }

        # Act
        upgrade_parameters_for_firmware_version("4.6.3", "4.7.0", params)

        # Assert: Only the 4.7 names remain, with values in metres and comments preserved
        rangefinder = params["62_range_finder.param"]
        assert set(rangefinder) == {f"RNGFND{instance}_MAX", f"RNGFND{instance}_MIN", f"RNGFND{instance}_GNDCLR"}
        assert rangefinder[f"RNGFND{instance}_MAX"].value == pytest.approx(22.0)
        assert rangefinder[f"RNGFND{instance}_MIN"].value == pytest.approx(0.5)
        assert rangefinder[f"RNGFND{instance}_GNDCLR"].value == pytest.approx(0.1)
        assert rangefinder[f"RNGFND{instance}_GNDCLR"].comment == "distance to the ground when landed"

    @pytest.mark.parametrize(("source_version", "target_version"), [("4.7.0", "4.7.3"), ("4.6.3", "4.7.0")])
    def test_rangefinder_distances_already_in_metres_are_not_scaled_again(
        self, source_version: str, target_version: str
    ) -> None:
        """
        Rangefinder parameters that already use the 4.7 metre names are left unchanged.

        GIVEN: A rangefinder file that already uses RNGFND1_MAX, RNGFND1_MIN and RNGFND1_GNDCLR in metres
        WHEN: It is upgraded within 4.7, or goes through the 4.6 to 4.7 migration
        THEN: The names, values and comments are unchanged (the metre values are not divided by 100 again)
        """
        # Arrange
        metres = ParDict(
            {
                "RNGFND1_MAX": Par(22.0, "reliable maximum range"),
                "RNGFND1_MIN": Par(0.5, "reliable minimum range"),
                "RNGFND1_GNDCLR": Par(0.1, "distance to the ground when landed"),
            }
        )
        params = {"62_range_finder.param": ParDict(metres)}

        # Act
        upgrade_parameters_for_firmware_version(source_version, target_version, params)

        # Assert
        assert params["62_range_finder.param"] == metres

    @pytest.mark.parametrize(
        ("old_name", "old_value", "new_name", "new_value"),
        [
            ("WPNAV_ACCEL_C", 800.0, "WP_ACC_CNR", 8.0),
            ("AVOID_ANGLE_MAX", 1500.0, "AVOID_ANG_MAX", 15.0),
        ],
    )
    def test_user_keeps_corner_acceleration_and_avoidance_angle_when_upgrading_to_4_7(
        self, old_name: str, old_value: float, new_name: str, new_value: float
    ) -> None:
        """
        Waypoint corner acceleration and avoidance lean angle keep their physical value when 4.7 renames them.

        GIVEN: A 4.6 project with WPNAV_ACCEL_C in cm/s/s or AVOID_ANGLE_MAX in centidegrees
        WHEN: It is upgraded for a flight controller running 4.7
        THEN: The parameter is renamed to WP_ACC_CNR or AVOID_ANG_MAX
        AND: The value is converted to m/s/s or degrees and the comment is preserved
        """
        # Arrange
        params = {"00_default.param": ParDict({old_name: Par(old_value, "tuned for this vehicle")})}

        # Act
        upgrade_parameters_for_firmware_version("4.6.3", "4.7.0", params)

        # Assert: Only the 4.7 name remains, with the value in 4.7 units and the comment preserved
        assert set(params["00_default.param"]) == {new_name}
        assert params["00_default.param"][new_name].value == pytest.approx(new_value)
        assert params["00_default.param"][new_name].comment == "tuned for this vehicle"

    @pytest.mark.parametrize(("source_version", "target_version"), [("4.7.0", "4.7.3"), ("4.6.3", "4.7.0")])
    def test_corner_acceleration_and_avoidance_angle_in_4_7_units_are_not_scaled_again(
        self, source_version: str, target_version: str
    ) -> None:
        """
        Parameters that already use the 4.7 names WP_ACC_CNR and AVOID_ANG_MAX are left unchanged.

        GIVEN: A file that already uses WP_ACC_CNR in m/s/s and AVOID_ANG_MAX in degrees
        WHEN: It is upgraded within 4.7, or goes through the 4.6 to 4.7 migration
        THEN: The names, values and comments are unchanged (the values are not divided by 100 again)
        """
        # Arrange
        already_47 = ParDict(
            {
                "AVOID_ANG_MAX": Par(15.0, "max lean angle used to avoid obstacles"),
                "WP_ACC_CNR": Par(8.0, "2 * WP_ACC so that the cornering behaviour is mostly controlled"),
            }
        )
        params = {"00_default.param": ParDict(already_47)}

        # Act
        upgrade_parameters_for_firmware_version(source_version, target_version, params)

        # Assert
        assert params["00_default.param"] == already_47

    @pytest.mark.parametrize(
        ("old_name", "new_name"),
        [
            ("PSC_JERK_XY", "PSC_NE_JERK"),
            ("PSC_JERK_Z", "PSC_D_JERK"),
        ],
    )
    def test_user_keeps_position_controller_jerk_limits_when_upgrading_to_4_7(self, old_name: str, new_name: str) -> None:
        """
        Position controller jerk limits get the names used by the 4.7.3 firmware.

        GIVEN: A 4.6 project with the horizontal or vertical position controller jerk limit
        WHEN: It is upgraded for a flight controller running 4.7.3
        THEN: The parameter is renamed to PSC_NE_JERK or PSC_D_JERK (4.7.1 renamed 4.7.0's PSC_JERK_NE and PSC_JERK_D)
        AND: The value in m/s/s/s and the comment are unchanged
        """
        # Arrange
        params = {"64_position_controller.param": ParDict({old_name: Par(25.0, "tuned for this vehicle")})}

        # Act
        upgrade_parameters_for_firmware_version("4.6.3", "4.7.3", params)

        # Assert: Only the 4.7.3 name remains, with the same value and comment
        assert params["64_position_controller.param"] == ParDict({new_name: Par(25.0, "tuned for this vehicle")})

    def test_sr0_sr1_mapped_to_mav1_mav2_when_serial0_serial1_use_mavlink(self, sample_parameters_46_with_scaling) -> None:
        """
        SR0 and SR1 are mapped to MAV1 and MAV2 when SERIAL0 and SERIAL1 use MAVLink.

        GIVEN: SR0_*, SR1_* parameters and SERIAL0_PROTOCOL=MAVLink2, SERIAL1_PROTOCOL=MAVLink
        WHEN: upgrade_file_parameters_47 is called
        THEN: SR0 → MAV1, SR1 → MAV2 (dynamic mapping based on protocol configuration)
        AND: SR suffix is preserved unchanged (e.g., RAW_SENS stays RAW_SENS)
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert: Dynamic mapping applied correctly with suffixes and values preserved
        assert "MAV1_RAW_SENS" in params["00_default.param"]
        assert "MAV2_EXTRA1" in params["00_default.param"]
        assert params["00_default.param"]["MAV1_RAW_SENS"].value == pytest.approx(2.0)
        assert params["00_default.param"]["MAV2_EXTRA1"].value == pytest.approx(2.0)
        assert "SR0_RAW_SENS" not in params["00_default.param"]
        assert "SR1_EXTRA1" not in params["00_default.param"]

    def test_sr2_mapped_to_mav1_when_serial2_is_first_mavlink_port(
        self, sample_parameters_46_with_mavlink_on_serial2_and_4
    ) -> None:
        """
        SR2 is mapped to MAV1 when SERIAL2 is the first port with MAVLink protocol.

        GIVEN: SERIAL0=Disabled, SERIAL1=GPS, SERIAL2=MAVLink2, SERIAL3=GPS, SERIAL4=MAVLink1
        WHEN: upgrade_file_parameters_47 is called
        THEN: SR2 → MAV1 (first MAVLink port), SR4 → MAV2 (second MAVLink port)
        AND: SR suffix is preserved unchanged (e.g., RAW_SENS stays RAW_SENS)
        AND: SR3 parameters are dropped (SERIAL3 is not MAVLink)
        """
        # Arrange
        params = sample_parameters_46_with_mavlink_on_serial2_and_4.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert: Dynamic mapping based on SERIAL*_PROTOCOL with suffixes and values preserved
        assert "MAV1_EXT_STAT" in params["00_default.param"]
        assert "MAV2_RAW_SENS" in params["00_default.param"]
        assert params["00_default.param"]["MAV1_EXT_STAT"].value == pytest.approx(2.0)
        assert params["00_default.param"]["MAV2_RAW_SENS"].value == pytest.approx(4.0)
        assert "SR2_EXT_STAT" not in params["00_default.param"]
        # SR3 is not a MAVLink port (SERIAL3_PROTOCOL=GPS), so SR3 params should be dropped
        assert "SR3_EXTRA1" not in params["00_default.param"]
        assert "SR4_RAW_SENS" not in params["00_default.param"]

    def test_sr_parameters_dropped_when_port_is_not_mavlink(self, sample_parameters_46_with_scaling) -> None:
        """
        SR parameters are dropped when their port is not configured as MAVLink.

        GIVEN: SR4_EXTRA1 but SERIAL4_PROTOCOL is absent (defaults to non-MAVLink)
              while SERIAL0 (MAVLink2) and SERIAL1 (MAVLink1) map to MAV1 and MAV2 respectively
        WHEN: upgrade_file_parameters_47 is called
        THEN: SR4_EXTRA1 is dropped (port 4 is not a MAVLink port in this fixture)
        AND: SR0/SR1 are remapped to MAV1/MAV2 (their ports are MAVLink)
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert: SR4 dropped (SERIAL4_PROTOCOL not present → port 4 not MAVLink)
        assert "SR4_EXTRA1" not in params["00_default.param"]
        # Sanity: SR0/SR1 were remapped (their ports ARE MAVLink)
        assert "MAV1_RAW_SENS" in params["00_default.param"]
        assert "MAV2_EXTRA1" in params["00_default.param"]

    def test_non_upgraded_parameters_unchanged_during_4_7_upgrade(self, sample_parameters_46_with_scaling) -> None:
        """
        Parameters not in upgrade dictionaries remain unchanged during 4.7 upgrade.

        GIVEN: OTHER_PARAM=42.0 (not in any upgrade dictionary)
        WHEN: upgrade_file_parameters_47 is called
        THEN: OTHER_PARAM remains with value 42.0
        """
        # Arrange
        params = sample_parameters_46_with_scaling.copy()

        # Act
        upgrade_file_parameters_47(params)

        # Assert
        assert "OTHER_PARAM" in params["00_default.param"]
        assert params["00_default.param"]["OTHER_PARAM"].value == 42.0

    def test_all_47_renames_with_scaling_applied(self) -> None:
        """
        All parameter renames and scaling factors from PARAM_UPGRADE_DICT_47 are applied correctly.

        GIVEN: Parameters matching all keys in PARAM_UPGRADE_DICT_47
        WHEN: upgrade_file_parameters_47 is called
        THEN: Each parameter is renamed and scaled according to its mapping
        """
        # Arrange: Create parameters for each upgrade dictionary entry
        test_params = {}
        for old_name in PARAM_UPGRADE_DICT_47:
            test_params[old_name] = Par(100.0, f"Test {old_name}")

        params = {"00_default.param": ParDict(test_params)}

        # Act
        upgrade_file_parameters_47(params)

        # Assert: Verify each rename and scaling
        for old_name, (new_name, scale) in PARAM_UPGRADE_DICT_47.items():
            assert old_name not in params["00_default.param"]
            assert new_name in params["00_default.param"]
            expected_value = 100.0 * scale
            assert params["00_default.param"][new_name].value == pytest.approx(expected_value)


class TestVersionComparisonLogic:
    """Test version comparison and upgrade application logic."""

    def test_upgrade_reports_only_the_files_it_changed(self) -> None:
        """
        The caller can persist exactly the files that were migrated.

        GIVEN: One file with a 4.7 legacy parameter and one file without any
        WHEN: Parameters are upgraded from 4.6 to 4.7
        THEN: Only the file containing the legacy parameter is reported as changed
        AND: No file is reported when the versions require no upgrade
        """
        params = {
            "legacy.param": ParDict({"LAND_SPEED": Par(300.0, "")}),
            "current.param": ParDict({"BATT_MONITOR": Par(4.0, "")}),
        }

        assert upgrade_parameters_for_firmware_version("4.7", "4.7.1", params) == set()
        assert upgrade_parameters_for_firmware_version("4.6", "4.7", params) == {"legacy.param"}
        assert upgrade_parameters_for_firmware_version("4.6", "4.7", params) == set()

    def test_user_upgrading_45_to_47_gets_both_46_and_47_upgrades(self) -> None:
        """
        User jumping from 4.5 to 4.7 receives both 4.6 and 4.7 parameter upgrades.

        GIVEN: Parameter files from 4.5 including GPS params and a 4.7-upgradeable PSC param
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: 4.6 GPS renames applied (GPS_TYPE → GPS1_TYPE)
        AND: 4.7 renames applied (PSC_VELXY_D → PSC_NE_VEL_D, scale=1.0)
        """
        # Arrange: Include both old GPS params (need 4.6 upgrade) and a 4.7-upgradeable PSC param
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "GPS type"),
                    "GPS_CAN_NODEID1": Par(0.0, "GPS CAN node ID 1"),
                    "PSC_VELXY_D": Par(10.0, "XY velocity damping"),  # 4.7: → PSC_NE_VEL_D, scale=1.0
                    "LAND_SPEED": Par(300.0, "Land speed cm/s"),  # 4.7: → LAND_SPD_MS, scale=0.01
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            )
        }

        # Act
        upgrade_parameters_for_firmware_version("4.5", "4.7", params)

        # Assert: 4.6 upgrade applied (GPS renames)
        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS_TYPE" not in params["00_default.param"]
        assert "GPS1_CAN_NODEID" in params["00_default.param"]
        assert "GPS_CAN_NODEID1" not in params["00_default.param"]

        # Assert: 4.7 upgrade applied (PSC rename + LAND scaling)
        assert "PSC_NE_VEL_D" in params["00_default.param"]
        assert params["00_default.param"]["PSC_NE_VEL_D"].value == pytest.approx(10.0)
        assert "PSC_VELXY_D" not in params["00_default.param"]
        assert "LAND_SPD_MS" in params["00_default.param"]
        assert params["00_default.param"]["LAND_SPD_MS"].value == pytest.approx(3.0)
        assert "LAND_SPEED" not in params["00_default.param"]

    def test_user_upgrading_46_to_47_gets_only_47_upgrade(self, sample_parameters_46) -> None:
        """
        User upgrading from 4.6 to 4.7 receives only 4.7 parameter upgrades.

        GIVEN: Parameter files from 4.6 with GPS1_TYPE and PSC_VELXY_D, FC running 4.7
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Only 4.7 upgrades applied: PSC_VELXY_D → PSC_NE_VEL_D
        AND: 4.6 GPS names unchanged (already upgraded): GPS1_TYPE stays as-is
        """
        # Arrange
        params = sample_parameters_46.copy()

        # Act
        upgrade_parameters_for_firmware_version("4.6", "4.7", params)

        # Assert: 4.6 GPS names unchanged (already upgraded)
        assert "GPS1_TYPE" in params["00_default.param"]

        # Assert: 4.7 rename actually applied to PSC params present in the fixture
        assert "PSC_NE_VEL_D" in params["00_default.param"]
        assert "PSC_D_VEL_D" in params["00_default.param"]
        assert "PSC_VELXY_D" not in params["00_default.param"]
        assert "PSC_VELZ_D" not in params["00_default.param"]

    def test_same_version_no_upgrade_applied(self, sample_parameters_46) -> None:
        """
        No parameter upgrades are applied when FC and parameter file versions are identical.

        GIVEN: Parameter files from 4.6, FC running 4.6
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: No parameters are modified
        """
        # Arrange
        params = sample_parameters_46.copy()
        original_params = dict(params["00_default.param"].items())

        # Act
        upgrade_parameters_for_firmware_version("4.6", "4.6", params)

        # Assert
        assert dict(params["00_default.param"].items()) == original_params

    def test_older_fc_than_files_no_upgrade_applied(self, sample_parameters_46) -> None:
        """
        No upgrades are applied when FC is older than parameter files.

        GIVEN: Parameter files from 4.6, FC running 4.5 (older)
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Parameters remain unchanged (cannot downgrade safely)
        """
        # Arrange
        params = sample_parameters_46.copy()
        original_params = dict(params["00_default.param"].items())

        # Act
        upgrade_parameters_for_firmware_version("4.6", "4.5", params)

        # Assert
        assert dict(params["00_default.param"].items()) == original_params

    def test_parameter_comments_preserved_through_all_upgrades(self) -> None:
        """
        Parameter comments are preserved through all upgrade operations.

        GIVEN: Parameters with descriptive comments
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Comments remain unchanged
        """
        # Arrange
        comment = "Important GPS configuration"
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, comment),
                }
            )
        }

        # Act
        upgrade_parameters_for_firmware_version("4.5", "4.7", params)

        # Assert: comment and value both preserved through both upgrade steps
        assert params["00_default.param"]["GPS1_TYPE"].comment == comment
        assert params["00_default.param"]["GPS1_TYPE"].value == pytest.approx(1.0)

    def test_four_dot_six_one_upgrades_to_four_dot_seven(self) -> None:
        """
        Parameter files from 4.6.1 are correctly upgraded to 4.7.

        GIVEN: Parameter files from firmware 4.6.1 with GPS1_TYPE and PSC_VELXY_D, FC running 4.7.0
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Only 4.7 upgrades applied (4.6 already done)
        AND: GPS1_TYPE preserved unchanged, PSC_VELXY_D renamed to PSC_NE_VEL_D
        """
        # Arrange
        params = {
            "00_default.param": ParDict(
                {
                    "GPS1_TYPE": Par(1.0, "GPS type"),
                    "PSC_VELXY_D": Par(10.0, "XY velocity damping"),
                }
            )
        }

        # Act
        upgrade_parameters_for_firmware_version("4.6.1", "4.7.0", params)

        # Assert: 4.6 GPS naming preserved (no GPS_TYPE was in the file, GPS1_TYPE stays)
        assert "GPS1_TYPE" in params["00_default.param"]
        assert params["00_default.param"]["GPS1_TYPE"].value == pytest.approx(1.0)

        # Assert: 4.7 rename applied (PSC_VELXY_D → PSC_NE_VEL_D, scale=1.0)
        assert "PSC_NE_VEL_D" in params["00_default.param"]
        assert params["00_default.param"]["PSC_NE_VEL_D"].value == pytest.approx(10.0)
        assert "PSC_VELXY_D" not in params["00_default.param"]

    def test_multiple_parameter_files_upgraded_together(self) -> None:
        """
        Multiple parameter files are upgraded together consistently.

        GIVEN: Multiple parameter files with old naming conventions
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: All files are upgraded using the same upgrade rules
        """
        # Arrange
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "GPS type"),
                }
            ),
            "02_radio.param": ParDict(
                {
                    "GPS_COM_PORT": Par(3.0, "GPS serial port"),
                }
            ),
        }

        # Act
        upgrade_parameters_for_firmware_version("4.5", "4.6", params)

        # Assert: Both files upgraded
        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS1_COM_PORT" in params["02_radio.param"]
        assert "GPS_TYPE" not in params["00_default.param"]
        assert "GPS_COM_PORT" not in params["02_radio.param"]


class TestParameterUpgradeIntegration:  # pylint: disable=too-few-public-methods
    """Integration tests for complete parameter upgrade workflows."""

    @staticmethod
    def _load_template_parameters(template_dir: Path) -> dict[str, ParDict]:
        """Load all .param files from a template directory."""
        params = {}
        if template_dir.exists():
            for param_file in sorted(template_dir.glob("*.param")):
                params[param_file.name] = ParDict.load_param_file_into_dict(str(param_file))
        return params

    @pytest.mark.integration
    def test_user_can_upgrade_v2_template_parameters_without_losing_tuning(self) -> None:
        """
        A firmware upgrade converts units while retaining the project's tuning.

        GIVEN: The V2 empty Copter template for firmware 4.6 with user tuning
        WHEN: Its parameters are upgraded for firmware 4.7
        THEN: Renamed parameters have the correct units and tuning and comments survive
        """
        template = Path("ardupilot_methodic_configurator/vehicle_templates/ArduCopter/empty_4.6.x")
        parameters = self._load_template_parameters(template)
        parameters["15_board_orientation.param"]["AHRS_ORIENTATION"] = Par(4, "measured board orientation")
        parameters["28_throttle_controller.param"]["PSC_ACCZ_P"] = Par(0.35, "learned hover thrust")

        upgrade_parameters_for_firmware_version("4.6.0", "4.7.0", parameters)

        assert parameters["00_default.param"]["LAND_SPD_MS"].value == pytest.approx(0.5)
        assert parameters["00_default.param"]["WP_SPD"].value == pytest.approx(10)
        assert parameters["70_everyday_use.param"]["RTL_ALT_M"].value == pytest.approx(15)
        assert parameters["12_motor.param"]["SERVO_BLH_POLES"].value == 14
        throttle = parameters["28_throttle_controller.param"]
        assert "PSC_ACCZ_P" not in throttle
        assert throttle["PSC_D_ACC_P"].value == pytest.approx(0.035)
        assert throttle["PSC_D_ACC_P"].comment == "learned hover thrust"
        assert throttle["PSC_D_ACC_I"].value == pytest.approx(0.1)
        orientation = parameters["15_board_orientation.param"]["AHRS_ORIENTATION"]
        assert orientation.value == 4
        assert orientation.comment == "measured board orientation"


class TestFloatingPointPrecision:
    """Test floating point rounding and precision handling during upgrades."""

    def test_float_rounding_after_scaling_by_0_01(self) -> None:
        """
        Scaled floating point values maintain correct numeric results after 0.01 scaling.

        GIVEN: Parameters scaled by 0.01 with various input values
        WHEN: upgrade_file_parameters_47 is called
        THEN: Scaled results are numerically correct (verified via pytest.approx)
        """
        # Test specific values known to cause float precision issues
        params = {
            "00_default.param": ParDict(
                {
                    "LAND_SPEED": Par(1.0, "1cm/s"),  # 1.0 * 0.01 = 0.01
                    "RTL_ALT": Par(100.0, "100cm"),  # 100.0 * 0.01 = 1.0
                    "WPNAV_SPEED": Par(125.5, "125.5cm/s"),  # 125.5 * 0.01 = 1.255
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                    "SERIAL1_PROTOCOL": Par(1.0, "MAVLink1"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        # Assert precise values without floating point artifacts after .6f file serialization
        assert params["00_default.param"]["LAND_SPD_MS"].value == pytest.approx(0.01)
        assert params["00_default.param"]["RTL_ALT_M"].value == pytest.approx(1.0)
        assert params["00_default.param"]["WP_SPD"].value == pytest.approx(1.255)
        assert "LAND_SPEED" not in params["00_default.param"]
        assert "RTL_ALT" not in params["00_default.param"]
        assert "WPNAV_SPEED" not in params["00_default.param"]

    def test_very_small_scaled_values_preserve_precision(self) -> None:
        """
        Very small values (< 0.01) maintain precision after scaling.

        GIVEN: Parameters with very small values that scale even smaller
        WHEN: upgrade_file_parameters_47 is called
        THEN: Precision is preserved without truncation
        """
        params = {
            "00_default.param": ParDict(
                {
                    "PSC_ACCZ_P": Par(0.5, "0.5"),  # 0.5 * 0.1 = 0.05
                    "PSC_ACCZ_I": Par(0.1, "0.1"),  # 0.1 * 0.1 = 0.01
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.05)
        assert params["00_default.param"]["PSC_D_ACC_I"].value == pytest.approx(0.01)
        assert "PSC_ACCZ_P" not in params["00_default.param"]
        assert "PSC_ACCZ_I" not in params["00_default.param"]

    def test_large_values_scaled_maintain_precision(self) -> None:
        """
        Large values scaled by 0.001 maintain precision.

        GIVEN: PSC_ACCZ_IMAX=50000.0 (scaled by 0.001)
        WHEN: upgrade_file_parameters_47 is called
        THEN: Result is 50.0 with correct precision
        """
        params = {
            "00_default.param": ParDict(
                {
                    "PSC_ACCZ_IMAX": Par(50000.0, "Large IMAX"),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        assert params["00_default.param"]["PSC_D_ACC_IMAX"].value == pytest.approx(50.0)
        assert "PSC_ACCZ_IMAX" not in params["00_default.param"]


class TestEdgeCasesForSerialPortMapping:
    """Test edge cases for SR to MAV parameter mapping with various port configurations."""

    def test_mavlink_on_single_high_port_number(self) -> None:
        """
        MAVLink on port 15 (high port number) maps to MAV1.

        GIVEN: SERIAL15_PROTOCOL=MAVLink2 (only MAVLink port)
        WHEN: build_sr_to_mav_mapping is called
        THEN: SR15 maps to MAV1 (first MAVLink port)
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(0.0, "Disabled"),
                    "SERIAL1_PROTOCOL": Par(3.0, "GPS"),
                    "SERIAL15_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        sr_to_mav, mavlink_ports = build_sr_to_mav_mapping(params)

        assert sr_to_mav == {"SR15_": "MAV1_"}
        assert mavlink_ports == {15}

    def test_mavlink_on_multiple_non_sequential_ports(self) -> None:
        """
        MAVLink on multiple non-sequential ports (1, 5, 10) maps correctly.

        GIVEN: SERIAL1, SERIAL5, SERIAL10 with MAVLink protocols
        WHEN: build_sr_to_mav_mapping is called
        THEN: First port → MAV1, second → MAV2, third → MAV3
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(3.0, "GPS"),
                    "SERIAL1_PROTOCOL": Par(2.0, "MAVLink2"),
                    "SERIAL5_PROTOCOL": Par(1.0, "MAVLink1"),
                    "SERIAL10_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        sr_to_mav, mavlink_ports = build_sr_to_mav_mapping(params)

        assert sr_to_mav == {"SR1_": "MAV1_", "SR5_": "MAV2_", "SR10_": "MAV3_"}
        assert mavlink_ports == {1, 5, 10}

    def test_all_ports_non_mavlink_no_sr_mapping(self) -> None:
        """
        When no ports use MAVLink, SR parameters have no mapping.

        GIVEN: All SERIAL*_PROTOCOL are non-MAVLink (GPS, disabled, etc.)
        WHEN: build_sr_to_mav_mapping is called
        THEN: Empty SR-to-MAV mapping dict returned, mavlink_ports set is empty
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(3.0, "GPS"),
                    "SERIAL1_PROTOCOL": Par(0.0, "Disabled"),
                    "SERIAL2_PROTOCOL": Par(3.0, "GPS"),
                }
            ),
        }

        sr_to_mav, mavlink_ports = build_sr_to_mav_mapping(params)

        assert sr_to_mav == {}
        assert mavlink_ports == set()

    def test_sr_parameters_dropped_when_no_mavlink_ports(self) -> None:
        """
        All SR parameters are dropped when no ports use MAVLink.

        GIVEN: SR0_*, SR1_*, SR2_* but no SERIAL*_PROTOCOL uses MAVLink
        WHEN: upgrade_file_parameters_47 is called
        THEN: All SR parameters removed
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(3.0, "GPS"),
                    "SERIAL1_PROTOCOL": Par(0.0, "Disabled"),
                    "SR0_RAW_SENS": Par(2.0, "Raw sensors"),
                    "SR1_EXTRA1": Par(2.0, "Extra 1"),
                    "SR2_EXTRA3": Par(2.0, "Extra 3"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        assert "SR0_RAW_SENS" not in params["00_default.param"]
        assert "SR1_EXTRA1" not in params["00_default.param"]
        assert "SR2_EXTRA3" not in params["00_default.param"]


class TestCollisionHandling:
    """Test behavior when both old and new parameter names coexist in the same file."""

    def test_46_collision_keeps_already_upgraded_entry_and_warns(self, caplog) -> None:
        """
        When both old and new GPS names coexist, the already-upgraded entry is kept.

        GIVEN: A file containing both GPS_TYPE (old) and GPS1_TYPE (new, already upgraded)
        WHEN: upgrade_file_parameters_46 is called
        THEN: GPS1_TYPE value from the already-upgraded entry is preserved
        AND: A collision warning is logged
        AND: Only one GPS1_TYPE entry exists in the result
        """
        params = {
            "00_default.param": ParDict(
                {
                    "GPS1_TYPE": Par(5.0, "Already upgraded value"),  # already-upgraded entry
                    "GPS_TYPE": Par(1.0, "Old entry"),  # old name that would also map to GPS1_TYPE
                }
            ),
        }

        upgrade_file_parameters_46(params)

        # Already-upgraded entry wins
        assert "GPS1_TYPE" in params["00_default.param"]
        assert params["00_default.param"]["GPS1_TYPE"].value == pytest.approx(5.0)
        assert params["00_default.param"]["GPS1_TYPE"].comment == "Already upgraded value"
        assert "GPS_TYPE" not in params["00_default.param"]
        assert "collision" in caplog.text.lower()

    def test_47_collision_keeps_already_upgraded_entry_and_warns(self, caplog) -> None:
        """
        When both old and new names coexist, the already-upgraded entry is kept.

        GIVEN: A file containing both PSC_ACCZ_P (old) and PSC_D_ACC_P (new, already upgraded)
        WHEN: upgrade_file_parameters_47 is called
        THEN: PSC_D_ACC_P value from the already-upgraded entry is preserved (not rescaled again)
        AND: A collision warning is logged
        """
        params = {
            "00_default.param": ParDict(
                {
                    "PSC_D_ACC_P": Par(0.2, "Already upgraded and scaled value"),  # already-upgraded
                    "PSC_ACCZ_P": Par(10.0, "Old entry — would scale to 1.0 if applied"),  # old name
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        # Already-upgraded entry wins; old value (10.0 * 0.1 = 1.0) is NOT applied
        assert "PSC_D_ACC_P" in params["00_default.param"]
        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.2)
        assert params["00_default.param"]["PSC_D_ACC_P"].comment == "Already upgraded and scaled value"
        assert "PSC_ACCZ_P" not in params["00_default.param"]
        assert "collision" in caplog.text.lower()

    def test_46_collision_old_first_keeps_already_upgraded_entry_and_warns(self, caplog) -> None:
        """
        When old name appears before new name, the already-upgraded entry is still kept.

        GIVEN: A file containing both GPS_TYPE (old, inserted first) and GPS1_TYPE (new, inserted second)
        WHEN: upgrade_file_parameters_46 is called
        THEN: GPS1_TYPE value from the already-upgraded entry is preserved
        AND: A collision warning is logged
        AND: Only one GPS1_TYPE entry exists in the result
        """
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "Old entry"),  # old name inserted first
                    "GPS1_TYPE": Par(5.0, "Already upgraded value"),  # already-upgraded entry inserted second
                }
            ),
        }

        upgrade_file_parameters_46(params)

        # Already-upgraded entry wins regardless of insertion order
        assert "GPS1_TYPE" in params["00_default.param"]
        assert params["00_default.param"]["GPS1_TYPE"].value == pytest.approx(5.0)
        assert params["00_default.param"]["GPS1_TYPE"].comment == "Already upgraded value"
        assert "GPS_TYPE" not in params["00_default.param"]
        assert "collision" in caplog.text.lower()

    def test_47_collision_old_first_keeps_already_upgraded_entry_and_warns(self, caplog) -> None:
        """
        When old name appears before new name, the already-upgraded entry is still kept.

        GIVEN: A file containing both PSC_ACCZ_P (old, inserted first) and PSC_D_ACC_P (new, inserted second)
        WHEN: upgrade_file_parameters_47 is called
        THEN: PSC_D_ACC_P value from the already-upgraded entry is preserved (not rescaled again)
        AND: A collision warning is logged
        """
        params = {
            "00_default.param": ParDict(
                {
                    "PSC_ACCZ_P": Par(10.0, "Old entry — would scale to 1.0 if applied"),  # old name inserted first
                    "PSC_D_ACC_P": Par(0.2, "Already upgraded and scaled value"),  # already-upgraded inserted second
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        # Already-upgraded entry wins regardless of insertion order; old value (10.0 * 0.1 = 1.0) is NOT applied
        assert "PSC_D_ACC_P" in params["00_default.param"]
        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.2)
        assert params["00_default.param"]["PSC_D_ACC_P"].comment == "Already upgraded and scaled value"
        assert "PSC_ACCZ_P" not in params["00_default.param"]
        assert "collision" in caplog.text.lower()

    def test_47_sr_collision_keeps_already_upgraded_mav_entry_and_warns(self, caplog) -> None:
        """
        When both an SR param and an already-upgraded MAV param coexist, the MAV entry is kept.

        GIVEN: A file containing both SR0_RAW_SENS (old SR param) and MAV1_RAW_SENS (already upgraded)
        WHEN: upgrade_file_parameters_47 is called
        THEN: MAV1_RAW_SENS value from the already-upgraded entry is preserved
        AND: A collision warning is logged
        AND: SR0_RAW_SENS is not in the result
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                    "SR0_RAW_SENS": Par(4.0, "Old SR param"),
                    "MAV1_RAW_SENS": Par(10.0, "Already upgraded MAV param"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        # Already-upgraded MAV entry wins; SR value is NOT applied
        assert "MAV1_RAW_SENS" in params["00_default.param"]
        assert params["00_default.param"]["MAV1_RAW_SENS"].value == pytest.approx(10.0)
        assert params["00_default.param"]["MAV1_RAW_SENS"].comment == "Already upgraded MAV param"
        assert "SR0_RAW_SENS" not in params["00_default.param"]
        assert "collision" in caplog.text.lower()


class TestEmptyAndPartialParameterSets:
    """Test upgrades with empty or partial parameter sets."""

    def test_upgrade_empty_parameter_dict(self) -> None:
        """
        Upgrading empty parameter dict produces empty dict.

        GIVEN: Empty parameter dictionary
        WHEN: upgrade_file_parameters_46 and upgrade_file_parameters_47 called
        THEN: Result is still empty
        """
        params = {"00_default.param": ParDict({})}

        upgrade_file_parameters_46(params)
        assert params["00_default.param"] == ParDict({})

        params = {"00_default.param": ParDict({})}
        upgrade_file_parameters_47(params)
        assert params["00_default.param"] == ParDict({})

    def test_upgrade_with_only_non_upgradeable_parameters(self) -> None:
        """
        Parameters not in upgrade dicts remain unchanged.

        GIVEN: Only custom/non-standard parameters
        WHEN: upgrade_file_parameters_46 and 47 called
        THEN: All parameters preserved unchanged
        """
        params = {
            "00_default.param": ParDict(
                {
                    "CUSTOM_PARAM_1": Par(42.0, "Custom"),
                    "CUSTOM_PARAM_2": Par(99.5, "Another custom"),
                }
            ),
        }

        original = dict(params["00_default.param"])
        upgrade_file_parameters_46(params)
        upgrade_file_parameters_47(params)

        assert "CUSTOM_PARAM_1" in params["00_default.param"]
        assert "CUSTOM_PARAM_2" in params["00_default.param"]
        assert len(params["00_default.param"]) == 2
        assert params["00_default.param"]["CUSTOM_PARAM_1"].value == original["CUSTOM_PARAM_1"].value
        assert params["00_default.param"]["CUSTOM_PARAM_2"].value == original["CUSTOM_PARAM_2"].value

    def test_upgrade_partial_46_parameters_only_upgrades_present_ones(self) -> None:
        """
        Only present GPS parameters are upgraded, missing ones don't appear.

        GIVEN: Partial set of GPS parameters (only GPS_TYPE and GPS_COM_PORT)
        WHEN: upgrade_file_parameters_46 is called
        THEN: Only present parameters are upgraded, missing ones not created
        """
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "GPS type"),
                    "GPS_COM_PORT": Par(3.0, "GPS port"),
                    "OTHER": Par(5.0, "Other param"),
                }
            ),
        }

        upgrade_file_parameters_46(params)

        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS1_COM_PORT" in params["00_default.param"]
        assert "GPS2_TYPE" not in params["00_default.param"]  # Not created
        assert "GPS2_COM_PORT" not in params["00_default.param"]  # Not created
        assert "OTHER" in params["00_default.param"]


class TestSerialProtocolPreservation:  # pylint: disable=too-few-public-methods
    """Test that SERIAL*_PROTOCOL parameters are preserved unchanged."""

    def test_serial_protocol_parameters_never_modified(self) -> None:
        """
        SERIAL*_PROTOCOL parameters are preserved exactly during upgrades.

        GIVEN: Various SERIAL*_PROTOCOL values (0, 1, 2, 3, 10)
        WHEN: upgrade_file_parameters_46 and 47 called
        THEN: Values unchanged, params still exist
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                    "SERIAL1_PROTOCOL": Par(1.0, "MAVLink1"),
                    "SERIAL2_PROTOCOL": Par(3.0, "GPS"),
                    "SERIAL3_PROTOCOL": Par(0.0, "Disabled"),
                    "SERIAL10_PROTOCOL": Par(2.0, "High port"),
                }
            ),
        }

        original_serials = {k: v.value for k, v in params["00_default.param"].items() if k.startswith("SERIAL")}

        upgrade_file_parameters_46(params)
        upgrade_file_parameters_47(params)

        # Check all SERIAL*_PROTOCOL params preserved
        for key, value in original_serials.items():
            assert key in params["00_default.param"]
            assert params["00_default.param"][key].value == value


class TestCommentsPreservation:
    """Test that parameter comments are preserved through upgrades."""

    def test_comments_preserved_during_46_upgrade(self) -> None:
        """
        Parameter comments are preserved during 4.6 GPS renames.

        GIVEN: GPS parameters with descriptive comments
        WHEN: upgrade_file_parameters_46 is called
        THEN: Comments remain unchanged
        """
        original_comment = "My custom GPS type description"
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, original_comment),
                }
            ),
        }

        upgrade_file_parameters_46(params)

        assert params["00_default.param"]["GPS1_TYPE"].comment == original_comment

    def test_comments_preserved_with_scaling_during_47_upgrade(self) -> None:
        """
        Comments are preserved even when values are scaled in 4.7 upgrade.

        GIVEN: Parameters with comments that will be scaled
        WHEN: upgrade_file_parameters_47 is called
        THEN: Comments remain unchanged even after scaling
        """
        original_comment = "Land speed in centimeters per second"
        params = {
            "00_default.param": ParDict(
                {
                    "LAND_SPEED": Par(100.0, original_comment),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        assert params["00_default.param"]["LAND_SPD_MS"].comment == original_comment
        # Value should be scaled
        assert params["00_default.param"]["LAND_SPD_MS"].value == pytest.approx(1.0)


class TestVersionValidationEdgeCases:
    """Test edge cases in version string validation and comparison."""

    def test_empty_string_versions_trigger_warning_and_skip(self, caplog) -> None:
        """
        Empty version strings trigger warnings and skip upgrade.

        GIVEN: Empty parameter_files_version_str or flight_controller_version_str
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Warning logged, no upgrade applied
        """
        params = {"00_default.param": ParDict({"GPS_TYPE": Par(1.0, "GPS")})}

        # Test empty param version
        upgrade_parameters_for_firmware_version("", "4.7.0", params)
        assert "Parameter files firmware version is unknown" in caplog.text
        assert "GPS_TYPE" in params["00_default.param"]  # Params unchanged

        # Test empty FC version
        caplog.clear()
        upgrade_parameters_for_firmware_version("4.6.0", "", params)
        assert "Flight controller firmware version is unknown" in caplog.text
        assert "GPS_TYPE" in params["00_default.param"]  # Params unchanged

    def test_invalid_version_strings_trigger_warning(self, caplog) -> None:
        """
        Invalid version strings trigger warnings and skip upgrade.

        GIVEN: Malformed version strings (e.g., "not-a-version", "4.x.y")
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Warning logged, upgrade skipped
        """
        params = {"00_default.param": ParDict({"GPS_TYPE": Par(1.0, "GPS")})}

        upgrade_parameters_for_firmware_version("invalid-version", "4.7.0", params)
        assert "Invalid firmware version string" in caplog.text
        assert "GPS_TYPE" in params["00_default.param"]  # Params unchanged

    def test_prerelease_versions_handled(self) -> None:
        """
        Pre-release versions (with -rc, -dev) are handled correctly.

        GIVEN: Pre-release version strings like "4.7.0-rc1" or "4.6.0-dev"
        WHEN: upgrade_parameters_for_firmware_version is called
        THEN: Version comparison works correctly
        """
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "GPS"),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink"),
                }
            ),
        }

        # RC version should still trigger upgrade when FC > param version
        upgrade_parameters_for_firmware_version("4.6.0-rc1", "4.7.0-rc2", params)

        # Assert: 4.6 upgrade applied
        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS_TYPE" not in params["00_default.param"]

        # Assert: 4.7 upgrade also applied — SERIAL0_PROTOCOL preserved (it is not in 4.7 rename dict)
        # No 4.7-specific rename in this fixture; 4.7 path is covered by TestVersionComparisonLogic
        assert "SERIAL0_PROTOCOL" in params["00_default.param"]
        assert params["00_default.param"]["SERIAL0_PROTOCOL"].value == pytest.approx(2.0)


class TestRoundTripConsistency:
    """Test that upgrades are consistent and idempotent where expected."""

    def test_same_version_upgrade_is_no_op_for_already_upgraded_params(self) -> None:
        """
        Calling upgrade with equal versions leaves already-upgraded parameters unchanged.

        GIVEN: Parameters already using 4.7.0 names (GPS1_TYPE, LAND_SPD_MS)
        WHEN: upgrade_parameters_for_firmware_version is called with matching versions
        THEN: No changes applied — already-upgraded parameter names are not re-processed
        """
        params_before = {
            "00_default.param": ParDict(
                {
                    "GPS1_TYPE": Par(1.0, "GPS"),
                    "LAND_SPD_MS": Par(1.0, "Land"),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink"),
                }
            ),
        }

        # Make a copy to compare after
        params_after = {
            "00_default.param": ParDict(
                {
                    "GPS1_TYPE": Par(1.0, "GPS"),
                    "LAND_SPD_MS": Par(1.0, "Land"),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink"),
                }
            ),
        }

        # Call with same version (no upgrade needed)
        upgrade_parameters_for_firmware_version("4.7.0", "4.7.0", params_after)

        # Verify no changes
        assert set(params_after["00_default.param"].keys()) == set(params_before["00_default.param"].keys())
        for key in params_before["00_default.param"]:
            assert params_after["00_default.param"][key].value == params_before["00_default.param"][key].value

    def test_upgrading_46_to_47_then_to_later_version(self) -> None:
        """
        Upgrading 4.6 → 4.7 then 4.7 → 4.8 (hypothetical) applies only 4.7 once.

        GIVEN: Parameters from 4.6
        WHEN: Upgraded first to 4.7.0, then to 4.8.0 (hypothetical)
        THEN: All PSC and other parameters upgraded exactly once
        """
        params = {
            "00_default.param": ParDict(
                {
                    "GPS_TYPE": Par(1.0, "GPS"),
                    "PSC_ACCZ_P": Par(2.0, "P gain"),
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink"),
                }
            ),
        }

        upgrade_parameters_for_firmware_version("4.6.0", "4.7.0", params)
        # PSC_ACCZ_P should now be PSC_D_ACC_P with scaled value
        assert "PSC_D_ACC_P" in params["00_default.param"]
        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.2)

        # Upgrade again (to 4.8, but code only handles up to 4.7)
        upgrade_parameters_for_firmware_version("4.7.0", "4.8.0", params)
        # Should not re-upgrade already-upgraded parameters
        assert "PSC_D_ACC_P" in params["00_default.param"]
        assert params["00_default.param"]["PSC_D_ACC_P"].value == pytest.approx(0.2)


class TestMultipleFileConfigurations:
    """Test upgrades with multiple parameter files with different configurations."""

    def test_different_serial_configs_in_different_files(self) -> None:
        """
        Different SERIAL*_PROTOCOL configs in different files are handled correctly.

        GIVEN: Two files with different MAVLink port configurations
        WHEN: upgrade_file_parameters_47 is called
        THEN: SR mapping is built from all files combined
        """
        params = {
            "00_default.param": ParDict(
                {
                    "SERIAL0_PROTOCOL": Par(2.0, "MAVLink2"),
                    "SR0_RAW_SENS": Par(2.0, "Raw sensors"),
                }
            ),
            "02_radio.param": ParDict(
                {
                    "SERIAL1_PROTOCOL": Par(1.0, "MAVLink1"),
                    "SR1_EXTRA1": Par(2.0, "Extra 1"),
                }
            ),
        }

        upgrade_file_parameters_47(params)

        # SR0 should map to MAV1, SR1 to MAV2 (from combined mapping)
        assert "MAV1_RAW_SENS" in params["00_default.param"]
        assert "MAV2_EXTRA1" in params["02_radio.param"]
        assert "SR0_RAW_SENS" not in params["00_default.param"]
        assert "SR1_EXTRA1" not in params["02_radio.param"]

    def test_upgrade_preserves_file_boundaries(self) -> None:
        """
        Parameters stay in their original files during upgrade.

        GIVEN: Parameters split across multiple files
        WHEN: Upgrades applied
        THEN: No parameters move between files
        """
        params = {
            "00_default.param": ParDict({"GPS_TYPE": Par(1.0, "GPS")}),
            "02_radio.param": ParDict({"GPS_COM_PORT": Par(3.0, "Port")}),
        }

        upgrade_file_parameters_46(params)

        # GPS1_TYPE should be in 00_default, GPS1_COM_PORT in 02_radio
        assert "GPS1_TYPE" in params["00_default.param"]
        assert "GPS1_TYPE" not in params["02_radio.param"]
        assert "GPS1_COM_PORT" in params["02_radio.param"]
        assert "GPS1_COM_PORT" not in params["00_default.param"]
