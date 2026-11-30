"""
Obtain a verified release asset from the ArduPilot Methodic Configurator GitHub releases.

This module owns the trust policy for downloaded update files: where they may come from, which SHA256 they must
match, and which size and format they must have. Callers only see download_verified_asset().

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
import hashlib
import os
import re
from collections.abc import Callable
from logging import error as logging_error
from logging import warning as logging_warning
from typing import Any, Protocol
from urllib.parse import urlparse

from httpx2 import HTTPError as httpx2_HTTPError
from httpx2 import InvalidURL as httpx2_InvalidURL
from httpx2 import get as httpx2_get

from ardupilot_methodic_configurator import _

ProgressCallback = Callable[[float, str], None]

HASH_BLOCK_SIZE = 8192
MIN_ASSET_SIZE = 1024
TRUSTED_DOWNLOAD_PATH_PREFIX = "/ArduPilot/MethodicConfigurator/releases/download/"


class Downloader(Protocol):  # pylint: disable=too-few-public-methods
    """Fetches *url* into *local_filename* and returns True on success."""

    def __call__(self, url: str, local_filename: str, progress_callback: ProgressCallback | None) -> bool: ...


def get_expected_sha256_from_release(release_info: dict[str, Any], filename: str, timeout: int = 30) -> str | None:
    """
    Try to obtain the expected SHA256 for a release asset.

    This first checks the asset's digest field (GitHub-computed SHA256),
    then searches release assets for checksum files (SHA256SUMS, *.sha256,
    checksums.txt) and parses them for the given filename.
    """
    if not release_info or not filename:
        return None

    assets = release_info.get("assets", [])

    # First, check if the asset itself has a digest field (GitHub-computed SHA256)
    for asset in assets:
        if asset.get("name") == filename:
            digest = asset.get("digest", "")
            if digest.startswith("sha256:"):
                return str(digest[7:])  # Remove "sha256:" prefix

    # Next, search for checksum files in release assets
    for asset in assets:
        name = asset.get("name", "")
        lname = name.lower()
        if any(k in lname for k in ("sha256", "checksum", "checksums", "sha256sums", "sha256sum")) or lname.endswith(".txt"):
            url = asset.get("browser_download_url")
            if not url:
                continue
            try:
                resp = httpx2_get(url, timeout=timeout, follow_redirects=True)
                resp.raise_for_status()
                text = resp.text
                # look for lines like: <hash>  filename
                m = re.search(r"([A-Fa-f0-9]{64})\s+\*?" + re.escape(filename), text)
                if m:
                    return m.group(1)
                # otherwise use first 64-hex found
                m2 = re.search(r"([A-Fa-f0-9]{64})", text)
                if m2:
                    return m2.group(1)
            except (httpx2_HTTPError, httpx2_InvalidURL, OSError):
                continue

    return None


def _validate_github_url(url: str) -> bool:
    """Validate that URL is from the trusted GitHub releases download path."""
    # Parse and normalise before checking — guards against leading/trailing whitespace,
    # scheme case differences, and github.com appearing only in the path.
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        logging_error(_("Installer URL must use HTTPS: %s"), url)
        return False
    if parsed.hostname != "github.com":
        logging_error(_("Installer URL must be from github.com: %s"), url)
        return False
    if not parsed.path.startswith(TRUSTED_DOWNLOAD_PATH_PREFIX):
        logging_error(_("Installer URL must point to an ArduPilot/MethodicConfigurator release asset: %s"), url)
        return False
    return True


def _compute_sha256(path: str) -> str:
    """Compute SHA256 hex digest for a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(HASH_BLOCK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_installer_integrity(path: str, expected_sha256: str | None) -> bool:
    """
    Verify SHA256 checksum of downloaded installer.

    If no expected SHA256 could be obtained, log a warning and let validation continue.
    A checksum read error or mismatch rejects the file.
    """
    if not expected_sha256:
        logging_warning(_("could not get expected SHA256 checksum from github.com"))
        return True

    try:
        actual_hash = _compute_sha256(path)
    except OSError as e:
        logging_error(_("Failed to verify downloaded file checksum: %s"), e)
        with contextlib.suppress(OSError, FileNotFoundError):
            os.remove(path)
        return False
    if actual_hash.lower() != expected_sha256.lower():
        logging_error(_("SHA256 mismatch for downloaded installer: expected %s got %s"), expected_sha256, actual_hash)
        with contextlib.suppress(OSError, FileNotFoundError):
            os.remove(path)
        return False
    return True


def _validate_download_file(path: str, magic_bytes: bytes | None = None, magic_error_msg: str = "") -> bool:
    """Validate downloaded file size, optional magic bytes signature, and set secure permissions."""
    try:
        st = os.stat(path)
        if st.st_size < MIN_ASSET_SIZE:
            logging_error(_("Downloaded file too small: %d bytes"), st.st_size)
            with contextlib.suppress(OSError, FileNotFoundError):
                os.remove(path)
            return False

        if magic_bytes is not None:
            with open(path, "rb") as _fh:
                sig = _fh.read(len(magic_bytes))
            # see ARCHITECTURE_1_software_update.md for rationale of this simplified test
            if sig != magic_bytes:
                logging_error("%s", magic_error_msg or _("Downloaded file has unexpected format"))
                with contextlib.suppress(OSError, FileNotFoundError):
                    os.remove(path)
                return False

        # Try to restrict permissions where supported
        with contextlib.suppress(PermissionError, OSError, NotImplementedError):
            os.chmod(path, 0o600)

        return True
    except OSError as e:
        logging_error(_("Failed to validate downloaded file: %s"), e)
        with contextlib.suppress(OSError, FileNotFoundError):
            os.remove(path)
        return False


def download_verified_asset(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    release: dict[str, Any],
    asset: dict[str, Any],
    dest_path: str,
    download: Downloader,
    progress_callback: ProgressCallback | None = None,
    magic_bytes: bytes | None = None,
    magic_error_msg: str = "",
) -> bool:
    """
    Download *asset* of *release* to *dest_path* and verify it. Returns True only if the file can be trusted.

    The asset URL must be a GitHub release download of this project. The file must match the expected SHA256
    if one can be obtained. If no digest can be obtained, including when a published checksum file cannot
    be fetched, checksum verification logs a warning and fails open. The file must still be large enough
    and start with *magic_bytes* (when given).
    Files that fail verification are deleted. Failures are logged.

    Progress is reported in percent (0.0-100.0): *download* drives the progress bar from 0 to 100,
    and the post-download checks keep it at 100 with a status message.

    Raises:
        KeyError: If *asset* has no name or browser_download_url.

    """
    download_url = asset["browser_download_url"]
    if not _validate_github_url(download_url):
        return False

    expected_sha256 = get_expected_sha256_from_release(release, asset["name"])

    if not download(download_url, dest_path, progress_callback=progress_callback):
        logging_error(_("Failed to download installer from %s"), download_url)
        return False

    if progress_callback:
        progress_callback(100.0, _("Verifying checksum..."))
    if not _verify_installer_integrity(dest_path, expected_sha256):
        return False

    if progress_callback:
        progress_callback(100.0, _("Validating file..."))
    return _validate_download_file(dest_path, magic_bytes=magic_bytes, magic_error_msg=magic_error_msg)
