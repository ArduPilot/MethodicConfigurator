#!/usr/bin/env python3

"""
Behavior tests for complete flight-controller diagnostics.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from itertools import permutations
from types import SimpleNamespace

import pytest
from pymavlink.dialects.v20.ardupilotmega import MAVLink_statustext_message

from ardupilot_methodic_configurator import data_model_fc_diagnostics as diagnostics
from ardupilot_methodic_configurator.data_model_flightcontroller_info import selected_autopilot_source

# pylint: disable=protected-access


def test_long_status_text_preserves_utf8_and_spaces_across_chunks() -> None:
    """GIVEN split UTF-8 text, WHEN all chunks arrive, THEN one intact diagnostic is returned."""
    assembler = diagnostics.StatusTextAssembler()
    text = "A" * 49 + "é useful details"
    payload = text.encode("utf-8")
    assert assembler.assemble(MAVLink_statustext_message(4, payload[:50], id=42, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, payload[50:], id=42, chunk_seq=1)) == text
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 49 + b" ", id=43, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"tail", id=43, chunk_seq=1)) == "A" * 49 + " tail"


def test_missing_chunk_does_not_display_a_misleading_partial_diagnostic() -> None:
    """GIVEN a missing middle chunk, WHEN the ending arrives, THEN no partial message is emitted."""
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"ending", id=42, chunk_seq=2)) is None


def test_retransmitted_chunk_does_not_interrupt_a_long_diagnostic() -> None:
    """GIVEN a repeated middle chunk, WHEN the ending arrives, THEN the text contains each chunk once."""
    assembler = diagnostics.StatusTextAssembler()
    for sequence in (0, 1, 1):
        assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=sequence)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"ending", id=42, chunk_seq=2)) == "A" * 100 + "ending"


def test_expired_chunks_cannot_be_combined_with_a_later_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """GIVEN an unfinished old message, WHEN its continuation arrives late, THEN it is discarded."""
    now = [0.0]
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now[0])
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None
    now[0] = 6.0
    assert assembler.assemble(MAVLink_statustext_message(4, b"old ending", id=42, chunk_seq=1)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"new message", id=42, chunk_seq=0)) == "new message"


def test_identical_chunk_ids_from_different_vehicles_are_assembled_separately() -> None:
    """GIVEN two senders using one ID, WHEN chunks interleave, THEN their messages stay separate."""
    assembler = diagnostics.StatusTextAssembler()
    for system, text, sequence, expected in (
        (1, b"A" * 50, 0, None),
        (2, b"B" * 50, 0, None),
        (1, b"first ending", 1, "A" * 50 + "first ending"),
        (2, b"second ending", 1, "B" * 50 + "second ending"),
    ):
        message = MAVLink_statustext_message(4, text, id=42, chunk_seq=sequence)
        message._header.srcSystem = system  # pylint: disable=protected-access
        assert assembler.assemble(message) == expected


def test_empty_final_chunk_completes_an_exact_multiple_of_fifty_bytes() -> None:
    """GIVEN fifty text bytes, WHEN the null ending arrives, THEN the complete diagnostic is emitted."""
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"\x00", id=42, chunk_seq=1)) == "A" * 50


def test_device_rows_show_only_present_devices_with_formatted_names_and_types() -> None:
    """
    Decoded device details and compass priorities are preserved in complete rows.

    GIVEN: Real barometer, compass and IMU IDs on different buses and absent devices
    WHEN: Diagnostics derives the table using the real device-type lookup
    THEN: Every displayed field and original parameter label matches the detected device
    """
    baro_id = (6 << 16) | (118 << 8) | (1 << 3) | 1
    compass_id = (7 << 16) | (30 << 8) | (2 << 3) | 1
    imu_id = (52 << 16) | (1 << 8) | (3 << 3) | 2
    rows = diagnostics.device_rows(
        {
            "BARO1_DEVID": float(baro_id),
            "BARO2_DEVID": 0,
            "COMPASS_DEV_ID2": compass_id,
            "COMPASS_PRIO1_ID": compass_id,
            "INS_ACC2_ID": imu_id,
            "INS_GYR3_ID": 0,
            "BATT_MONITOR": compass_id,
        }
    )

    assert rows == [
        ("BARO1", "I2C", 1, 118, "DPS310", None, f"BARO1_DEVID: {baro_id}"),
        ("COMPASS2", "I2C", 2, 30, "HMC5883", 1, f"COMPASS_DEV_ID2: {compass_id}"),
        ("INS_ACC2", "SPI", 3, 1, "ICM42688", None, f"INS_ACC2_ID: {imu_id}"),
    ]


def test_device_category_requires_accelerometer_or_gyroscope_for_imu() -> None:
    """Ignore unrelated INS parameters and retain normalized sensor categories."""
    assert diagnostics._device_category("BARO1_DEVID") == "baro"
    assert diagnostics._device_category("ARBITRARY_ACC") is None
    assert diagnostics._device_category("ARSPD_DEVID") == "airspeed"


def test_compass_priority_accepts_device_id_range_boundaries() -> None:
    """Compass IDs at both valid 24-bit boundaries keep their configured priorities."""
    assert diagnostics._compass_priorities(
        {
            "COMPASS_PRIO1_ID": 0,
            "COMPASS_PRIO2_ID": 1,
            "COMPASS_PRIO3_ID": 0x00FFFFFF,
            "COMPASS_PRIO4_ID": 0x01000000,
        }
    ) == {1: 2, 0x00FFFFFF: 3}


def test_device_rows_include_the_lowest_positive_device_id() -> None:
    """Device ID one is valid and must not be excluded by a stricter lower bound."""
    rows = diagnostics.device_rows({"COMPASS_DEV_ID": 1})

    assert rows == [("COMPASS1", "I2C", 0, 0, "UNKNOWN", None, "COMPASS_DEV_ID: 1")]


def test_device_rows_skip_an_invalid_id_before_processing_a_valid_device() -> None:
    """Skip out-of-range device IDs without discarding later valid devices."""
    rows = diagnostics.device_rows({"COMPASS_DEV_ID": 0x01000000, "COMPASS_DEV_ID2": 1})

    assert rows == [("COMPASS2", "I2C", 0, 0, "UNKNOWN", None, "COMPASS_DEV_ID2: 1")]


def test_equal_device_names_keep_parameter_order() -> None:
    """Stable name sorting preserves input order for two rows with the same display name."""
    compass_two_id = (7 << 16) | (30 << 8) | (2 << 3) | 1
    compass_one_id = (6 << 16) | (118 << 8) | (1 << 3) | 1
    parameters = {"COMPASS_DEV_ID": compass_two_id, "COMPASS_DEV_ID1": compass_one_id}

    rows = diagnostics.device_rows(parameters)

    assert [row[0] for row in rows] == ["COMPASS1", "COMPASS1"]
    assert [row[3] for row in rows] == [30, 118]


@pytest.mark.parametrize("parameter_name", ["INS4_ACC_ID", "INS4_GYR_ID", "INS5_ACC_ID", "INS5_GYR_ID"])
def test_device_rows_include_fourth_and_fifth_imu(parameter_name: str) -> None:
    """GIVEN an extra IMU ID, WHEN diagnostics opens, THEN its device and IMU type are displayed."""
    device_id = (52 << 16) | (1 << 8) | (3 << 3) | 2

    rows = diagnostics.device_rows({parameter_name: device_id})

    assert rows == [(parameter_name.removesuffix("_ID"), "SPI", 3, 1, "ICM42688", None, f"{parameter_name}: {device_id}")]


@pytest.mark.parametrize(
    ("parameter_name", "device_type", "expected_type"),
    [
        ("INS_ACC_ID", 19, "MPU6000"),
        ("INS_GYR_ID", 33, "MPU6000"),
        ("INS_ACC2_ID", 24, "LSM9DS1"),
        ("INS_GYR2_ID", 38, "LSM9DS1"),
    ],
)
def test_device_types_omit_accelerometer_and_gyroscope_prefixes(
    parameter_name: str, device_type: int, expected_type: str
) -> None:
    """
    Accelerometer and gyroscope type names show the sensor model without category prefixes.

    GIVEN: Real device IDs whose enum names contain DEVTYPE_ACC_ or DEVTYPE_GYR_
    WHEN: Diagnostics derives the detected-device rows
    THEN: Only the type prefix is removed and all other device fields remain intact
    """
    device_id = (device_type << 16) | (1 << 8) | (2 << 3) | 2

    rows = diagnostics.device_rows({parameter_name: device_id})

    assert rows == [(parameter_name.removesuffix("_ID"), "SPI", 2, 1, expected_type, None, f"{parameter_name}: {device_id}")]


def test_user_sees_compass_priorities_matched_by_device_id_not_instance_number() -> None:
    """
    Each compass displays its configured priority rather than a duplicate priority-device row.

    GIVEN: Three compass devices with a priority order different from their instance order
    WHEN: Diagnostics derives the detected-device rows
    THEN: Priorities follow matching device IDs and other device categories have no priority
    """
    parameters = {
        "COMPASS_PRIO3_ID": 423681,
        "COMPASS_DEV_ID": 423425,
        "COMPASS_DEV_ID2": 423681,
        "COMPASS_DEV_ID3": 423937,
        "COMPASS_PRIO1_ID": 423937,
        "COMPASS_PRIO2_ID": 423425,
        "BARO1_DEVID": 423937,
    }

    rows = diagnostics.device_rows(parameters)

    assert [(row[0], row[5]) for row in rows] == [
        ("BARO1", None),
        ("COMPASS1", 2),
        ("COMPASS2", 3),
        ("COMPASS3", 1),
    ]
    assert rows[1][6] == "COMPASS_DEV_ID: 423425"
    assert diagnostics.device_rows(dict(reversed(list(parameters.items())))) == rows


@pytest.mark.parametrize("instance", range(1, 9))
def test_compass_names_use_instance_numbers_instead_of_dev_suffixes(instance: int) -> None:
    """
    All detected compasses have consistent instance names.

    GIVEN: A compass device-ID parameter, including additional detected compasses
    WHEN: Its row is derived
    THEN: The device name is COMPASS followed by its one-based instance number
    """
    parameter_name = f"COMPASS_DEV_ID{instance if instance > 1 else ''}"

    rows = diagnostics.device_rows({parameter_name: 423425})

    assert len(rows) == 1
    assert rows[0][0] == f"COMPASS{instance}"
    assert rows[0][5] is None
    assert rows[0][6] == f"{parameter_name}: 423425"


@pytest.mark.parametrize("priority_id", [0, -1, 423681, 423425.5, float("nan"), float("inf")])
def test_missing_or_invalid_compass_priority_does_not_assign_a_rank(priority_id: float) -> None:
    """
    A compass without a matching valid priority remains visible without an invented rank.

    GIVEN: A detected compass and an unset, nonmatching, or malformed priority ID
    WHEN: Diagnostics derives the device table
    THEN: Only the compass device is shown and its priority is None
    """
    rows = diagnostics.device_rows({"COMPASS_DEV_ID": 423425, "COMPASS_PRIO1_ID": priority_id})

    assert [(row[0], row[5]) for row in rows] == [("COMPASS1", None)]


def test_priority_parameters_without_detected_compasses_do_not_create_device_rows() -> None:
    """
    Priority parameters describe ordering, not additional devices.

    GIVEN: Stored compass priorities without any detected compass device-ID parameters
    WHEN: Diagnostics derives the table
    THEN: No priority-only device rows are created
    """
    assert diagnostics.device_rows({"COMPASS_PRIO1_ID": 423425, "COMPASS_PRIO2_ID": 423681}) == []


@pytest.mark.parametrize("priority_order", list(permutations((1, 2, 3))))
def test_duplicate_compass_priority_ids_use_the_highest_priority(priority_order: tuple[int, ...]) -> None:
    """
    Duplicate priority references do not make the displayed rank depend on parameter order.

    GIVEN: Multiple priority slots referencing the same detected compass
    WHEN: Diagnostics derives the table
    THEN: The lowest priority number is displayed once on the compass row
    """
    parameters = {"COMPASS_DEV_ID": 423425}
    parameters.update({f"COMPASS_PRIO{priority}_ID": 423425 for priority in priority_order})

    rows = diagnostics.device_rows(parameters)

    assert rows == [("COMPASS1", "I2C", 0, 118, "LSM9DS1", 1, "COMPASS_DEV_ID: 423425")]


@pytest.mark.parametrize(("elapsed", "expected"), [(4.999, "A" * 50 + "tail"), (5.0, None)])
def test_chunk_expiration_obeys_the_timeout_boundary(
    monkeypatch: pytest.MonkeyPatch, elapsed: float, expected: str | None
) -> None:
    """
    Expire unfinished diagnostics at the configured deadline.

    GIVEN: An unfinished diagnostic received at time zero
    WHEN: Its final chunk arrives just before or exactly at the timeout
    THEN: Only the continuation arriving before the deadline is assembled
    """
    now = [0.0]
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now[0])
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None

    now[0] = elapsed

    assert assembler.assemble(MAVLink_statustext_message(4, b"tail", id=42, chunk_seq=1)) == expected


def test_components_on_the_same_vehicle_cannot_mix_diagnostic_chunks() -> None:
    """
    Components have independent message sequences even within one vehicle.

    GIVEN: Two components using the same diagnostic message ID
    WHEN: Their chunks arrive interleaved
    THEN: Each completed message contains only its own component's text
    """
    assembler = diagnostics.StatusTextAssembler()
    for component, payload, sequence, expected in (
        (1, b"A" * 50, 0, None),
        (2, b"B" * 50, 0, None),
        (1, b"one", 1, "A" * 50 + "one"),
        (2, b"two", 1, "B" * 50 + "two"),
    ):
        message = MAVLink_statustext_message(4, payload, id=42, chunk_seq=sequence)
        message._header.srcSystem = 1  # pylint: disable=protected-access
        message._header.srcComponent = component  # pylint: disable=protected-access
        assert assembler.assemble(message) == expected


def test_pending_limit_discards_only_the_oldest_unfinished_diagnostic() -> None:
    """
    Keep recent unfinished messages when the pending-message limit is reached.

    GIVEN: One hundred unfinished diagnostics
    WHEN: A new message starts after restarting the newest pending message
    THEN: The oldest is evicted and recent messages still assemble correctly
    """
    assembler = diagnostics.StatusTextAssembler()
    for message_id in range(1, 101):
        assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=message_id, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"B" * 50, id=100, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"oldest", id=1, chunk_seq=1)) == "A" * 50 + "oldest"
    # Refill the completed slot so the next new message must evict ID 2.
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=1, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"C" * 50, id=101, chunk_seq=0)) is None

    assert assembler.assemble(MAVLink_statustext_message(4, b"old", id=2, chunk_seq=1)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"recent", id=1, chunk_seq=1)) == "A" * 50 + "recent"
    assert assembler.assemble(MAVLink_statustext_message(4, b"restarted", id=100, chunk_seq=1)) == "B" * 50 + "restarted"
    assert assembler.assemble(MAVLink_statustext_message(4, b"new", id=101, chunk_seq=1)) == "C" * 50 + "new"


@pytest.mark.parametrize("invalid_id", [float("nan"), float("inf"), -1, 0x1000000])
def test_invalid_device_and_priority_entries_do_not_hide_later_valid_compasses(invalid_id: float) -> None:
    """
    Malformed entries must not hide other detected devices or their priorities.

    GIVEN: Invalid device and priority entries before a valid compass
    WHEN: The device table is derived
    THEN: The valid compass remains visible with its configured rank
    """
    rows = diagnostics.device_rows(
        {"BARO1_DEVID": invalid_id, "COMPASS_PRIO1_ID": invalid_id, "COMPASS_DEV_ID": 423425, "COMPASS_PRIO2_ID": 423425}
    )

    assert rows == [("COMPASS1", "I2C", 0, 118, "LSM9DS1", 2, "COMPASS_DEV_ID: 423425")]


@pytest.mark.parametrize("parameter_name", ["ARSPD_DEVID", "AIRSPEED_DEVID"])
def test_airspeed_devices_use_the_airspeed_type_table(parameter_name: str) -> None:
    """
    Airspeed devices retain their category-specific sensor names.

    GIVEN: An airspeed device using either supported parameter prefix
    WHEN: Diagnostics derives its row
    THEN: The type comes from the airspeed table and no compass rank is assigned
    """
    device_id = (2 << 16) | (40 << 8) | (1 << 3) | 1

    rows = diagnostics.device_rows({parameter_name: device_id})

    assert rows == [
        (parameter_name.removesuffix("_DEVID"), "I2C", 1, 40, "AIRSPEED_MS4525", None, f"{parameter_name}: {device_id}")
    ]


@pytest.mark.parametrize("text", ["  café\x00ignored", "  café\x00ignored".encode()])
def test_standalone_text_transports_decode_utf8_and_discard_null_padding(text: str | bytes) -> None:
    """
    Text-only transports display the same diagnostic as wire-backed messages.

    GIVEN: A transport with a string or byte payload and no raw wire attribute
    WHEN: Its standalone diagnostic is assembled
    THEN: UTF-8 is preserved, null padding is discarded, and whitespace is trimmed
    """
    assert diagnostics.StatusTextAssembler().assemble(SimpleNamespace(text=text)) == "café"


def test_missing_text_attribute_defaults_to_an_empty_payload() -> None:
    """A message without either wire bytes or a text field has no diagnostic text."""
    assert diagnostics.status_text_bytes(object()) == b""


@pytest.mark.parametrize("other_source", [(1, 0), (0, 1)])
def test_missing_source_chunks_do_not_mix_with_a_real_zero_component(
    other_source: tuple[int, int],
) -> None:
    """Anonymous STATUSTEXT chunks remain separate from a real vehicle/component source."""
    assembler = diagnostics.StatusTextAssembler()
    anonymous_start = SimpleNamespace(id=42, chunk_seq=0, _text_raw=b"A" * 50)
    sourced_start = SimpleNamespace(
        id=42,
        chunk_seq=0,
        _text_raw=b"B" * 50,
        get_srcSystem=lambda: other_source[0],
        get_srcComponent=lambda: other_source[1],
    )
    anonymous_end = SimpleNamespace(id=42, chunk_seq=1, _text_raw=b"A tail")

    assert assembler.assemble(anonymous_start) is None
    assert assembler.assemble(sourced_start) is None
    assert assembler.assemble(anonymous_end) == "A" * 50 + "A tail"


@pytest.mark.parametrize(("system", "component"), [(None, None), (1, None), (None, 1), ("1", 1), (1, "1")])
def test_incomplete_source_identifiers_are_reported_as_unknown(system: object, component: object) -> None:
    """
    A source is known only when both numeric identifiers are available.

    GIVEN: A transport missing or misreporting one source identifier
    WHEN: Its packet source is requested
    THEN: No partial or nonnumeric source identifier is returned
    """
    message = SimpleNamespace(get_srcSystem=lambda: system, get_srcComponent=lambda: component)

    assert diagnostics.message_source(message) is None
    assert diagnostics.message_source(SimpleNamespace()) is None
    assert diagnostics.message_source(SimpleNamespace(get_srcSystem=lambda: 1)) is None
    assert diagnostics.message_source(SimpleNamespace(get_srcComponent=lambda: 1)) is None


@pytest.mark.parametrize(
    ("info", "master", "expected"),
    [
        pytest.param(SimpleNamespace(system_id="1", component_id="1"), None, None, id="disconnected"),
        pytest.param(
            SimpleNamespace(system_id="2", component_id="1"),
            SimpleNamespace(target_system=1, target_component=0),
            (2, 1),
            id="selected-ids-win",
        ),
        pytest.param(
            SimpleNamespace(system_id="", component_id=""),
            SimpleNamespace(target_system=1, target_component=1),
            (1, 1),
            id="connection-target-fallback",
        ),
        pytest.param(
            SimpleNamespace(system_id="x", component_id="1"),
            SimpleNamespace(target_system=3, target_component=0),
            None,
            id="nondecimal-id-falls-back",
        ),
        pytest.param(None, SimpleNamespace(target_system=1, target_component=0), None, id="broadcast-component-unknown"),
        pytest.param(None, SimpleNamespace(target_system=0, target_component=1), None, id="system-unknown"),
        pytest.param(None, SimpleNamespace(), None, id="no-targets"),
    ],
)
def test_selected_autopilot_source_prefers_heartbeat_ids(
    info: object, master: object, expected: tuple[int, int] | None
) -> None:
    """
    The selected autopilot is identified by its HEARTBEAT IDs, else by the connection target.

    GIVEN: Stored autopilot IDs and pymavlink connection targets in various states
    WHEN: The selected autopilot's source is resolved
    THEN: A source is returned only when both IDs are known and non-zero
    """
    assert selected_autopilot_source(info, master) == expected


def test_padded_chunk_without_source_or_sequence_metadata_completes_immediately() -> None:
    """
    A null-terminated first chunk is complete even with a full wire payload.

    GIVEN: A transport with no source or sequence metadata and fifty padded text bytes
    WHEN: Its first chunk is assembled
    THEN: The diagnostic is emitted immediately without waiting for a continuation
    """
    message = SimpleNamespace(id=42, text=b"ready\x00" + b"\x00" * 44)

    assert diagnostics.StatusTextAssembler().assemble(message) == "ready"


@pytest.mark.parametrize("chunked", [False, True])
def test_invalid_utf8_is_replaced_without_losing_the_diagnostic(chunked: bool) -> None:
    """
    Invalid text bytes do not prevent diagnostic display.

    GIVEN: A standalone or chunked diagnostic containing invalid UTF-8 and null padding
    WHEN: The complete message arrives
    THEN: Invalid bytes are replaced and text after the first null is discarded
    """
    assembler = diagnostics.StatusTextAssembler()
    if chunked:
        assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None
    message = MAVLink_statustext_message(4, b"\xff\x00ignored\x00", id=42 if chunked else 0, chunk_seq=1 if chunked else 0)

    assert assembler.assemble(message) == ("A" * 50 if chunked else "") + "\ufffd"


def test_completed_or_broken_sequences_cannot_accept_delayed_continuations() -> None:
    """
    Retired sequences cannot produce duplicate or misleading diagnostics.

    GIVEN: One completed diagnostic and another with a missing chunk
    WHEN: Delayed continuations arrive
    THEN: Both sequences remain discarded
    """
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"tail", id=42, chunk_seq=1)) == "A" * 50 + "tail"
    assert assembler.assemble(MAVLink_statustext_message(4, b"duplicate", id=42, chunk_seq=1)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"B" * 50, id=43, chunk_seq=0)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"gap", id=43, chunk_seq=2)) is None
    assert assembler.assemble(MAVLink_statustext_message(4, b"late", id=43, chunk_seq=1)) is None


def test_dronecan_devices_display_the_bus_protocol_as_the_sensor_type() -> None:
    """
    CAN device type fields represent node information rather than local sensor models.

    GIVEN: A detected compass on the DRONECAN bus
    WHEN: Its diagnostic row is derived
    THEN: The type identifies DRONECAN and the source parameter is retained
    """
    device_id = (7 << 16) | (42 << 8) | (1 << 3) | 3

    assert diagnostics.device_rows({"COMPASS_DEV_ID": device_id}) == [
        ("COMPASS1", "DRONECAN", 1, 42, "DRONECAN", None, f"COMPASS_DEV_ID: {device_id}")
    ]


@pytest.mark.parametrize("message_id", [None, "legacy"])
def test_legacy_transports_without_numeric_chunk_ids_display_full_length_text(message_id: str | None) -> None:
    """
    Legacy diagnostics must not wait for chunks their transport cannot identify.

    GIVEN: Fifty bytes of text with absent or nonnumeric chunk metadata
    WHEN: The diagnostic is assembled
    THEN: The complete text is displayed immediately
    """
    message = SimpleNamespace(text=b"A" * 50)
    if message_id is not None:
        message.id = message_id

    assert diagnostics.StatusTextAssembler().assemble(message) == "A" * 50


@pytest.mark.parametrize("sequence", [None, "1", -1, 256])
def test_malformed_chunk_numbers_do_not_crash_or_discard_a_valid_pending_message(sequence: object) -> None:
    """
    Reject malformed chunk metadata without corrupting an ongoing diagnostic.

    GIVEN: A valid unfinished message followed by an invalid chunk number
    WHEN: The invalid packet arrives before the valid continuation
    THEN: It is ignored and the valid diagnostic still completes
    """
    assembler = diagnostics.StatusTextAssembler()
    assert assembler.assemble(SimpleNamespace(id=42, chunk_seq=0, text=b"A" * 50)) is None

    assert assembler.assemble(SimpleNamespace(id=42, chunk_seq=sequence, text=b"invalid")) is None

    assert assembler.assemble(SimpleNamespace(id=42, chunk_seq=1, text=b"tail")) == "A" * 50 + "tail"


def test_long_diagnostic_can_finish_at_the_last_valid_chunk_number(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Accept the full range of MAVLink's unsigned eight-bit chunk numbers.

    GIVEN: A diagnostic spanning every valid chunk number
    WHEN: The final text arrives at chunk 255 before expiration
    THEN: The entire message is returned without truncation
    """
    monkeypatch.setattr(diagnostics, "monotonic", lambda: 0.0)
    assembler = diagnostics.StatusTextAssembler()
    for sequence in range(255):
        assert assembler.assemble(MAVLink_statustext_message(4, b"A" * 50, id=42, chunk_seq=sequence)) is None

    assert assembler.assemble(MAVLink_statustext_message(4, b"tail", id=42, chunk_seq=255)) == "A" * (50 * 255) + "tail"
