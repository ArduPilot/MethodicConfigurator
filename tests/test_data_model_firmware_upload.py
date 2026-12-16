#!/usr/bin/env python3

"""
Unit tests for the firmware upload domain model.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import base64
import hashlib
import json
import struct
import zlib
from pathlib import Path

import pytest

from ardupilot_methodic_configurator import backend_flightcontroller_bootloader as bootloader
from ardupilot_methodic_configurator import data_model_firmware_upload as fw
from ardupilot_methodic_configurator.data_model_firmware_upload_workflow import (
    CloseAction,
    FirmwareUploadWorkflow,
    UploadOutcome,
)

# pylint: disable=redefined-outer-name, too-few-public-methods, too-many-return-statements


@pytest.mark.parametrize("board_after_disconnect", [9, 50])
def test_catalog_reply_cannot_restore_choices_after_disconnection(board_after_disconnect: int) -> None:
    """
    Reconnecting starts a fresh catalog even for the same board ID.

    GIVEN a catalog fetch for a connected board,
    WHEN its port disappears and a board is connected afterwards,
    THEN the old reply is ignored and only the new request can supply choices.
    """
    workflow = FirmwareUploadWorkflow()
    workflow.update_board(9)
    old_request = workflow.begin_catalog()
    assert old_request is not None

    assert not workflow.connection_lost(port_removed=False, has_link=True)
    assert workflow.connection_lost(port_removed=True, has_link=False)
    assert workflow.can_connect
    assert not workflow.finish_catalog(old_request.request_id)
    workflow.update_board(board_after_disconnect)
    new_request = workflow.begin_catalog()
    assert new_request is not None
    assert new_request.board_id == board_after_disconnect

    assert not workflow.finish_catalog(old_request.request_id)
    assert not workflow.can_use_catalog
    assert workflow.finish_catalog(new_request.request_id)
    assert workflow.can_use_catalog
    assert not workflow.finish_catalog(new_request.request_id)
    assert workflow.close_action(embedded=True) is CloseAction.ANNOUNCE_RESTART


def test_switching_boards_replaces_the_pending_catalog() -> None:
    """
    A previous board's catalog cannot block the current board's catalog.

    GIVEN a catalog fetch still in flight,
    WHEN a different board is observed,
    THEN its catalog can start immediately and the old reply cannot end the new request.
    """
    workflow = FirmwareUploadWorkflow()
    workflow.update_board(9)
    old_request = workflow.begin_catalog()
    assert old_request is not None

    assert workflow.update_board(50)
    current = workflow.begin_catalog()
    assert current is not None
    assert current.board_id == 50
    assert not workflow.finish_catalog(old_request.request_id)
    assert workflow.finish_catalog(current.request_id)


def test_custom_upload_supersedes_catalog_and_blocks_close_until_completion() -> None:
    """
    Only the upload controls the window after it takes ownership of the board.

    GIVEN a board loading the official catalog,
    WHEN the user starts uploading a local APJ and tries to close the window,
    THEN the catalog reply cannot interrupt the upload and closing waits for its result.
    """
    workflow = FirmwareUploadWorkflow()
    workflow.update_board(9)
    request = workflow.begin_catalog()
    assert request is not None
    assert workflow.close_action(embedded=True) is CloseAction.CLOSE
    assert not workflow.begin_upload(9, official=True)

    assert workflow.begin_upload(9, official=False)
    assert workflow.close_action(embedded=True) is CloseAction.WAIT
    assert not workflow.can_monitor_connection
    assert not workflow.finish_catalog(request.request_id)
    assert not workflow.begin_upload(9, official=False)
    assert workflow.finish_upload(fw.FirmwareUploadCancelledError("cancelled")) is UploadOutcome.CANCELLED

    assert not workflow.finish_catalog(request.request_id)
    assert workflow.close_action(embedded=True) is CloseAction.CLOSE
    assert not workflow.restart_required


@pytest.mark.parametrize("was_connected", [False, True])
def test_connect_then_safe_cancellation_preserves_restart_decision(was_connected: bool) -> None:
    """
    Safe cancellation cannot clear a restart required by Connect.

    GIVEN the window opens the connection selector and then detects a board,
    WHEN the user safely cancels an upload,
    THEN only a newly established link requires restart, and standalone close stays silent.
    """
    workflow = FirmwareUploadWorkflow()
    assert workflow.begin_connect(has_link=was_connected)
    assert workflow.close_action(embedded=True) is CloseAction.WAIT
    workflow.finish_connect(has_link=True)
    workflow.update_board(9)

    assert workflow.begin_upload(9, official=False)
    assert workflow.finish_upload(fw.FirmwareUploadCancelledError("cancelled")) is UploadOutcome.CANCELLED

    assert workflow.restart_required is not was_connected
    assert workflow.close_action(embedded=False) is CloseAction.CLOSE
    assert workflow.close_action(embedded=True) is (CloseAction.CLOSE if was_connected else CloseAction.ANNOUNCE_RESTART)


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (None, UploadOutcome.COMPLETED),
        (fw.FirmwareCompatibilityError("wrong board"), UploadOutcome.FAILED),
        (fw.FirmwareBootloaderRecoveryError("recovery failed"), UploadOutcome.FAILED),
    ],
)
def test_cancelling_retry_keeps_restart_required_without_repeating_notice(
    error: Exception | None, outcome: UploadOutcome
) -> None:
    """
    A safe retry cancellation leaves the previous upload's restart decision intact.

    GIVEN a completed or failed upload that prompted the user to restart AMC,
    WHEN a subsequent upload is safely cancelled,
    THEN the window can close without another notice and AMC still needs restarting.
    """
    workflow = FirmwareUploadWorkflow()
    workflow.update_board(9)
    assert workflow.begin_upload(9, official=False)
    assert workflow.finish_upload(error) is outcome
    assert workflow.close_action(embedded=True) is CloseAction.ANNOUNCE_RESTART
    workflow.showing_restart_notice()

    assert workflow.begin_upload(9, official=False)
    assert workflow.finish_upload(fw.FirmwareUploadCancelledError("cancelled")) is UploadOutcome.CANCELLED

    assert workflow.restart_required
    assert workflow.close_action(embedded=True) is CloseAction.CLOSE


def test_upload_confirmation_for_a_previously_observed_board_is_rejected() -> None:
    """
    Preparation approval applies to the board ID shown in the dialog.

    GIVEN the user is confirming firmware for a detected board,
    WHEN that board is replaced while the dialog is open,
    THEN the accepted dialog cannot start an upload for the previous board.
    """
    workflow = FirmwareUploadWorkflow()
    workflow.update_board(9)
    assert workflow.can_upload_custom

    workflow.update_board(50)

    assert not workflow.begin_upload(9, official=False)
    assert workflow.begin_upload(50, official=False)


def write_apj(tmp_path: Path, image: bytes, **overrides: object) -> Path:
    desc: dict[str, object] = {
        "board_id": 9,
        "image_size": len(image),
        "image": base64.b64encode(zlib.compress(image)).decode(),
        "version": "4.6.0",
        "git_identity": "abc1234",
    }
    desc.update(overrides)
    path = tmp_path / "arducopter.apj"
    path.write_text(json.dumps(desc), encoding="utf-8")
    return path


@pytest.fixture
def small_image() -> bytes:
    return bytes(range(256)) * 3 + b"\x01\x02\x03"  # 771 bytes, not a multiple of 4


class TestApjLoading:
    """User selects a firmware file and the model tells them what it is before touching the board."""

    def test_user_sees_metadata_from_a_valid_apj_file(self, tmp_path: Path, small_image: bytes) -> None:
        """
        Test user sees metadata from a valid apj file.

        GIVEN: a well formed APJ file
        WHEN: it is loaded
        THEN: metadata comes from the descriptor and the image is padded to 4 bytes with 0xFF
        """
        image = bootloader.load_apj(write_apj(tmp_path, small_image))

        assert image.metadata.board_id == 9
        assert image.metadata.image_size == len(small_image)
        assert image.metadata.firmware_version == "4.6.0"
        assert image.metadata.board_revision is None
        assert image.metadata.apj_sha256 == hashlib.sha256((tmp_path / "arducopter.apj").read_bytes()).hexdigest()
        assert image.image == small_image + b"\xff"
        assert len(image.image) % 4 == 0
        assert image.extf_image == b""

    def test_user_can_load_an_external_only_apj_file(self, tmp_path: Path) -> None:
        """
        An APJ may contain only an external-flash image.

        GIVEN: An APJ descriptor with an empty internal image and external payload
        WHEN: It is loaded for firmware upload
        THEN: The empty internal region is accepted and the external payload is preserved
        """
        external_image = b"ext"
        image = bootloader.load_apj(
            write_apj(
                tmp_path,
                b"",
                extf_image_size=len(external_image),
                extf_image=base64.b64encode(zlib.compress(external_image)).decode(),
            )
        )

        assert image.metadata.image_size == 0
        assert image.metadata.extf_image_size == len(external_image)
        assert image.image == b""
        assert image.extf_image == external_image + b"\xff"

    def test_user_gets_a_clear_error_for_a_non_apj_file(self, tmp_path: Path) -> None:
        """
        Test user gets a clear error for a non apj file.

        GIVEN: a .bin file
        WHEN: the user tries to load it
        THEN: a typed file error explains only .apj is supported
        """
        path = tmp_path / "arducopter.bin"
        path.write_bytes(b"\x00" * 16)

        with pytest.raises(fw.FirmwareFileError, match=r"only \.apj"):
            bootloader.load_apj(path)

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            ("not json", "descriptor"),
            ("[1, 2]", "not a JSON object"),
            (json.dumps({"board_id": 9, "image_size": 4, "image": "!!notbase64!!"}), "base64"),
            (json.dumps({"board_id": 9, "image_size": 4, "image": base64.b64encode(b"notzlib").decode()}), "zlib"),
            (json.dumps({"image_size": 4, "image": base64.b64encode(zlib.compress(b"abcd")).decode()}), "metadata"),
            (
                json.dumps({"board_id": 9, "image_size": 99, "image": base64.b64encode(zlib.compress(b"abcd")).decode()}),
                "image_size",
            ),
        ],
    )
    def test_malformed_apj_is_rejected_before_any_serial_access(self, tmp_path: Path, content: str, reason: str) -> None:
        """
        Test malformed apj is rejected before any serial access.

        GIVEN: a corrupt or inconsistent APJ file
        WHEN: it is loaded
        THEN: a FirmwareFileError names the problem
        """
        path = tmp_path / "bad.apj"
        path.write_text(content, encoding="utf-8")

        with pytest.raises(fw.FirmwareFileError, match=reason):
            bootloader.load_apj(path)

    def test_oversized_image_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Test oversized image is rejected.

        GIVEN: an APJ whose image decompresses beyond the sanity bound
        WHEN: it is loaded
        THEN: it is refused instead of allocating the whole thing
        """
        monkeypatch.setattr(fw, "MAX_IMAGE_SIZE", 1024)
        big = b"\x00" * 4096
        path = write_apj(tmp_path, big)

        with pytest.raises(fw.FirmwareFileError, match="exceeds"):
            bootloader.load_apj(path)

    def test_crc_matches_the_reference_uploader_computation(self, tmp_path: Path, small_image: bytes) -> None:
        """
        Test crc matches the reference uploader computation.

        GIVEN: a loaded image and a flash size larger than the image
        WHEN: the CRC is computed
        THEN: it equals ArduPilot's raw CRC-32 over the image padded with 0xFF up to flash size
        """
        image = bootloader.load_apj(write_apj(tmp_path, small_image))
        flash_size = 2048
        expected = fw.bootloader_crc32(image.image + b"\xff" * (flash_size - len(image.image)))

        assert image.crc(flash_size) == expected

    def test_crc_rejects_an_unaligned_flash_size(self, tmp_path: Path) -> None:
        """CRC cannot safely represent an unaligned bootloader flash region."""
        image = bootloader.load_apj(write_apj(tmp_path, b"abcd"))
        flash_size = 7

        with pytest.raises(ValueError, match="multiple of four"):
            image.crc(flash_size)

    def test_crc_matches_ardupilot_uploader_known_vector(self) -> None:
        """The uploader's raw CRC state is not Python's finalized binascii CRC-32."""
        assert fw.bootloader_crc32(b"abc") == 0xCA6598D0
        assert fw.bootloader_crc32(b"bc", fw.bootloader_crc32(b"a")) == 0xCA6598D0

    def test_external_crc_uses_only_the_declared_unpadded_payload(self, tmp_path: Path) -> None:
        external_image = b"ext"
        image = bootloader.load_apj(
            write_apj(
                tmp_path,
                b"abcd",
                extf_image_size=len(external_image),
                extf_image=base64.b64encode(zlib.compress(external_image)).decode(),
            )
        )

        assert image.extf_image == external_image + b"\xff"
        assert image.extf_crc() == fw.bootloader_crc32(external_image)

    def test_valid_board_revision_is_preserved(self, tmp_path: Path) -> None:
        image = bootloader.load_apj(write_apj(tmp_path, b"abcd", board_revision=7))

        assert image.metadata.board_revision == 7


