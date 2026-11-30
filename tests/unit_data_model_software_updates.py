#!/usr/bin/env python3

"""
Tests for data_model_software_updates.py.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from argparse import ArgumentParser
from unittest.mock import Mock, patch

import pytest
from httpx2 import ConnectError as httpx2_ConnectError

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_internet import download_and_install_on_macos, download_and_install_on_windows
from ardupilot_methodic_configurator.data_model_software_updates import (
    InstallPlan,
    UpdateOffer,
    _find_asset,
    _install_with_pip,
    add_update_argparse_arguments,
    assess_release,
    check_for_software_updates,
    format_version_info,
    install_release,
    offer_update,
    select_install_plan,
)

# pylint: disable=protected-access


@pytest.fixture
def mock_dialog() -> Mock:
    dialog = Mock()
    dialog.show.return_value = True
    dialog.update_progress = Mock()
    return dialog


@pytest.fixture
def presenter() -> Mock:
    return Mock(return_value=True)


class TestAssessRelease:
    """assess_release is the pure decision of whether a release is worth offering."""

    def test_newer_release_is_offered_with_its_formatted_version_info(self) -> None:
        release = {"tag_name": "v2.0.0", "body": "Test changes"}
        offer = assess_release(release, "1.0.0")
        assert offer == UpdateOffer(release, format_version_info("1.0.0", "2.0.0", "Test changes"))

    def test_same_version_is_not_offered(self) -> None:
        assert assess_release({"tag_name": "v1.0.0"}, "1.0.0") is None

    def test_older_release_is_not_offered(self) -> None:
        assert assess_release({"tag_name": "v1.0.0"}, "1.1.0") is None

    def test_release_without_body_lists_no_changes(self) -> None:
        offer = assess_release({"tag_name": "v2.0.0"}, "1.0.0")
        assert offer is not None
        assert _("No changes listed") in offer.version_info

    def test_release_without_tag_is_a_key_error(self) -> None:
        with pytest.raises(KeyError):
            assess_release({}, "1.0.0")

    def test_unparsable_version_is_a_value_error(self) -> None:
        with pytest.raises(ValueError, match="Invalid version"):
            assess_release({"tag_name": "vnot-a-version"}, "1.0.0")

    def test_decision_has_no_side_effects(self) -> None:
        with (
            patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url") as mock_browser,
            patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info") as mock_log,
        ):
            assess_release({"tag_name": "v2.0.0"}, "1.0.0")
            assess_release({"tag_name": "v1.0.0"}, "1.0.0")
        mock_browser.assert_not_called()
        mock_log.assert_not_called()


class TestOfferUpdate:
    """Test cases for offer_update, the orchestration of browser, prompt and installation."""

    def test_format_version_info(self) -> None:
        result = format_version_info("1.0.0", "2.0.0", "Test changes")
        assert "1.0.0" in result
        assert "2.0.0" in result
        assert "Test changes" in result

    def test_offer_update_same_version(self, presenter) -> None:  # pylint: disable=redefined-outer-name
        latest_release = {"tag_name": "v1.0.0"}
        current_version = "1.0.0"

        assert not offer_update(latest_release, current_version, presenter)
        presenter.assert_not_called()

    def test_offer_update_key_error(self, presenter) -> None:  # pylint: disable=redefined-outer-name
        latest_release = {}
        current_version = "1.0.0"

        with patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error:
            assert not offer_update(latest_release, current_version, presenter)
            mock_logging_error.assert_called_once()

    def test_offer_update_value_error(self, presenter) -> None:  # pylint: disable=redefined-outer-name
        latest_release = {"tag_name": "v2.0.0"}
        current_version = "1.0.0"

        with (
            patch(
                "ardupilot_methodic_configurator.data_model_software_updates.format_version_info",
                side_effect=ValueError,
            ),
            patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
        ):
            assert not offer_update(latest_release, current_version, presenter)
            mock_logging_error.assert_called_once()

    def test_browser_is_opened_before_the_user_is_asked_and_even_if_the_user_declines(self) -> None:
        """The releases page is deliberately opened before consent so the user can read the notes to decide."""
        calls: list[str] = []

        def decline(*_args) -> bool:
            calls.append("presenter")
            return False

        def record_browser(**_kwargs) -> None:
            calls.append("browser")

        declining_presenter = Mock(side_effect=decline)

        with patch(
            "ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url",
            side_effect=record_browser,
        ):
            assert offer_update({"tag_name": "v2.0.0"}, "1.0.0", declining_presenter) is False

        assert calls == ["browser", "presenter"]

    def test_presenter_receives_version_info_and_a_download_action_that_installs_the_release(self, presenter) -> None:  # pylint: disable=redefined-outer-name
        release = {"tag_name": "v2.0.0", "body": "Test changes"}
        progress = Mock()

        with (
            patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url"),
            patch(
                "ardupilot_methodic_configurator.data_model_software_updates.install_release", return_value=True
            ) as mock_install,
        ):
            assert offer_update(release, "1.0.0", presenter) is True
            version_info, download = presenter.call_args.args
            mock_install.assert_not_called()  # nothing is installed until the presenter runs the action
            assert download(progress) is True

        assert version_info == format_version_info("1.0.0", "2.0.0", "Test changes")
        mock_install.assert_called_once_with(release, progress)


def test_format_version_info_pr_removal() -> None:
    changes = "Feature [#123) Added test\nBug [#456) Fixed issue"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "[#123)" not in result
    assert "[#456)" not in result
    assert "Added test" in result
    assert "Fixed issue" in result


def test_format_version_info_author_removal() -> None:
    changes = "Feature ([author)) Added test\nBug ([contributor)) Fixed issue"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "([author))" not in result
    assert "([contributor))" not in result


def test_format_version_info_complex_changes() -> None:
    changes = "Feature [#123)([author)) Multiple tags\nBug [#456)([contributor)) Mixed content"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "[#123)" not in result
    assert "[#456)" not in result
    assert "([author))" not in result
    assert "([contributor))" not in result
    assert "Multiple tags" in result
    assert "Mixed content" in result


def test_format_version_info_empty_changes() -> None:
    result = format_version_info("1.0.0", "2.0.0", "")
    assert "Current version: 1.0.0" in result
    assert "Latest version: 2.0.0" in result
    assert "Changes:" in result


def test_format_version_info_special_chars() -> None:
    changes = "Feature ([#123]) Added *special* characters\nBug ([#456]) with $symbols%"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "*special*" in result
    assert "$symbols%" in result


def test_format_version_info_basic() -> None:
    result = format_version_info("1.0.0", "2.0.0", "Simple change")
    expected = (
        # pylint: disable=duplicate-code
        _("Current version: {_current_version}")
        + "\n"
        + _("Latest version: {_latest_release}")
        + "\n\n"
        + _("Changes:\n{changes}")
        # pylint: enable=duplicate-code
    ).format(_current_version="1.0.0", _latest_release="2.0.0", changes="Simple change")
    assert result == expected


def test_format_version_info_newlines() -> None:
    result = format_version_info("1.0.0", "2.0.0", "Change 1\nChange 2")
    expected = (
        # pylint: disable=duplicate-code
        _("Current version: {_current_version}")
        + "\n"
        + _("Latest version: {_latest_release}")
        + "\n\n"
        + _("Changes:\n{changes}")
        # pylint: enable=duplicate-code
    ).format(_current_version="1.0.0", _latest_release="2.0.0", changes="Change 1\nChange 2")
    assert result == expected


def test_format_version_info_empty() -> None:
    result = format_version_info("1.0.0", "2.0.0", "")
    assert "Current version: 1.0.0" in result
    assert "Latest version: 2.0.0" in result
    assert "Changes:" in result


def test_format_version_info_pr_references() -> None:
    changes = "Feature [#123) Test\nBug [#456) Fix"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "[#123)" not in result
    assert "[#456)" not in result
    assert "Feature Test" in result
    assert "Bug Fix" in result


def test_format_version_info_malformed_refs() -> None:
    changes = "Feature [#123 Test\nBug (#456)] Fix"
    result = format_version_info("1.0.0", "2.0.0", changes)
    assert "Feature" in result
    assert "Bug" in result
    assert "Test" in result
    assert "Fix" in result


def test_check_for_software_updates_success() -> None:
    """Test successful software update check."""
    mock_release = {"tag_name": "v2.0.0", "body": "Test changes"}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.get_release_info", return_value=mock_release),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.LocalFilesystem.get_git_commit_hash",
            return_value="abc123",
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.offer_update", return_value=True),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info"),
    ):
        assert check_for_software_updates(Mock()) is True


def test_check_for_software_updates_network_error() -> None:
    """Test software update check with network error."""
    with (
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.get_release_info",
            side_effect=httpx2_ConnectError("Network error"),
        ),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.LocalFilesystem.get_git_commit_hash",
            return_value="abc123",
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert check_for_software_updates(Mock()) is False
        mock_logging_error.assert_called_once()


def test_update_check_fails_gracefully_with_stale_ssl_cert_file(tmp_path, monkeypatch) -> None:
    """
    A stale SSL_CERT_FILE makes the update check fail instead of crashing the application.

    GIVEN: SSL_CERT_FILE points to a CA bundle that no longer exists
    WHEN: The startup update check runs
    THEN: The check reports failure and returns normally
    """
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "uninstalled-tool-ca.pem"))
    with patch(
        "ardupilot_methodic_configurator.data_model_software_updates.LocalFilesystem.get_git_commit_hash",
        return_value="abc123",
    ):
        assert check_for_software_updates(Mock()) is False


def test_update_check_fails_gracefully_with_malformed_proxy_url(monkeypatch) -> None:
    """
    A malformed proxy URL makes the update check fail instead of crashing the application.

    GIVEN: HTTPS_PROXY has a non-numeric port
    WHEN: The startup update check runs
    THEN: The check reports failure and returns normally
    """
    for name in ("https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:invalid")
    with patch(
        "ardupilot_methodic_configurator.data_model_software_updates.LocalFilesystem.get_git_commit_hash",
        return_value="abc123",
    ):
        assert check_for_software_updates(Mock()) is False


def test_offer_update_newer_version() -> None:
    """Test offering an update when a newer version is available."""
    latest_release = {"tag_name": "v2.0.0", "body": "New features"}
    current_version = "1.0.0"
    accepting_presenter = Mock(return_value=True)
    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info"),
    ):
        assert offer_update(latest_release, current_version, accepting_presenter) is True
        accepting_presenter.assert_called_once()


class TestFindAsset:
    """Tests for the _find_asset helper."""

    def test_returns_first_matching_extension(self) -> None:
        assets = [
            {"name": "source.tar.gz"},
            {"name": "setup.exe"},
            {"name": "other.exe"},
        ]
        assert _find_asset(assets, ".exe") == {"name": "setup.exe"}

    def test_returns_none_when_no_match(self) -> None:
        assets = [{"name": "source.tar.gz"}, {"name": "linux.deb"}]
        assert _find_asset(assets, ".exe") is None

    def test_returns_none_on_empty_list(self) -> None:
        assert _find_asset([], ".exe") is None

    def test_matching_is_case_insensitive(self) -> None:
        assets = [{"name": "Setup.EXE"}]
        assert _find_asset(assets, ".exe") == {"name": "Setup.EXE"}

    def test_asset_without_name_key_is_skipped(self) -> None:
        assets = [{}, {"name": "app.dmg"}]
        assert _find_asset(assets, ".dmg") == {"name": "app.dmg"}


class TestSelectInstallPlan:
    """Tests for select_install_plan, the pure decision of how to install a release."""

    def test_windows_without_assets_has_no_plan(self) -> None:
        assert select_install_plan("Windows", []) is None

    def test_windows_prefers_exe_over_other_assets(self) -> None:
        assets = [{"name": "source.tar.gz"}, {"name": "setup.exe"}]
        assert select_install_plan("Windows", assets) == InstallPlan(download_and_install_on_windows, {"name": "setup.exe"})

    def test_windows_without_exe_has_no_plan(self) -> None:
        assert select_install_plan("Windows", [{"name": "source.tar.gz"}, {"name": "app.dmg"}]) is None

    def test_macos_uses_dmg_when_available(self) -> None:
        assets = [{"name": "source.tar.gz"}, {"name": "app.dmg"}]
        assert select_install_plan("Darwin", assets) == InstallPlan(download_and_install_on_macos, {"name": "app.dmg"})

    def test_macos_without_dmg_falls_back_to_pip(self) -> None:
        assert select_install_plan("Darwin", []) == InstallPlan(_install_with_pip, macos_without_dmg=True)
        assert select_install_plan("Darwin", [{"name": "setup.exe"}]) == InstallPlan(_install_with_pip, macos_without_dmg=True)

    def test_linux_uses_pip_regardless_of_assets(self) -> None:
        assert select_install_plan("Linux", [{"name": "app.dmg"}, {"name": "setup.exe"}]) == InstallPlan(_install_with_pip)

    def test_unknown_platform_uses_pip(self) -> None:
        assert select_install_plan("FreeBSD", []) == InstallPlan(_install_with_pip)


class TestInstallPlanRun:
    """Every plan is run the same way, whatever the platform installer behind it."""

    def test_asset_plan_hands_asset_release_and_progress_to_its_installer(self) -> None:
        asset = {"browser_download_url": "https://github.com/ArduPilot/r/v1/app.exe", "name": "app.exe"}
        release = {"assets": [asset]}
        progress = Mock()
        installer = Mock(return_value=True)

        assert InstallPlan(installer, asset).run(release, progress) is True

        installer.assert_called_once_with(asset, release, progress)

    def test_failing_installer_makes_the_plan_fail(self) -> None:
        asset = {"name": "app.exe"}
        assert InstallPlan(Mock(return_value=False), asset).run({}, None) is False

    def test_pip_plan_ignores_assets_and_forwards_progress(self) -> None:
        progress = Mock()
        with patch("ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release") as backend:
            backend.return_value = False
            assert InstallPlan(_install_with_pip).run({"assets": []}, progress) is False

        backend.assert_called_once_with(progress_callback=progress)


def test_install_release_windows_without_assets_logs_error(caplog) -> None:
    """Test that Windows with no assets fails and logs an error instead of falling back."""
    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release") as mock_pip,
    ):
        assert install_release({"assets": []}) is False

    mock_pip.assert_not_called()
    assert caplog.text


def test_install_release_windows_success() -> None:
    """Test successful download on Windows."""
    latest_release = {"assets": [{"browser_download_url": "https://example.com/file.exe", "name": "file.exe"}]}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_windows", return_value=True
        ),
    ):
        assert install_release(latest_release) is True


def test_install_release_windows_error() -> None:
    """Test failed download on Windows due to missing assets."""
    latest_release = {"assets": []}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert install_release(latest_release) is False
        mock_logging_error.assert_called_once()


def test_install_release_linux() -> None:
    """Test download on Linux."""
    latest_release = {}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Linux"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release", return_value=True
        ),
    ):
        assert install_release(latest_release) is True


def test_install_release_no_dialog() -> None:
    """Test download with no dialog."""
    latest_release = {"assets": [{"browser_download_url": "url", "name": "name.exe"}]}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_windows", return_value=True
        ),
    ):
        assert install_release(latest_release) is True


def test_offer_update_network_error(presenter) -> None:  # pylint: disable=redefined-outer-name
    """Test network error during update check."""
    latest_release = {"tag_name": "v2.0.0"}
    current_version = "1.0.0"

    with (
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.format_version_info",
            side_effect=httpx2_ConnectError("Network error"),
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert not offer_update(latest_release, current_version, presenter)
        mock_logging_error.assert_called_once()


def test_add_update_argparse_arguments() -> None:
    """Test adding command line arguments."""
    parser = ArgumentParser()
    result = add_update_argparse_arguments(parser)

    # Check that the parser has our argument
    found = False
    for action in result._actions:
        if action.dest == "skip_check_for_updates":
            found = True
            break

    assert found is True


def test_offer_update_older_version(presenter) -> None:  # pylint: disable=redefined-outer-name
    """Test offering with an older version available (should not update)."""
    latest_release = {"tag_name": "v0.9.0", "body": "Old features"}
    current_version = "1.0.0"

    with patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info") as mock_logging_info:
        assert offer_update(latest_release, current_version, presenter) is False
        mock_logging_info.assert_called_once()


def test_offer_update_user_cancels() -> None:
    """Test when user cancels the update dialog."""
    latest_release = {"tag_name": "v2.0.0", "body": "New features"}
    current_version = "1.0.0"
    declining_presenter = Mock(return_value=False)  # User cancels the dialog

    with patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url"):
        assert offer_update(latest_release, current_version, declining_presenter) is False
        declining_presenter.assert_called_once()


def test_install_release_linux_failure() -> None:
    """Test failed download on Linux."""
    latest_release = {}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Linux"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release", return_value=False
        ),  # Failed install
    ):
        assert install_release(latest_release) is False


def test_install_release_mac() -> None:
    """Test download on macOS with no DMG asset falls back to pip."""
    latest_release = {}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Darwin"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release", return_value=True
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info"),
    ):
        assert install_release(latest_release) is True


def test_install_release_mac_with_dmg(mock_dialog) -> None:  # pylint: disable=redefined-outer-name
    """Test download on macOS uses DMG when a .dmg asset is available."""
    dmg_url = "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v2/app.dmg"
    dmg_name = "app.dmg"
    latest_release = {
        "assets": [
            {
                "browser_download_url": dmg_url,
                "name": dmg_name,
            }
        ]
    }

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Darwin"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_macos", return_value=True
        ) as mock_dmg_install,
    ):
        assert install_release(latest_release, mock_dialog.update_progress) is True
        mock_dmg_install.assert_called_once_with(latest_release["assets"][0], latest_release, mock_dialog.update_progress)


def test_install_release_mac_dmg_failure() -> None:
    """Test download on macOS returns False when DMG installation fails."""
    latest_release = {
        "assets": [
            {
                "browser_download_url": "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v2/app.dmg",
                "name": "app.dmg",
            }
        ]
    }

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Darwin"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_macos", return_value=False),
    ):
        assert install_release(latest_release) is False


def test_install_release_mac_exception() -> None:
    """Test download on macOS handles exceptions gracefully."""
    latest_release = {
        "assets": [
            {
                "browser_download_url": "https://github.com/ArduPilot/MethodicConfigurator/releases/download/v2/app.dmg",
                "name": "app.dmg",
            }
        ]
    }

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Darwin"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_macos",
            side_effect=RuntimeError("Unexpected error"),
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error"),
    ):
        assert install_release(latest_release) is False


def test_check_for_software_updates_value_error() -> None:
    """Test software update check with ValueError."""
    with (
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.get_release_info",
            side_effect=ValueError("Format error"),
        ),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.LocalFilesystem.get_git_commit_hash",
            return_value="abc123",
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info"),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert check_for_software_updates(Mock()) is False
        mock_logging_error.assert_called_once()


def test_offer_update_malformed_tag_name(presenter) -> None:  # pylint: disable=redefined-outer-name
    """Test handling of malformed version tag."""
    latest_release = {"tag_name": "not_a_version"}
    current_version = "1.0.0"

    with patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error:
        assert not offer_update(latest_release, current_version, presenter)
        mock_logging_error.assert_called_once()


def test_offer_update_equal_versions(presenter) -> None:  # pylint: disable=redefined-outer-name
    """Test when versions are exactly equal."""
    latest_release = {"tag_name": "v1.0.0", "body": "Same features"}
    current_version = "1.0.0"

    with patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info") as mock_logging_info:
        assert not offer_update(latest_release, current_version, presenter)
        mock_logging_info.assert_called_once()


def test_format_version_info_multiple_whitespace() -> None:
    """Test that multiple whitespace is cleaned up in the changes text."""
    changes = "Feature    with    extra    spaces\nBug     fix     with     spaces"
    result = format_version_info("1.0.0", "2.0.0", changes)

    assert "Feature with extra spaces" in result
    assert "Bug fix with spaces" in result
    assert "    " not in result  # No groups of multiple spaces


def test_offer_update_with_complex_release_data() -> None:
    """Test offering an update with a realistic GitHub release API response."""
    complex_release = {
        "url": "https://api.github.com/repos/ArduPilot/MethodicConfigurator/releases/12345678",
        "html_url": "https://github.com/ArduPilot/MethodicConfigurator/releases/tag/v2.0.0",
        "tag_name": "v2.0.0",
        "name": "Version 2.0.0",
        "prerelease": False,
        "created_at": "2024-04-01T12:00:00Z",
        "published_at": "2024-04-01T12:30:00Z",
        "body": (
            "## What's New\n"
            "* Feature: Added new capability\n"
            "* Fix: Resolved critical issue\n"
            "* Enhancement: Improved performance\n\n"
            "## Contributors\n"
            "* Developer1\n"
            "* Developer2"
        ),
        "assets": [
            {
                "url": "https://api.github.com/repos/ArduPilot/MethodicConfigurator/releases/assets/12345678",
                "id": 12345678,
                "name": "methodic_configurator_2.0.0_setup.exe",
                "label": "Windows Installer",
                "content_type": "application/x-msdownload",
                "state": "uploaded",
                "size": 15000000,
                "browser_download_url": (
                    "https://github.com/ArduPilot/MethodicConfigurator/releases/download/"
                    "v2.0.0/methodic_configurator_2.0.0_setup.exe"
                ),
            },
            {
                "url": "https://api.github.com/repos/ArduPilot/MethodicConfigurator/releases/assets/12345679",
                "id": 12345679,
                "name": "methodic_configurator-2.0.0.tar.gz",
                "label": "Source Code",
                "content_type": "application/gzip",
                "state": "uploaded",
                "size": 5000000,
                "browser_download_url": (
                    "https://github.com/ArduPilot/MethodicConfigurator/releases/download/"
                    "v2.0.0/methodic_configurator-2.0.0.tar.gz"
                ),
            },
        ],
    }
    current_version = "1.0.0"

    accepting_presenter = Mock(return_value=True)
    with patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url"):
        assert offer_update(complex_release, current_version, accepting_presenter) is True

        # Verify the presenter received the expected change information
        call_args = accepting_presenter.call_args[0][0]
        assert "Version 2.0.0" not in call_args  # Title should not be included
        assert "What's New" in call_args
        assert "Added new capability" in call_args
        assert "Resolved critical issue" in call_args
        assert "Improved performance" in call_args
        assert "Contributors" in call_args
        # Developer names should be in the text, they're not in PR/author format
        assert "Developer1" in call_args
        assert "Developer2" in call_args


def test_offer_update_with_prerelease_versions(presenter) -> None:  # pylint: disable=redefined-outer-name
    """Test with prerelease version numbers."""
    test_cases: list[tuple[str, str, bool]] = [
        # (latest_version, current_version, should_update)
        ("v2.0.0-beta.1", "1.0.0", True),  # Beta is newer than stable
        ("v2.0.0-rc.1", "2.0.0-beta.2", True),  # RC is newer than beta
        ("v2.0.0", "2.0.0-rc.1", True),  # Stable is newer than RC
        ("v1.0.0-rc.1", "1.0.0", False),  # Stable is newer than RC
        ("v1.2.3-alpha.1", "1.2.3-alpha.0", True),  # Alpha.1 is newer than alpha.0
    ]

    for latest, current, should_update in test_cases:
        latest_release = {"tag_name": latest, "body": f"Test changes for {latest}"}

        if should_update:
            # Test path where update should happen
            with patch("ardupilot_methodic_configurator.data_model_software_updates.webbrowser_open_url") as mock_browser:
                result = offer_update(latest_release, current, presenter)
                assert result is True, f"Failed with latest={latest}, current={current}"
                mock_browser.assert_called()
        else:
            # Test path where update should NOT happen
            with patch("ardupilot_methodic_configurator.data_model_software_updates.logging_info") as mock_info:
                result = offer_update(latest_release, current, presenter)
                assert result is False, f"Failed with latest={latest}, current={current}"
                mock_info.assert_called()


def test_install_release_windows_exception() -> None:
    """Test exception during Windows download."""
    latest_release = {"assets": [{"browser_download_url": "https://example.com/file.exe", "name": "file.exe"}]}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_windows",
            side_effect=Exception("Download failed"),
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert install_release(latest_release) is False
        mock_logging_error.assert_called_once()


def test_install_release_pip_exception() -> None:
    """Test exception during pip download."""
    latest_release = {}

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Linux"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_pip_release",
            side_effect=Exception("Pip install failed"),
        ),
        patch("ardupilot_methodic_configurator.data_model_software_updates.logging_error") as mock_logging_error,
    ):
        assert install_release(latest_release) is False
        mock_logging_error.assert_called_once()


def test_install_release_windows_asset_selection(mock_dialog) -> None:  # pylint: disable=redefined-outer-name
    """Test selection of the correct asset on Windows."""
    latest_release = {
        "assets": [
            {"browser_download_url": "https://example.com/source.tar.gz", "name": "source.tar.gz"},
            {"browser_download_url": "https://example.com/setup.exe", "name": "setup.exe"},
            {"browser_download_url": "https://example.com/linux.deb", "name": "linux.deb"},
        ]
    }

    with (
        patch("ardupilot_methodic_configurator.data_model_software_updates.platform.system", return_value="Windows"),
        patch(
            "ardupilot_methodic_configurator.data_model_software_updates.download_and_install_on_windows", return_value=True
        ) as mock_download,
    ):
        assert install_release(latest_release, mock_dialog.update_progress) is True
        # Should have chosen the .exe file
        mock_download.assert_called_once_with(latest_release["assets"][1], latest_release, mock_dialog.update_progress)
