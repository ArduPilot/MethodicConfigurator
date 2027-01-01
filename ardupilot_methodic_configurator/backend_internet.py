"""
Check for software updates and install them if available.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import shutdown as logging_shutdown
from typing import Any
from urllib.parse import urljoin
from webbrowser import open as webbrowser_open

from httpx2 import HTTPError as httpx2_HTTPError
from httpx2 import HTTPStatusError as httpx2_HTTPStatusError
from httpx2 import InvalidURL as httpx2_InvalidURL
from httpx2 import Response
from httpx2 import TimeoutException as httpx2_TimeoutException
from httpx2 import get as httpx2_get
from httpx2 import stream as httpx2_stream

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_release_assets import download_verified_asset

# Constants
GITHUB_API_URL_RELEASES = "https://api.github.com/repos/ArduPilot/MethodicConfigurator/releases/"
DOWNLOAD_BLOCK_SIZE = 8192
PE_MAGIC_BYTES = b"MZ"  # Windows PE executable DOS header signature
_RETRYABLE_4XX_STATUS_CODES = frozenset({408, 429})


def _existing_size_and_headers(path: str, resume: bool) -> tuple[int, dict[str, str]]:
    """Get existing file size and appropriate headers for resume capability."""
    headers: dict[str, str] = {}
    existing = 0
    if resume:
        try:
            existing = os.path.getsize(path)
            if existing > 0:
                headers["Range"] = f"bytes={existing}-"
        except (OSError, FileNotFoundError):
            # File doesn't exist or can't be accessed - will download from start
            existing = 0
    return existing, headers


def _log_if_ssl_cert_file_is_missing() -> None:
    """Log an error naming SSL_CERT_FILE if it is set but does not point to an existing file."""
    cert_file = os.environ.get("SSL_CERT_FILE")
    if cert_file and not os.path.isfile(cert_file):
        logging_error(_("SSL_CERT_FILE points to a missing CA bundle: %s. Fix or unset it to enable HTTPS."), cert_file)


@contextlib.contextmanager
def log_stale_ssl_cert_file_on_error() -> Generator[None]:
    """Log an error naming SSL_CERT_FILE if it is stale when the block raises OSError; the error propagates."""
    try:
        yield
    except OSError:
        _log_if_ssl_cert_file_is_missing()
        raise


def _parse_total_size(response: Response) -> int:
    """Parse total file size from response headers."""
    content_range = response.headers.get("Content-Range")
    if content_range:
        try:
            return int(content_range.split("/")[-1])
        except (ValueError, IndexError, AttributeError):
            return 0
    return int(response.headers.get("content-length", 0) or 0)


def _write_response(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    response: Response,
    path: str,
    mode: str,
    initial_downloaded: int,
    total_size: int,
    progress_callback: Callable[[float, str], None] | None,
) -> int:
    """Write HTTP response to disk with progress tracking."""
    downloaded_local = initial_downloaded
    with open(path, mode) as fh:
        for chunk in response.iter_bytes(chunk_size=DOWNLOAD_BLOCK_SIZE):
            if chunk:
                fh.write(chunk)
                downloaded_local += len(chunk)
                if progress_callback and total_size:
                    progress = (downloaded_local / total_size) * 100
                    msg_local = _("Downloading ... {:.1f}%")
                    progress_callback(progress, msg_local.format(progress))
    return downloaded_local


def _get_github_api_headers() -> dict[str, str]:
    """
    Return Authorization header for GitHub API requests if GITHUB_TOKEN is set.

    When GITHUB_TOKEN is present (e.g. in GitHub Actions), requests are
    authenticated and the rate limit rises from 60 to 5 000 requests/hour.
    """
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def _attempt_download_once(
    url: str,
    local_filename: str,
    timeout: int,
    headers: dict[str, str],
    progress_callback: Callable[[float, str], None] | None,
) -> bool:
    """
    Perform a single HTTP GET and write the response to disk.

    Returns True on success, False on failure.
    """
    with httpx2_stream("GET", url, headers=headers, timeout=timeout, follow_redirects=True) as response:
        response.raise_for_status()

        total_size = _parse_total_size(response)

        # Determine write mode and existing size based on server response
        # Only use append mode if server accepted the Range request (status 206)
        mode = "ab" if response.status_code == 206 else "wb"
        existing_size = 0
        if mode == "ab":
            # Parse existing size from original Range header
            try:
                existing_size = int(headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
            except (ValueError, IndexError, AttributeError):
                existing_size = 0

        downloaded = _write_response(response, local_filename, mode, existing_size, total_size, progress_callback)

    if progress_callback:
        progress_callback(100.0, _("Download complete"))

    return bool(downloaded > 0)


def download_file_from_url(  # pylint: disable=too-many-arguments, too-many-positional-arguments
    url: str,
    local_filename: str,
    timeout: int = 30,
    progress_callback: Callable[[float, str], None] | None = None,
    retries: int = 3,
    backoff_factor: float = 0.5,
    allow_resume: bool = True,
) -> bool:
    """
    Download a file with optional resume and retry support.

    Small wrapper that calls a single-attempt helper to keep cyclomatic
    complexity low for linters.
    """
    if not url or not local_filename:
        logging_error(_("URL or local filename not provided."))
        return False

    os.makedirs(os.path.dirname(os.path.abspath(local_filename)), exist_ok=True)

    attempt = 0
    while attempt <= retries:
        try:
            _existing_size, headers = _existing_size_and_headers(local_filename, allow_resume)
            return _attempt_download_once(url, local_filename, timeout, headers, progress_callback)
        except httpx2_InvalidURL as e:
            logging_error(_("Failed to access URL: %s. Error: %s"), url, e)
            return False
        except httpx2_TimeoutException:
            logging_error(_("Download timed out (attempt %d)"), attempt + 1)
        except httpx2_HTTPStatusError as e:
            status_code = e.response.status_code if e.response is not None else None
            if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in _RETRYABLE_4XX_STATUS_CODES:
                logging_error(_("HTTP error during download (status %d): %s"), status_code, e)
                with contextlib.suppress(OSError, FileNotFoundError):
                    os.remove(local_filename)
                return False
            logging_error(_("Network error during download (attempt %d): %s"), attempt + 1, e)
        except httpx2_HTTPError as e:
            logging_error(_("Network error during download (attempt %d): %s"), attempt + 1, e)
        except OSError as e:
            # OSError may be transient (disk full, temp permissions) - retry
            logging_error(_("File system error during download (attempt %d): %s"), attempt + 1, e)
            _log_if_ssl_cert_file_is_missing()
        except ValueError as e:
            # ValueError is non-retryable - clean up and exit
            logging_error(_("Invalid data received from %s: %s"), url, e)
            with contextlib.suppress(OSError, FileNotFoundError):
                os.remove(local_filename)
            return False

        attempt += 1
        if attempt > retries:
            break
        # Exponential backoff with jitter to avoid thundering herd problem
        # Using random.uniform for timing jitter (NOT for cryptographic purposes)
        # This is safe because:
        # 1. We only use it for sleep timing randomization, not security
        # 2. The jitter prevents multiple clients from retrying simultaneously
        # 3. Even if an attacker could predict retry times, there's no security impact
        # 4. Cryptographic randomness would be overkill and slower for this use case
        sleep_time = backoff_factor * (2 ** (attempt - 1))
        sleep_time = sleep_time * random.uniform(0.8, 1.2)  # noqa: S311
        time.sleep(sleep_time)

    # Clean up partial download after all retries exhausted
    logging_error(_("Download failed after %d attempts, cleaning up partial file"), retries + 1)
    with contextlib.suppress(OSError, FileNotFoundError):
        os.remove(local_filename)
    return False


def get_release_info(name: str, should_be_pre_release: bool, timeout: int = 30) -> dict[str, Any]:
    """
    Get release information from GitHub API.

    Args:
        name: Release name/path (e.g. '/latest')
        should_be_pre_release: Whether the release should be a pre-release
        timeout: Request timeout in seconds

    Returns:
        Release information dictionary

    Raises:
        HTTPError: If the request fails

    """
    if not name:
        msg = "Release name cannot be empty"
        raise ValueError(msg)

    try:
        url = urljoin(GITHUB_API_URL_RELEASES, name.lstrip("/"))
        response = httpx2_get(url, headers=_get_github_api_headers(), timeout=timeout, follow_redirects=True)
        response.raise_for_status()

        release_info = response.json()

        if should_be_pre_release and not release_info["prerelease"]:
            logging_error(_("The latest continuous delivery build must be a pre-release"))
        if not should_be_pre_release and release_info["prerelease"]:
            logging_error(_("The latest stable release must not be a pre-release"))

        return release_info  # type: ignore[no-any-return]

    except httpx2_HTTPStatusError as e:
        if e.response.status_code == 403:
            logging_error(_("Failed to fetch release info: {}").format(e))
            # Get the rate limit reset time
            reset_time = int(e.response.headers.get("X-RateLimit-Reset", 0))
            # Create a timezone-aware UTC datetime
            reset_datetime = datetime.fromtimestamp(reset_time, UTC).strftime("%Y-%m-%d %H:%M:%S %Z")
            logging_error(_("Rate limit exceeded. Please try again after: %s (UTC)"), reset_datetime)
        raise
    except (httpx2_HTTPError, OSError) as e:
        logging_error(_("Failed to fetch release info: {}").format(e))
        _log_if_ssl_cert_file_is_missing()
        raise
    except (KeyError, ValueError) as e:
        logging_error(_("Invalid release data: {}").format(e))
        raise


def _download_installer(url: str, local_filename: str, progress_callback: Callable[[float, str], None] | None) -> bool:
    """Download an installer, with the longer timeout that large files need."""
    return download_file_from_url(url, local_filename, timeout=60, progress_callback=progress_callback)


def _create_installer_batch_file(temp_dir: str, installer_path: str) -> str:
    """Create a batch file to run the installer after the process exits."""
    batch_file_path = os.path.join(temp_dir, "run_installer.bat")
    with open(batch_file_path, "w", encoding="utf-8") as batch_file:
        # Wait a moment for the main process to exit
        batch_file.write("@echo off\n")
        batch_file.write("ping 127.0.0.1 -n 2 > nul\n")  # Wait ~1 second
        batch_file.write(f'if exist "{installer_path}" (\n')  # Check if installer still exists
        batch_file.write(f'  start "" "{installer_path}"\n')  # Run the installer
        batch_file.write(") else (\n")
        batch_file.write("  echo Installer not found\n")
        batch_file.write(")\n")
        batch_file.write("del %0\n")  # Delete the batch file itself
    return batch_file_path


def _launch_installer_and_exit(batch_file_path: str, progress_callback: Callable[[float, str], None] | None = None) -> None:
    """Launch the installer batch file and exit the current process."""
    with subprocess.Popen(  # noqa: S602
        [batch_file_path],
        shell=True,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
    ) as _result:
        pass  # We don't need to do anything with the process object

    # Signal to the main application that it should exit
    if progress_callback:
        progress_callback(100.0, _("Installation ready. Application will restart now."))

    # Ensure logs are flushed before exit
    logging_shutdown()

    # Give a moment for the callback to complete
    time.sleep(0.5)

    # Exit this process ASAP without cleanup, there is nothing worth cleanup at this point.
    # This liberates file handlers ASAP to allow the installer to run without issues.
    os._exit(0)  # Force exit without cleanup


def download_and_install_on_windows(
    asset: dict[str, Any],
    release: dict[str, Any],
    progress_callback: Callable[[float, str], None] | None = None,
) -> bool:
    """
    Download and install a new version of the application on Windows.

    This function orchestrates the complete update process: the verified download of the .exe *asset*
    of *release*, and the launch of the installer after this process exits.

    Args:
        asset: The release asset (.exe installer) to install
        release: The GitHub release the asset belongs to, used to look up the expected SHA256
        progress_callback: Optional callback function to report progress
                          Takes two arguments: progress (0.0-100.0) and status message

    Returns:
        bool: True if the process started successfully (note: if successful,
              the application will exit and never return from this function)

    Raises:
        KeyError: If the asset has no name or browser_download_url.

    """
    logging_info(_("Downloading and installing new version for Windows..."))

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = os.path.join(temp_dir, asset["name"])

            if not download_verified_asset(
                release,
                asset,
                temp_path,
                _download_installer,
                progress_callback,
                magic_bytes=PE_MAGIC_BYTES,
                magic_error_msg=str(_("Downloaded installer does not appear to be a Windows executable")),
            ):
                return False

            if progress_callback:
                progress_callback(100.0, _("Starting installation..."))

            # Create batch file to run installer after exit
            batch_file_path = _create_installer_batch_file(temp_dir, temp_path)

            # Launch installer and exit (this function never returns)
            _launch_installer_and_exit(batch_file_path, progress_callback)

    except subprocess.SubprocessError as e:
        logging_error(_("Installation failed: {}").format(e))
    except OSError as e:
        logging_error(_("File operation failed: {}").format(e))
    return False


def _mount_dmg(dmg_path: str) -> str | None:
    """Mount a DMG file using hdiutil and return the mount point path."""
    try:
        result = subprocess.run(  # noqa: S603
            ["hdiutil", "attach", dmg_path, "-nobrowse", "-noautoopen"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        )
        # hdiutil output lines are tab-separated: <device>\t[fstype]\t<mountpoint>
        # The number of tab-separated fields varies; scan all parts for a /Volumes/ path.
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split("\t")]
            for part in parts:
                if part.startswith("/Volumes/"):
                    return part
        logging_error(_("Could not parse mount point from hdiutil output: %s"), result.stdout)
    except subprocess.CalledProcessError as e:
        logging_error(_("Failed to mount DMG: %s"), e)
    except OSError as e:
        logging_error(_("Failed to run hdiutil: %s"), e)
    return None


def _install_app_from_mount(mount_point: str, progress_callback: Callable[[float, str], None] | None = None) -> bool:
    """Copy .app bundle from DMG mount point to /Applications using ditto."""
    try:
        apps = [os.path.join(mount_point, f) for f in os.listdir(mount_point) if f.endswith(".app")]
        if not apps:
            logging_error(_("No .app bundle found in DMG at %s"), mount_point)
            return False

        app_path = apps[0]
        app_name = os.path.basename(app_path)
        dest = os.path.join("/Applications", app_name)

        if progress_callback:
            progress_callback(100.0, _("Installing {}...").format(app_name))

        # Use ditto to preserve metadata, resource forks, and extended attributes
        subprocess.check_call(["ditto", app_path, dest])  # noqa: S603, S607

        if progress_callback:
            progress_callback(100.0, _("App installed"))

        return True
    except subprocess.CalledProcessError as e:
        logging_error(_("Failed to install app from DMG: %s"), e)
    except OSError as e:
        logging_error(_("Error during app installation: %s"), e)
    return False


def _unmount_dmg(mount_point: str) -> None:
    """Unmount a DMG volume using hdiutil detach."""
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        subprocess.run(  # noqa: S603
            ["hdiutil", "detach", mount_point, "-force"],  # noqa: S607
            capture_output=True,
            check=False,
        )


def _mount_and_install_dmg(
    temp_path: str,
    progress_callback: Callable[[float, str], None] | None = None,
) -> bool:
    """Mount the DMG at temp_path, install the .app to /Applications, then unmount."""
    if progress_callback:
        progress_callback(100.0, _("Mounting DMG..."))

    mount_point = _mount_dmg(temp_path)
    if not mount_point:
        return False

    try:
        result = _install_app_from_mount(mount_point, progress_callback)
    finally:
        _unmount_dmg(mount_point)

    if result:
        if progress_callback:
            progress_callback(100.0, _("Installation complete. Please restart the application."))
        logging_info(_("macOS DMG installation complete. Please restart the application."))
    return result


def download_and_install_on_macos(
    asset: dict[str, Any],
    release: dict[str, Any],
    progress_callback: Callable[[float, str], None] | None = None,
) -> bool:
    """
    Download and install a new version of the application on macOS via DMG.

    This function orchestrates the complete update process: the verified download of the .dmg *asset*
    of *release*, DMG mount, app copy, and unmount.

    Args:
        asset: The release asset (.dmg installer) to install
        release: The GitHub release the asset belongs to, used to look up the expected SHA256
        progress_callback: Optional callback function to report progress
                          Takes two arguments: progress (0.0-100.0) and status message

    Returns:
        bool: True if installation completed successfully, False otherwise

    Raises:
        KeyError: If the asset has no name or browser_download_url.

    """
    logging_info(_("Downloading and installing new version for macOS..."))

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = os.path.join(temp_dir, asset["name"])

            if not download_verified_asset(release, asset, temp_path, _download_installer, progress_callback):
                return False

            return _mount_and_install_dmg(temp_path, progress_callback)

    except OSError as e:
        logging_error(_("File operation failed: {}").format(e))
    return False


def download_and_install_pip_release(progress_callback: Callable[[float, str], None] | None = None) -> bool:
    """Download and install the latest release via pip/uv from PyPI. Returns True on success."""
    if progress_callback:
        progress_callback(0.0, _("Starting installation..."))

    # Try uv first (preferred for this project), then fall back to pip
    uv_path = shutil.which("uv")

    if uv_path:
        logging_info(_("Updating via uv for Linux and macOS..."))

        # Use uv pip for installation (recommended approach)
        cmd = [
            uv_path,
            "pip",
            "install",
            "--upgrade",
            "--index-url",
            "https://pypi.org/simple",
            "ardupilot_methodic_configurator",
        ]
    else:
        logging_info(_("Updating via pip for Linux and macOS..."))

        # Fall back to standard pip if uv is not available
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--index-url",
            "https://pypi.org/simple",
            "ardupilot_methodic_configurator",
        ]

    try:
        subprocess.check_call(cmd)  # noqa: S603
    except subprocess.CalledProcessError as e:
        logging_error(_("Installation command failed: {}").format(e))
        return False
    except FileNotFoundError as e:
        if uv_path:
            logging_error(_("uv not found at expected path: {}").format(e))
        else:
            logging_error(_("pip module not available. Please install pip or uv: {}").format(e))
        return False

    if progress_callback:
        progress_callback(100.0, _("Download complete"))

    return True


def verify_and_open_url(url: str) -> bool:
    """
    Verify if a URL is accessible and open it in the default web browser if successful.

    Args:
        url: The URL to verify and open

    Returns:
        bool: True if the URL was found and opened, False otherwise

    """
    if not url:
        logging_error(_("URL not provided."))
        return False

    logging_debug(_("Verifying URL: %s"), url)
    url_found: bool = False

    try:
        with httpx2_stream("GET", url, timeout=5, follow_redirects=True) as response:
            url_found = response.status_code == 200
    except (httpx2_HTTPError, httpx2_InvalidURL, OSError, ValueError) as e:
        logging_error(_("Failed to access URL: %s. Error: %s"), url, str(e))
        _log_if_ssl_cert_file_is_missing()
        url_found = False

    if url_found:
        try:
            logging_info(_("Opening URL in browser: %s"), url)
            webbrowser_open(url=url, new=0, autoraise=True)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_error(_("Failed to open URL in browser: %s"), str(e))
            url_found = False

    return url_found


def webbrowser_open_url(url: str, new: int = 0, autoraise: bool = True) -> bool:
    """
    Open a URL in the default web browser.

    Args:
        url: The URL to open
        new: 0 - same window, 1 - new window, 2 - new tab
        autoraise: Whether to raise the window

    """
    return webbrowser_open(url=url, new=new, autoraise=autoraise)