class TestCompatibility:
    """The model refuses to flash anything that does not match the detected board."""

    @pytest.fixture
    def image(self, tmp_path: Path, small_image: bytes) -> fw.FirmwareImage:
        return bootloader.load_apj(write_apj(tmp_path, small_image))

    def test_matching_board_and_enough_flash_is_accepted(self, image: fw.FirmwareImage) -> None:
        fw.check_compatibility(image, fw.BootloaderInfo(5, 9, 0, 2048))

    def test_board_id_mismatch_is_refused_by_default(self, image: fw.FirmwareImage) -> None:
        with pytest.raises(fw.FirmwareCompatibilityError, match="board_id 9, board reports 42"):
            fw.check_compatibility(image, fw.BootloaderInfo(5, 42, 0, 2048))

    def test_board_id_mismatch_cannot_be_overridden(self, image: fw.FirmwareImage) -> None:
        with pytest.raises(fw.FirmwareCompatibilityError, match="board_id 9, board reports 42"):
            fw.check_compatibility(image, fw.BootloaderInfo(5, 42, 0, 2048))

    def test_bootloader_must_match_the_connected_board_when_known(self, image: fw.FirmwareImage) -> None:  # pylint: disable=unused-argument
        with pytest.raises(fw.FirmwareTargetMismatchError, match="differs from connected"):
            fw.check_bootloader_matches_connected_board(fw.BootloaderInfo(5, 9, 0, 2048), 42)

    def test_missing_connected_board_identity_does_not_block_upload(self, image: fw.FirmwareImage) -> None:  # pylint: disable=unused-argument
        fw.check_bootloader_matches_connected_board(fw.BootloaderInfo(5, 9, 0, 2048), None)

    def test_image_larger_than_flash_is_refused(self, image: fw.FirmwareImage) -> None:
        with pytest.raises(fw.FirmwareCompatibilityError, match="exceeds flash"):
            fw.check_compatibility(image, fw.BootloaderInfo(5, 9, 0, 512))

    def test_unaligned_bootloader_flash_size_is_refused(self, image: fw.FirmwareImage) -> None:
        with pytest.raises(fw.FirmwareCompatibilityError, match="invalid flash size"):
            fw.check_compatibility(image, fw.BootloaderInfo(5, 9, 0, 513))

    def test_reconnected_firmware_board_identity_is_required(self, image: fw.FirmwareImage) -> None:
        with pytest.raises(fw.FirmwareIdentityError, match="did not report an APJ board_id"):
            fw.verify_reconnected_firmware(image, board_id="")

        with pytest.raises(fw.FirmwareIdentityError, match="board_id 42"):
            fw.verify_reconnected_firmware(image, board_id="42")

        fw.verify_reconnected_firmware(image, board_id="9")

    @pytest.mark.parametrize(
        ("reported", "expected"),
        [("9", 9), (9, 9), ("0", 0), ("-1", None), ("", None), ("not-a-number", None), (None, None)],
    )
    def test_reported_apj_board_id_is_a_non_negative_integer_or_none(self, reported: object, expected: int | None) -> None:
        assert fw.parse_apj_board_id(reported) == expected

    def test_trusted_digest_must_match_the_complete_apj_descriptor(self, image: fw.FirmwareImage) -> None:
        fw.verify_expected_firmware_digest(image, image.metadata.apj_sha256.upper())

        with pytest.raises(fw.FirmwareIntegrityError, match="does not match"):
            fw.verify_expected_firmware_digest(image, hashlib.sha256(b"unrelated").hexdigest())

    def test_trusted_digest_rejects_board_metadata_tampering(self, tmp_path: Path) -> None:
        """
        A trusted digest covers APJ metadata as well as the firmware payload.

        GIVEN: A trusted digest was recorded for an APJ descriptor
        WHEN: The same payload is rewritten with a different board ID
        THEN: The descriptor is rejected before upload
        """
        original_path = write_apj(tmp_path, b"abcd", board_id=9)
        trusted_digest = hashlib.sha256(original_path.read_bytes()).hexdigest()
        tampered_path = tmp_path / "tampered.apj"
        tampered_path.write_bytes(write_apj(tmp_path, b"abcd", board_id=42).read_bytes())

        with pytest.raises(fw.FirmwareIntegrityError, match="does not match"):
            fw.verify_expected_firmware_digest(bootloader.load_apj(tampered_path), trusted_digest)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("board_id", True),
            ("board_id", 9.9),
            ("image_size", False),
            ("image_size", 4.9),
            ("extf_image_size", 0.1),
            ("board_revision", True),
        ],
    )
    def test_boolean_and_float_metadata_are_rejected(self, tmp_path: Path, field: str, value: object) -> None:
        """
        APJ integer metadata rejects values that would be silently coerced.

        GIVEN: An APJ descriptor contains boolean or floating-point metadata
        WHEN: The descriptor is loaded for firmware upload
        THEN: Loading fails with a metadata validation error
        """
        overrides = {field: value}
        with pytest.raises(fw.FirmwareFileError, match="metadata"):
            bootloader.load_apj(write_apj(tmp_path, b"abcd", **overrides))

    @pytest.mark.parametrize("revision", [1, 6])
    def test_unsupported_bootloader_revision_is_refused(self, image: fw.FirmwareImage, revision: int) -> None:
        with pytest.raises(fw.BootloaderProtocolError, match="revision"):
            fw.check_compatibility(image, fw.BootloaderInfo(revision, 9, 0, 2048))


