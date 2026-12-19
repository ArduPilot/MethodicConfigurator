#!/usr/bin/env python3

"""
Unit tests for backend_release_assets.py.

The tests cross the download_verified_asset interface with real temporary files and real hashing,
so only the download itself is replaced by a fake that writes the file.
For behavior-driven tests of software update functionality, see bdd_software_update.py.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import hashlib
from logging import WARNING
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from ardupilot_methodic_configurator.backend_release_assets import (
    _validate_download_file,
    _validate_github_url,
    download_verified_asset,
)

GITHUB_DOWNLOAD_URL = "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v1/app.exe"
PE_CONTENT = b"MZ" + b"X" * 2048


class TestValidateGithubUrl:
    """Tests for the _validate_github_url helper."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v1/file.exe",
            "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v2/app.dmg",
            "HTTPS://github.com/ArduPilot/MethodicConfigurator/releases/download/v0.1/whl.whl",
            "  https://github.com/ArduPilot/MethodicConfigurator/releases/download/v1/x.exe  ",
        ],
    )
    def test_accepts_valid_github_https_urls(self, url: str) -> None:
        assert _validate_github_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/installer.exe",  # wrong domain
            "http://github.com/ArduPilot/MethodicConfigurator/releases/download/v1/x.exe",  # HTTP, not HTTPS
            "https://evil.com/github.com/ArduPilot/MethodicConfigurator/releases/download/v1/x.exe",  # github.com in path
            "ftp://github.com/ArduPilot/MethodicConfigurator/releases/download/v1/x.exe",  # wrong scheme
            "https://github.com/user/repo/releases/download/v0.1/whl.whl",  # wrong owner/repo
            "https://github.com/ArduPilot/MethodicConfigurator/",  # no releases/download prefix
            "",  # empty
        ],
    )
    def test_rejects_invalid_urls(self, url: str) -> None:
        assert not _validate_github_url(url)

    def test_logs_error_for_rejected_url(self, caplog) -> None:
        _validate_github_url("https://evil.com/bad.exe")
        assert "https://evil.com/bad.exe" in caplog.text  # the rejected URL must appear verbatim in the log


class TestValidateDownloadFile:
    """Tests for the _validate_download_file helper."""

    @pytest.mark.parametrize("size", [1024, 2048, 10_000])
    def test_accepts_files_at_or_above_minimum_size(self, tmp_path, size: int) -> None:
        f = tmp_path / "test.bin"
        f.write_bytes(b"X" * size)
        assert _validate_download_file(str(f))

    @pytest.mark.parametrize("size", [0, 512, 1023])
    def test_rejects_files_below_minimum_size(self, tmp_path, size: int, caplog) -> None:
        f = tmp_path / "tiny.bin"
        f.write_bytes(b"X" * size)
        assert not _validate_download_file(str(f))
        assert "small" in caplog.text.lower() or "bytes" in caplog.text.lower()

    def test_accepts_file_with_correct_magic_bytes(self, tmp_path) -> None:
        f = tmp_path / "test.exe"
        f.write_bytes(b"MZ" + b"X" * 2048)
        assert _validate_download_file(str(f), magic_bytes=b"MZ")

    def test_rejects_file_with_wrong_magic_bytes(self, tmp_path, caplog) -> None:
        f = tmp_path / "bad.exe"
        f.write_bytes(b"PK" + b"X" * 2048)  # ZIP signature instead of PE
        assert not _validate_download_file(str(f), magic_bytes=b"MZ", magic_error_msg="Not a PE file")
        assert "Not a PE file" in caplog.text

    def test_uses_default_error_message_when_none_given(self, tmp_path, caplog) -> None:
        f = tmp_path / "bad.bin"
        f.write_bytes(b"?!" + b"X" * 2048)
        assert not _validate_download_file(str(f), magic_bytes=b"MZ")
        assert caplog.text  # some error was logged

    def test_rejects_nonexistent_file(self, caplog) -> None:
        assert not _validate_download_file("/nonexistent/path/file.dmg")
        assert caplog.text  # error was logged

    def test_cleans_up_too_small_file(self, tmp_path) -> None:
        f = tmp_path / "tiny.bin"
        f.write_bytes(b"X" * 512)
        _validate_download_file(str(f))
        assert not f.exists()

    def test_cleans_up_wrong_magic_bytes_file(self, tmp_path) -> None:
        f = tmp_path / "bad.exe"
        f.write_bytes(b"PK" + b"X" * 2048)
        _validate_download_file(str(f), magic_bytes=b"MZ")
        assert not f.exists()


def sha256_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def release_for(content: bytes | None, url: str = GITHUB_DOWNLOAD_URL) -> tuple[dict, dict]:
    """Return a release and its asset, with the GitHub-computed digest of *content* when it is given."""
    asset: dict = {"name": "app.exe", "browser_download_url": url}
    if content is not None:
        asset["digest"] = f"sha256:{sha256_of(content)}"
    return {"assets": [asset]}, asset


def downloader_writing(content: bytes, result: bool = True) -> Mock:
    """Fake downloader that stores *content* in the destination file, like a successful download."""

    def _download(_url: str, local_filename: str, **_kwargs: object) -> bool:
        if result:
            Path(local_filename).write_bytes(content)
        return result

    return Mock(side_effect=_download)


