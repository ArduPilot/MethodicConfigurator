"""
Workflow decisions for the firmware upload window.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from enum import Enum, auto
from typing import NamedTuple

from ardupilot_methodic_configurator.data_model_firmware_upload import FirmwareUploadCancelledError


class CatalogRequest(NamedTuple):
    """Identify a catalog fetch and the board it is for."""

    request_id: int
    board_id: int


class UploadOutcome(Enum):
    """How to present a finished upload."""

    CANCELLED = auto()
    COMPLETED = auto()
    FAILED = auto()


class CloseAction(Enum):
    """What the window should do when asked to close."""

    WAIT = auto()
    CLOSE = auto()
    ANNOUNCE_RESTART = auto()


class FirmwareUploadWorkflow:
    """Own board, activity, and restart transitions on the window's thread."""

    def __init__(self) -> None:
        self._board_id: int | None = None
        self._connection_was_active: bool | None = None
        self._uploading = False
        self._catalog_request_id = 0
        self._pending_catalog: int | None = None
        self._restart_required = False
        self._restart_notified = False

    @property
    def restart_required(self) -> bool:
        """Whether the parent application needs a fresh session after the window closes."""
        return self._restart_required

    @property
    def can_monitor_connection(self) -> bool:
        """Catalog downloads do not hold the connection; Connect and upload do."""
        return self._connection_was_active is None and not self._uploading

    @property
    def can_connect(self) -> bool:
        """Whether the connection selector can open."""
        return self._board_id is None and self.can_monitor_connection

    @property
    def can_upload_custom(self) -> bool:
        """Whether a detected board can accept a local file, even during a catalog fetch."""
        return self._board_id is not None and self.can_monitor_connection

    @property
    def can_use_catalog(self) -> bool:
        """Whether to allow refresh and upload from the official catalog."""
        return self.can_upload_custom and self._pending_catalog is None

    def update_board(self, board_id: int | None) -> bool:
        """Record the observed board and return whether to clear catalog choices."""
        if board_id is not None and board_id == self._board_id:
            return False
        self._board_id = board_id
        self._pending_catalog = None
        return True

    def connection_lost(self, *, port_removed: bool, has_link: bool) -> bool:
        """Record an idle disconnect and tell the adapter to refresh the board."""
        if not self.can_monitor_connection or self._board_id is None or (has_link and not port_removed):
            return False
        self._restart_required = True
        self.update_board(None)
        return True

    def begin_connect(self, *, has_link: bool) -> bool:
        """Reserve the connection while the selector is open."""
        if not self.can_connect:
            return False
        self._connection_was_active = has_link
        return True

    def finish_connect(self, *, has_link: bool) -> None:
        """Require a restart if Connect established a link during this session."""
        if self._connection_was_active is False and has_link:
            self._restart_required = True
        self._connection_was_active = None

    def begin_catalog(self) -> CatalogRequest | None:
        """Issue a catalog request for the current board when one can start."""
        if self._board_id is None or not self.can_use_catalog:
            return None
        self._catalog_request_id += 1
        self._pending_catalog = self._catalog_request_id
        return CatalogRequest(self._catalog_request_id, self._board_id)

    def finish_catalog(self, request_id: int) -> bool:
        """Consume a current reply once; ignore replies invalidated by another transition."""
        if request_id != self._pending_catalog:
            return False
        self._pending_catalog = None
        return True

    def begin_upload(self, board_id: int, *, official: bool) -> bool:
        """Recheck eligibility after confirmation, then take ownership from the catalog."""
        allowed = self.can_use_catalog if official else self.can_upload_custom
        if not allowed or board_id != self._board_id:
            return False
        self._pending_catalog = None
        self._uploading = True
        return True

    def finish_upload(self, error: Exception | None) -> UploadOutcome | None:
        """End the active upload and record any restart requirement."""
        if not self._uploading:
            return None
        self._uploading = False
        if isinstance(error, FirmwareUploadCancelledError):
            return UploadOutcome.CANCELLED
        self._restart_required = True
        return UploadOutcome.COMPLETED if error is None else UploadOutcome.FAILED

    def showing_restart_notice(self) -> None:
        """Record that the adapter is presenting the restart instruction."""
        self._restart_notified = True

    def close_action(self, *, embedded: bool) -> CloseAction:
        """Refuse close during owned work and avoid repeating the restart instruction."""
        if not self.can_monitor_connection:
            return CloseAction.WAIT
        if embedded and self._restart_required and not self._restart_notified:
            return CloseAction.ANNOUNCE_RESTART
        return CloseAction.CLOSE