class TestStateMachine:
    """Cancellation is only offered while it is still safe."""

    def test_happy_path_walks_every_stage_in_order(self) -> None:
        """
        The happy path confirms the image after bootloader identification.

        GIVEN: A firmware upload starts in the idle state
        WHEN: The state machine advances through the successful workflow
        THEN: Bootloader identification precedes confirmation and erase
        """
        stage = fw.UploadStage.IDLE
        for target in (
            fw.UploadStage.INSPECTING,
            fw.UploadStage.ENTERING_BOOTLOADER,
            fw.UploadStage.IDENTIFYING,
            fw.UploadStage.AWAITING_CONFIRMATION,
            fw.UploadStage.ERASING,
            fw.UploadStage.PROGRAMMING,
            fw.UploadStage.VERIFYING,
            fw.UploadStage.REBOOTING,
            fw.UploadStage.RECONNECTING,
            fw.UploadStage.COMPLETED,
        ):
            stage = fw.next_stage(stage, target)
        assert stage is fw.UploadStage.COMPLETED

    def test_user_can_cancel_before_the_flash_is_erased(self) -> None:
        assert fw.next_stage(fw.UploadStage.AWAITING_CONFIRMATION, fw.UploadStage.CANCELLED) is fw.UploadStage.CANCELLED
        assert fw.next_stage(fw.UploadStage.IDENTIFYING, fw.UploadStage.CANCELLED) is fw.UploadStage.CANCELLED

    def test_dual_region_upload_can_return_to_erasing_for_the_internal_image(self) -> None:
        """The state machine permits external verification before internal flashing."""
        stage = fw.UploadStage.IDLE
        for target in (
            fw.UploadStage.INSPECTING,
            fw.UploadStage.ENTERING_BOOTLOADER,
            fw.UploadStage.IDENTIFYING,
            fw.UploadStage.AWAITING_CONFIRMATION,
            fw.UploadStage.ERASING,
            fw.UploadStage.PROGRAMMING,
            fw.UploadStage.VERIFYING,
            fw.UploadStage.ERASING,
            fw.UploadStage.PROGRAMMING,
            fw.UploadStage.VERIFYING,
            fw.UploadStage.REBOOTING,
            fw.UploadStage.RECONNECTING,
            fw.UploadStage.COMPLETED,
        ):
            stage = fw.next_stage(stage, target)

        assert stage is fw.UploadStage.COMPLETED

    @pytest.mark.parametrize("stage", [fw.UploadStage.ERASING, fw.UploadStage.PROGRAMMING, fw.UploadStage.VERIFYING])
    def test_user_cannot_cancel_once_the_flash_is_being_written(self, stage: fw.UploadStage) -> None:
        with pytest.raises(ValueError, match=f"cannot cancel during {stage.value}") as error:
            fw.next_stage(stage, fw.UploadStage.CANCELLED)
        assert str(error.value) == f"cannot cancel during {stage.value}"

    def test_any_stage_can_fail(self) -> None:
        assert fw.next_stage(fw.UploadStage.PROGRAMMING, fw.UploadStage.FAILED) is fw.UploadStage.FAILED

    def test_skipping_a_stage_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="illegal transition inspecting -> erasing") as error:
            fw.next_stage(fw.UploadStage.INSPECTING, fw.UploadStage.ERASING)
        assert str(error.value) == "illegal transition inspecting -> erasing"

    def test_terminal_stages_do_not_move(self) -> None:
        with pytest.raises(ValueError, match="completed is terminal") as error:
            fw.next_stage(fw.UploadStage.COMPLETED, fw.UploadStage.IDLE)
        assert str(error.value) == "completed is terminal"