class TestDownloadVerifiedAsset:
    """Tests for the interface that hands out only trusted release files."""

    def test_returns_true_for_file_matching_the_published_digest(self, tmp_path) -> None:
        release, asset = release_for(PE_CONTENT)
        dest = tmp_path / "app.exe"
        assert download_verified_asset(release, asset, str(dest), downloader_writing(PE_CONTENT), magic_bytes=b"MZ")
        assert dest.read_bytes() == PE_CONTENT

    def test_rejects_non_github_url_without_downloading(self, tmp_path) -> None:
        release, asset = release_for(None, url="https://evil.com/app.exe")
        release["assets"].append({"name": "SHA256SUMS", "browser_download_url": "https://github.com/sums"})
        download = downloader_writing(PE_CONTENT)
        with patch("ardupilot_methodic_configurator.backend_release_assets.httpx2_get") as mock_get:
            assert not download_verified_asset(release, asset, str(tmp_path / "app.exe"), download)
        download.assert_not_called()
        mock_get.assert_not_called()

    def test_returns_false_when_download_fails(self, tmp_path, caplog) -> None:
        release, asset = release_for(PE_CONTENT)
        progress = Mock()
        assert not download_verified_asset(
            release, asset, str(tmp_path / "app.exe"), downloader_writing(PE_CONTENT, result=False), progress
        )
        assert GITHUB_DOWNLOAD_URL in caplog.text
        progress.assert_not_called()

    def test_rejects_and_deletes_file_with_wrong_checksum(self, tmp_path) -> None:
        release, asset = release_for(b"what the release published")
        dest = tmp_path / "app.exe"
        assert not download_verified_asset(release, asset, str(dest), downloader_writing(PE_CONTENT))
        assert not dest.exists()

    def test_rejects_and_deletes_file_when_checksum_cannot_be_computed(self, tmp_path: Path) -> None:
        """
        Reject a downloaded asset when reading it for checksum verification fails.

        GIVEN: The release provides a digest and the asset downloads successfully
        WHEN: Reading the asset to compute its checksum raises an OSError
        THEN: Verification returns False and deletes the downloaded file
        """
        # Given
        release, asset = release_for(PE_CONTENT)
        dest = tmp_path / "app.exe"
        download = downloader_writing(PE_CONTENT)

        # When
        with patch(
            "ardupilot_methodic_configurator.backend_release_assets._compute_sha256",
            side_effect=OSError("read failed"),
        ):
            result = download_verified_asset(release, asset, str(dest), download)

        # Then
        assert result is False
        assert not dest.exists()

    def test_accepts_checksum_in_upper_case(self, tmp_path) -> None:
        release, asset = release_for(None)
        asset["digest"] = f"sha256:{sha256_of(PE_CONTENT).upper()}"
        assert download_verified_asset(release, asset, str(tmp_path / "app.exe"), downloader_writing(PE_CONTENT))

    def test_accepts_file_when_release_publishes_no_checksum_and_warns(self, tmp_path, caplog) -> None:
        release, asset = release_for(None)
        with caplog.at_level(WARNING):
            assert download_verified_asset(release, asset, str(tmp_path / "app.exe"), downloader_writing(PE_CONTENT))
        assert "SHA256" in caplog.text

    def test_looks_the_checksum_up_in_a_checksum_asset_of_the_release(self, tmp_path) -> None:
        release, asset = release_for(None)
        release["assets"].append({"name": "SHA256SUMS", "browser_download_url": "https://github.com/sums"})
        response = Mock(text=f"{sha256_of(b'something else')}  app.exe\n")
        with patch("ardupilot_methodic_configurator.backend_release_assets.httpx2_get", return_value=response):
            assert not download_verified_asset(release, asset, str(tmp_path / "app.exe"), downloader_writing(PE_CONTENT))

    def test_rejects_and_deletes_file_with_wrong_format(self, tmp_path) -> None:
        content = b"PK" + b"X" * 2048
        release, asset = release_for(content)
        dest = tmp_path / "app.exe"
        assert not download_verified_asset(release, asset, str(dest), downloader_writing(content), magic_bytes=b"MZ")
        assert not dest.exists()

    def test_rejects_and_deletes_file_that_is_too_small(self, tmp_path) -> None:
        content = b"MZ" + b"X" * 10
        release, asset = release_for(content)
        dest = tmp_path / "app.exe"
        assert not download_verified_asset(release, asset, str(dest), downloader_writing(content))
        assert not dest.exists()

    def test_hands_the_progress_callback_to_the_download_and_holds_100_percent_afterwards(self, tmp_path) -> None:
        release, asset = release_for(PE_CONTENT)
        progress = Mock()
        download = downloader_writing(PE_CONTENT)
        assert download_verified_asset(release, asset, str(tmp_path / "app.exe"), download, progress)
        assert download.call_args.kwargs["progress_callback"] is progress
        assert [call.args[0] for call in progress.call_args_list] == [100.0, 100.0]

    def test_asset_without_a_download_url_is_a_key_error(self, tmp_path) -> None:
        with pytest.raises(KeyError):
            download_verified_asset({}, {"name": "app.exe"}, str(tmp_path / "app.exe"), downloader_writing(PE_CONTENT))