class FakeBootloader:
    """
    Minimal rev 5 bootloader behind a byte pipe.

    It consumes exactly what the codec encodes and answers like the real protocol, so a
    mismatch between encoder and decoder fails here instead of on hardware.
    """

    def __init__(self, board_id: int = 9, flash_size: int = 2048) -> None:
        self.board_id = board_id
        self.flash_size = flash_size
        self.flash = b""
        self.erased = False
        self.rebooted = False

    def exchange(self, request: bytes) -> bytes:  # noqa: PLR0911
        assert request.endswith(bootloader.EOC)
        cmd, body = request[0:1], request[1:-1]
        if cmd == bootloader.GET_SYNC:
            return bootloader.INSYNC + bootloader.OK
        if cmd == bootloader.GET_DEVICE:
            values = {
                bootloader.INFO_BL_REV: 5,
                bootloader.INFO_BOARD_ID: self.board_id,
                bootloader.INFO_BOARD_REV: 0,
                bootloader.INFO_FLASH_SIZE: self.flash_size,
                bootloader.INFO_EXTF_SIZE: 0,
            }
            return struct.pack("<I", values[body]) + bootloader.INSYNC + bootloader.OK
        if cmd == bootloader.CHIP_ERASE:
            self.erased, self.flash = True, b""
            return bootloader.INSYNC + bootloader.OK
        if cmd == bootloader.PROG_MULTI:
            if not self.erased:
                return bootloader.INSYNC + bootloader.FAILED
            length, chunk = body[0], body[1:]
            assert len(chunk) == length
            self.flash += chunk
            return bootloader.INSYNC + bootloader.OK
        if cmd == bootloader.GET_CRC:
            padded = self.flash + b"\xff" * (self.flash_size - len(self.flash))
            return struct.pack("<I", fw.bootloader_crc32(padded)) + bootloader.INSYNC + bootloader.OK
        if cmd == bootloader.REBOOT:
            self.rebooted = True
            return bootloader.INSYNC + bootloader.OK
        return bootloader.INSYNC + bootloader.INVALID


def identify(bl: FakeBootloader) -> fw.BootloaderInfo:
    bootloader.decode_sync(bl.exchange(bootloader.encode_get_sync()))

    def info(param: bytes) -> int:
        reply = bl.exchange(bootloader.encode_get_device(param))
        bootloader.decode_sync(reply[4:])
        return bootloader.decode_uint32(reply[:4])

    return fw.BootloaderInfo(
        info(bootloader.INFO_BL_REV),
        info(bootloader.INFO_BOARD_ID),
        info(bootloader.INFO_BOARD_REV),
        info(bootloader.INFO_FLASH_SIZE),
        info(bootloader.INFO_EXTF_SIZE),
    )


class TestBootloaderCodec:
    """Encoders and decoders agree with a fake bootloader on the full erase, program, verify sequence."""

    def test_full_upload_sequence_verifies_against_fake_bootloader(self, tmp_path: Path, small_image: bytes) -> None:
        """
        Test full upload sequence verifies against fake bootloader.

        GIVEN: a loaded image and a fake bootloader with a matching board id
        WHEN: identify, erase, program every chunk, then GET_CRC
        THEN: the bootloader CRC equals the image CRC and the reboot is acknowledged
        """
        image = bootloader.load_apj(write_apj(tmp_path, small_image))
        bl = FakeBootloader()

        info = identify(bl)
        fw.check_compatibility(image, info)
        bootloader.decode_sync(bl.exchange(bootloader.encode_chip_erase()))
        chunk_count = 0
        for chunk in bootloader.program_chunks(image.image):
            bootloader.decode_sync(bl.exchange(bootloader.encode_prog_multi(chunk)))
            chunk_count += 1
        crc_reply = bl.exchange(bootloader.encode_get_crc())
        bootloader.decode_sync(crc_reply[4:])
        bootloader.decode_sync(bl.exchange(bootloader.encode_reboot()))

        assert info == fw.BootloaderInfo(5, 9, 0, 2048, 0)
        assert chunk_count == -(-len(image.image) // bootloader.PROG_MULTI_MAX)
        assert bl.flash == image.image
        assert bootloader.decode_uint32(crc_reply[:4]) == image.crc(info.flash_size)
        assert bl.rebooted

    def test_programming_before_erase_surfaces_as_a_protocol_error(self, tmp_path: Path, small_image: bytes) -> None:
        image = bootloader.load_apj(write_apj(tmp_path, small_image))
        bl = FakeBootloader()
        first_chunk = next(bootloader.program_chunks(image.image))

        with pytest.raises(fw.BootloaderProtocolError, match="OPERATION FAILED"):
            bootloader.decode_sync(bl.exchange(bootloader.encode_prog_multi(first_chunk)))

    @pytest.mark.parametrize(
        ("reply", "reason"),
        [
            (b"", "short reply"),
            (b"\x00\x10", "expected INSYNC"),
            (bootloader.INSYNC + bootloader.INVALID, "INVALID"),
            (bootloader.INSYNC + bootloader.BAD_SILICON_REV, "silicon"),
            (bootloader.INSYNC + b"\x7f", "unexpected status"),
        ],
    )
    def test_bad_sync_replies_are_typed_errors(self, reply: bytes, reason: str) -> None:
        with pytest.raises(fw.BootloaderProtocolError, match=reason):
            bootloader.decode_sync(reply)

    @pytest.mark.parametrize("length", [0, 3, bootloader.PROG_MULTI_MAX + 4])
    def test_prog_multi_refuses_chunks_the_bootloader_would_reject(self, length: int) -> None:
        with pytest.raises(ValueError, match="PROG_MULTI"):
            bootloader.encode_prog_multi(b"\x00" * length)

    def test_read_multi_encodes_length_byte(self) -> None:
        assert bootloader.encode_read_multi(252) == bootloader.READ_MULTI + b"\xfc" + bootloader.EOC
        with pytest.raises(ValueError, match="READ_MULTI"):
            bootloader.encode_read_multi(253)

    def test_short_uint32_reply_is_a_protocol_error(self) -> None:
        with pytest.raises(fw.BootloaderProtocolError, match="4 bytes"):
            bootloader.decode_uint32(b"\x01\x02")
