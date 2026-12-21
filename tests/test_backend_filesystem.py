#!/usr/bin/env python3

"""
Tests for the backend_filesystem.py file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import sys
import tempfile
import unittest
from argparse import ArgumentParser, Namespace
from contextlib import ExitStack, nullcontext
from os import devnull as os_devnull
from os import path as os_path
from pathlib import Path
from shutil import which
from subprocess import CalledProcessError, SubprocessError, run
from unittest.mock import MagicMock, mock_open, patch

import pytest
from httpx2 import Client, MockTransport, Request, Response
from pymavlink.dialects.v20 import ardupilotmega as mavlink

from ardupilot_methodic_configurator import __main__ as app
from ardupilot_methodic_configurator import data_model_vehicle_project_opener as opener_module
from ardupilot_methodic_configurator.__main__ import initialize_filesystem
from ardupilot_methodic_configurator.annotate_params import create_doc_dict, get_xml_data
from ardupilot_methodic_configurator.backend_filesystem import (
    LocalFilesystem,
    _rename_file_preserving_git_history,
    validate_project_vehicle_type,
)
from ardupilot_methodic_configurator.data_model_configuration_step import SerialDetour, mark_serial_protocol_disabled
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_vehicle_project import VehicleProjectManager
from ardupilot_methodic_configurator.data_model_vehicle_project_creator import NewVehicleProjectSettings
from ardupilot_methodic_configurator.data_model_vehicle_project_opener import VehicleProjectOpener, VehicleProjectOpenError
from ardupilot_methodic_configurator.frontend_tkinter_component_editor_base import ComponentEditorWindowBase
from ardupilot_methodic_configurator.log_analysis.backend_data_sources import load_apm_pdef

# pylint: disable=too-many-lines, protected-access

REFRESHED_METADATA = (
    '<paramfile><param name="ArduCopter:NEW_PARAM" humanName="New parameter" documentation="New firmware metadata">'
    '<field name="RebootRequired">True</field></param></paramfile>'
)


def _read_pending_parameter_version(project: Path) -> str | None:
    data = json.loads((project / "vehicle_components.json").read_text(encoding="utf-8"))
    version = data.get("Parameter files firmware version")
    return version if isinstance(version, str) else None


@pytest.fixture(name="firmware_project")
def fixture_firmware_project(tmp_path: Path) -> Path:
    """Provide a real project with old metadata and schema-valid component JSON."""
    template = (
        Path(__file__).parents[1]
        / "ardupilot_methodic_configurator/vehicle_templates/ArduCopter/empty_4.6.x/vehicle_components.json"
    )
    (tmp_path / "vehicle_components.json").write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "01_project.param").write_text("NEW_PARAM,1\n", encoding="utf-8")
    (tmp_path / "apm.pdef.xml").write_text(
        '<paramfile><param name="ArduCopter:OLD_PARAM" humanName="Old parameter"/></paramfile>', encoding="utf-8"
    )
    return tmp_path


@pytest.fixture(name="project_with_pending_version")
def fixture_project_with_pending_version(firmware_project: Path) -> Path:
    """Provide a project whose component metadata and parameter files record different firmware versions."""
    components_path = firmware_project / "vehicle_components.json"
    components = json.loads(components_path.read_text(encoding="utf-8"))
    components["Parameter files firmware version"] = "4.6.3"
    components["Components"]["Flight Controller"]["Firmware"]["Version"] = "4.7.2"
    components_path.write_text(json.dumps(components), encoding="utf-8")
    return firmware_project


@pytest.fixture(name="metadata_download")
def fixture_metadata_download(firmware_project: Path, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace network IO and check that staged downloads leave project files intact."""
    components_path = firmware_project / "vehicle_components.json"
    original_components = components_path.read_bytes()
    metadata_path = firmware_project / "apm.pdef.xml"
    original_metadata = metadata_path.read_bytes()

    def download(_url: str, destination: str) -> bool:
        if Path(destination) != metadata_path:
            assert metadata_path.read_bytes() == original_metadata
        assert components_path.read_bytes() == original_components
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    downloader = MagicMock(side_effect=download)
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", downloader)
    monkeypatch.setattr("ardupilot_methodic_configurator.annotate_params.download_file_from_url", downloader)
    return downloader


@pytest.mark.parametrize("opening_method", ["direct", "selected", "last"])
@pytest.mark.parametrize("use_fallback", [False, True])
def test_opening_project_refreshes_metadata_and_persists_firmware_once(
    firmware_project: Path,
    metadata_download: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    opening_method: str,
    use_fallback: bool,
) -> None:
    """
    Replace stale XML before committing the connected firmware version to JSON.

    GIVEN: A project recorded for 4.6.3 and an FC running 4.7.2
    WHEN: The project is opened directly, selected, or reopened as the last project
    THEN: Primary or fallback XML is parsed before JSON advances, and reopening uses the cache
    """
    other_project = firmware_project / "other_project"
    other_project.mkdir()
    (other_project / "apm.pdef.xml").write_text('<paramfile><param name="WRONG_CWD_PARAM"/></paramfile>', encoding="utf-8")
    monkeypatch.chdir(other_project)
    if use_fallback:
        successful_download = metadata_download.side_effect

        def download_with_fallback(url: str, destination: str) -> bool:
            if url.startswith("https://firmware.ardupilot.org/"):
                return False
            return successful_download(url, destination)

        metadata_download.side_effect = download_with_fallback
    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    if opening_method == "direct":
        # Exercise the constructor path, used when starting with --vehicle-dir.
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    else:
        opener = VehicleProjectOpener(filesystem)
        if opening_method == "selected":
            opener.open_vehicle_directory(str(firmware_project))
        else:
            opener.open_last_vehicle_directory(str(firmware_project))

    saved_components = json.loads((firmware_project / "vehicle_components.json").read_text(encoding="utf-8"))
    assert saved_components["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.7.2"
    assert "Parameter metadata firmware version" not in saved_components
    expected_version = "4.7" if use_fallback else "4.7.2"
    assert f"<!-- AMC parameter metadata: Copter {expected_version} -->" in (firmware_project / "apm.pdef.xml").read_text(
        encoding="utf-8"
    )
    assert filesystem.doc_dict["NEW_PARAM"]["RebootRequired"] is True
    assert "New firmware metadata" in filesystem.doc_dict["NEW_PARAM"]["doc_tooltip"]
    assert "OLD_PARAM" not in filesystem.doc_dict
    assert metadata_download.call_args_list[0].args[0] == (
        "https://firmware.ardupilot.org/Copter/stable-4.7.2/__METADATA__/apm.pdef.xml"
    )
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"

    # Repeat in the same process, then simulate restarting the application.
    VehicleProjectOpener(filesystem).open_vehicle_directory(str(firmware_project))
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"
    assert reopened.doc_dict["NEW_PARAM"]["RebootRequired"] is True
    assert metadata_download.call_count == (2 if use_fallback else 1)
    if use_fallback:
        assert metadata_download.call_args.args[0] == (
            "https://raw.githubusercontent.com/ArduPilot/ParameterRepository/refs/heads/main/Copter-4.7/apm.pdef.xml"
        )


@pytest.mark.parametrize("restart", [False, True], ids=["same-session", "restart"])
def test_parameter_upgrade_retries_only_the_unsaved_files(
    firmware_project: Path, metadata_download: MagicMock, restart: bool
) -> None:
    """
    Retain the source version until every parameter file is saved in the new form.

    GIVEN: A project with two legacy step files and refreshed controller metadata
    WHEN: Writing the second converted file fails and the upgrade is retried
    THEN: Only the unfinished file is converted and a later disk read clears the pending version
    """
    first_file = firmware_project / "01_project.param"
    second_file = firmware_project / "02_other.param"
    first_file.write_text("ANGLE_MAX,4500\n", encoding="utf-8")
    second_file.write_text("ANGLE_MAX,3000\n", encoding="utf-8")
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    export = filesystem.export_to_param

    def fail_second_write(params: ParDict, filename_out: str, annotate_doc: bool) -> None:
        if filename_out == second_file.name:
            msg = "disk full"
            raise OSError(msg)
        export(params, filename_out, annotate_doc=annotate_doc)

    with patch.object(filesystem, "export_to_param", side_effect=fail_second_write), pytest.raises(OSError, match="disk full"):
        filesystem.upgrade_project_parameter_files("4.7.2 official release")
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"
    assert ParDict.from_file(str(first_file))["ATC_ANGLE_MAX"].value == 45
    assert ParDict.from_file(str(second_file))["ANGLE_MAX"].value == 3000

    if restart:
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    with patch.object(filesystem, "export_to_param", wraps=filesystem.export_to_param) as save:
        filesystem.upgrade_project_parameter_files("4.7.2")
    assert [call.args[1] for call in save.call_args_list] == [second_file.name]
    assert ParDict.from_file(str(second_file))["ATC_ANGLE_MAX"].value == 30
    assert filesystem.file_parameters[first_file.name]["ATC_ANGLE_MAX"].value == 45
    assert filesystem.file_parameters[second_file.name]["ATC_ANGLE_MAX"].value == 30
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"
    assert metadata_download.call_count == 1

    filesystem.upgrade_project_parameter_files("4.7.2")
    assert _read_pending_parameter_version(firmware_project) is None


@pytest.mark.parametrize("method", ["open_vehicle_directory", "open_last_vehicle_directory"])
@pytest.mark.parametrize("advertised_type", ["ArduPlane", "ArduCopter"])
def test_connected_controller_rejects_other_vehicle_family_before_project_changes(
    firmware_project: Path, metadata_download: MagicMock, method: str, advertised_type: str
) -> None:
    """A selected Copter project must not be modified for a connected Plane."""
    original_components = (firmware_project / "vehicle_components.json").read_bytes()
    original_xml = (firmware_project / "apm.pdef.xml").read_bytes()
    filesystem = LocalFilesystem(None, "ArduPlane", "4.7.2", False, False)  # noqa: FBT003
    controller = MagicMock()
    controller.info.vehicle_type = advertised_type
    controller.info.firmware_type = "ArduPlane"
    manager = VehicleProjectManager(filesystem, controller)
    with (
        patch.object(manager, "store_recently_used_vehicle_dir"),
        pytest.raises(VehicleProjectOpenError, match="ArduPlane") as error,
    ):
        getattr(manager, method)(str(firmware_project))
    assert "ArduCopter" in error.value.message
    assert error.value.title == "Incompatible vehicle project"
    assert isinstance(error.value.__cause__, ValueError)
    assert str(error.value.__cause__) == error.value.message
    assert (firmware_project / "vehicle_components.json").read_bytes() == original_components
    assert (firmware_project / "apm.pdef.xml").read_bytes() == original_xml
    metadata_download.assert_not_called()


@pytest.mark.parametrize(
    "opening_method", ["startup", "startup_with_override", "open_vehicle_directory", "open_last_vehicle_directory"]
)
@pytest.mark.parametrize(
    ("mav_type", "banner_type"),
    [
        (mavlink.MAV_TYPE_QUADROTOR, "ArduPlane"),
        (mavlink.MAV_TYPE_COAXIAL, "ArduPlane"),
        (mavlink.MAV_TYPE_HELICOPTER, "ArduPlane"),
        (mavlink.MAV_TYPE_AIRSHIP, "ArduPlane"),
        (mavlink.MAV_TYPE_GROUND_ROVER, "CubeOrange"),
        (mavlink.MAV_TYPE_SURFACE_BOAT, "CubeOrange"),
    ],
)
def test_user_can_open_quadplane_project_with_heartbeat_override(
    firmware_project: Path, opening_method: str, mav_type: int, banner_type: str
) -> None:
    """
    Open a QuadPlane project with Plane metadata.

    GIVEN: Plane firmware advertises a different vehicle type in its heartbeat.
    WHEN: The user opens its project at startup, from a directory, or from history.
    THEN: The project opens and loads Plane parameter metadata.
    """
    components_path = firmware_project / "vehicle_components.json"
    components = json.loads(components_path.read_text(encoding="utf-8"))
    components["Components"]["Flight Controller"]["Firmware"].update(Type="ArduPlane", Version="4.7.2")
    components_path.write_text(json.dumps(components), encoding="utf-8")
    (firmware_project / "apm.pdef.xml").write_text(REFRESHED_METADATA.replace("ArduCopter:", "ArduPlane:"), encoding="utf-8")
    info = FlightControllerInfo()
    info.set_type(mav_type)
    info.firmware_type = banner_type
    info.flight_sw_version = "4.7.2"
    parameters = {} if banner_type == "ArduPlane" else {"Q_MAV_TYPE": float(mav_type)}
    controller = MagicMock(info=info, fc_parameters=parameters)

    if opening_method.startswith("startup"):
        args = Namespace(
            vehicle_dir=str(firmware_project),
            vehicle_type="ArduPlane" if opening_method == "startup_with_override" else "",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )
        state = app.ApplicationState(args)
        state.flight_controller = controller
        state.vehicle_type = app.resolve_vehicle_type(args, controller)
        with patch.object(app, "show_error_message"):
            initialize_filesystem(state)
        filesystem = state.local_filesystem
    else:
        filesystem = LocalFilesystem(None, info.vehicle_type, info.flight_sw_version, False, False)  # noqa: FBT003
        manager = VehicleProjectManager(filesystem, controller)
        with patch.object(manager, "store_recently_used_vehicle_dir"):
            assert getattr(manager, opening_method)(str(firmware_project)) == str(firmware_project)

    assert filesystem.vehicle_type == "ArduPlane"
    assert filesystem.doc_dict["NEW_PARAM"]["RebootRequired"] is True


@pytest.mark.parametrize("connected_type", ["ArduCopter", "Heli"])
def test_copter_and_heli_share_a_firmware_family(firmware_project: Path, connected_type: str) -> None:
    """A helicopter controller can use a Copter project and vice versa."""
    assert validate_project_vehicle_type(str(firmware_project), connected_type) == "ArduCopter"


@pytest.mark.parametrize(
    ("project_type", "connected_type", "expected_project_type"),
    [
        ("Rover", "ArduRover", "Rover"),
        ("ArduRover", "Rover", "Rover"),
        ("Blimp", "ArduBlimp", "Blimp"),
        ("Heli", "ArduCopter", "Heli"),
    ],
)
def test_vehicle_family_aliases_are_accepted(
    firmware_project: Path, project_type: str, connected_type: str, expected_project_type: str
) -> None:
    """Equivalent project and controller type names must not block opening a project."""
    components_path = firmware_project / "vehicle_components.json"
    data = json.loads(components_path.read_text(encoding="utf-8"))
    data["Components"]["Flight Controller"]["Firmware"]["Type"] = project_type
    components_path.write_text(json.dumps(data), encoding="utf-8")
    assert validate_project_vehicle_type(str(firmware_project), connected_type) == expected_project_type


def test_unknown_controller_type_does_not_reject_a_project(firmware_project: Path) -> None:
    """Offline use or an unidentified controller must not be treated as a mismatch."""
    assert validate_project_vehicle_type(str(firmware_project), "") == "ArduCopter"
    controller = MagicMock()
    controller.master = None
    controller.info.vehicle_type = "ArduPlane"
    manager = VehicleProjectManager(MagicMock(), controller)
    manager._opener.open_vehicle_directory = MagicMock(return_value=str(firmware_project))
    manager.store_recently_used_vehicle_dir = MagicMock()
    assert manager.open_vehicle_directory(str(firmware_project)) == str(firmware_project)


@pytest.mark.parametrize(
    "components",
    [
        {},
        {"Components": {}},
        {"Components": {"Flight Controller": {}}},
        {"Components": {"Flight Controller": {"Firmware": {}}}},
    ],
)
def test_project_without_a_recorded_vehicle_type_remains_openable(firmware_project: Path, components: dict) -> None:
    """Incomplete project metadata does not invent a vehicle-family mismatch."""
    (firmware_project / "vehicle_components.json").write_text(json.dumps(components), encoding="utf-8")
    assert validate_project_vehicle_type(str(firmware_project), "ArduCopter") == ""


@pytest.mark.parametrize("fallback", ["", "ArduCopter"])
def test_untyped_project_keeps_plane_identity_after_failed_refresh(firmware_project: Path, fallback: str) -> None:
    """A QuadPlane with a multicopter heartbeat can reopen its upgraded project."""
    path = firmware_project / "vehicle_components.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["Components"]["Flight Controller"]["Firmware"]["Type"]
    path.write_text(json.dumps(data), encoding="utf-8")
    (firmware_project / "apm.pdef.xml").write_text(REFRESHED_METADATA.replace("ArduCopter:", "ArduPlane:"), encoding="utf-8")
    info = FlightControllerInfo()
    info.vehicle_type = "ArduCopter"
    controller = MagicMock(master=object(), info=info, fc_parameters={"Q_MAV_TYPE": 2.0})
    filesystem = LocalFilesystem(None, fallback, "4.7.2", False, False, load_project=False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem, controller)

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", return_value=False):
        opener.open_vehicle_directory(str(firmware_project), fallback_vehicle_type=fallback)
        assert filesystem.parameter_metadata_refresh_failed
        assert (
            json.loads(path.read_text(encoding="utf-8"))["Components"]["Flight Controller"]["Firmware"]["Type"] == "ArduPlane"
        )
        opener.open_vehicle_directory(str(firmware_project), fallback_vehicle_type=fallback)

    assert filesystem.vehicle_type == "ArduPlane"


def test_missing_component_file_does_not_invent_a_vehicle_family(firmware_project: Path) -> None:
    """A missing component file leaves the project vehicle family unknown."""
    (firmware_project / "vehicle_components.json").unlink()
    assert validate_project_vehicle_type(str(firmware_project), "ArduCopter") == ""


def test_vehicle_type_check_handles_utf8_bom(firmware_project: Path) -> None:
    """A BOM in component JSON must not prevent detection of an incompatible FC."""
    components = firmware_project / "vehicle_components.json"
    contents = components.read_text(encoding="utf-8")
    components.write_text(contents, encoding="utf-8-sig")
    with pytest.raises(ValueError, match="ArduPlane"):
        validate_project_vehicle_type(str(firmware_project), "ArduPlane")


def test_xml_loader_reuses_current_directory_cache_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing callers can use local metadata without network access."""
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "apm.pdef.xml").write_text(REFRESHED_METADATA, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url") as download:
        root = get_xml_data("https://example.invalid/", str(project), "apm.pdef.xml", "ArduCopter")
    assert root.find("param") is not None
    download.assert_not_called()


@pytest.mark.parametrize(
    ("source_version", "target_version"), [("4.7.2", "invalid"), ("invalid", "4.7.2"), ("4.7.2", "4.6.3")]
)
def test_pending_upgrade_is_not_cleared_for_invalid_or_older_firmware(
    project_with_pending_version: Path, source_version: str, target_version: str
) -> None:
    """Unknown versions and a downgrade do not prove that upgrades were saved."""
    project = project_with_pending_version
    components_path = project / "vehicle_components.json"
    components = json.loads(components_path.read_text(encoding="utf-8"))
    components["Parameter files firmware version"] = source_version
    components_path.write_text(json.dumps(components), encoding="utf-8")
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    filesystem.upgrade_project_parameter_files(target_version)
    assert _read_pending_parameter_version(project) == source_version


def test_pending_upgrade_can_be_cleared_when_firmware_versions_are_equal(project_with_pending_version: Path) -> None:
    """Equal valid versions with unchanged files are safe to mark complete."""
    project = project_with_pending_version
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    filesystem.upgrade_project_parameter_files("4.6.3")
    assert _read_pending_parameter_version(project) is None


def test_clearing_absent_pending_upgrade_is_a_noop(firmware_project: Path) -> None:
    """Projects without pending upgrades are not rewritten."""
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "", False, False)  # noqa: FBT003
    original = (firmware_project / "vehicle_components.json").read_bytes()
    filesystem.upgrade_project_parameter_files("4.6.3")
    assert (firmware_project / "vehicle_components.json").read_bytes() == original


def test_pending_upgrade_leaves_read_only_templates_untouched(project_with_pending_version: Path) -> None:
    """Read-only templates retain both their files and the pending version."""
    project = project_with_pending_version
    step_file = project / "01_project.param"
    step_file.write_text("ANGLE_MAX,4500\n", encoding="utf-8")
    with patch.dict("os.environ", {"AMC_COMPONENT_TEMPLATES_DIR_TEST": str(project.parent)}):
        filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
        filesystem.upgrade_project_parameter_files("4.7.2")
    assert step_file.read_text(encoding="utf-8") == "ANGLE_MAX,4500\n"
    assert _read_pending_parameter_version(project) == "4.6.3"


@pytest.mark.skipif(sys.platform != "win32", reason="Drive letters exist only on Windows")
def test_project_on_another_drive_is_not_treated_as_read_only_template(tmp_path: Path) -> None:
    """A project on a different drive from the templates is editable, while templates stay read-only."""
    templates_dir = tmp_path / "templates"
    drive = os_path.splitdrive(str(tmp_path))[0]
    other_drive = "D:" if drive.casefold() != "d:" else "E:"
    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    with patch.object(app.ProgramSettings, "get_templates_base_dir", return_value=str(templates_dir)):
        assert not filesystem.is_read_only_template(f"{other_drive}\\ArduCopter_project")
        assert filesystem.is_read_only_template(str(templates_dir / "ArduCopter" / "empty_4.7.x"))


def test_failed_pending_upgrade_save_keeps_state_for_retry(project_with_pending_version: Path) -> None:
    """A failed component JSON write must not forget the pending source version."""
    project = project_with_pending_version
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    with (
        patch.object(filesystem, "save_vehicle_components_json_data", return_value=(True, "disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        filesystem.upgrade_project_parameter_files("4.7.2")
    assert _read_pending_parameter_version(project) == "4.6.3"
    filesystem.upgrade_project_parameter_files("4.7.2")
    assert _read_pending_parameter_version(project) is None


def test_pending_upgrade_completion_preserves_concurrent_component_edit(project_with_pending_version: Path) -> None:
    """
    Preserve a newer component edit while confirming a firmware upgrade.

    GIVEN: A project opens with converted step files and a pending source version.
    WHEN: Another instance saves component changes before the upgrade is confirmed.
    THEN: Confirmation leaves the saved edit and pending version intact, and can succeed after reopening.
    """
    project = project_with_pending_version
    (project / "01_project.param").write_text("ATC_ANGLE_MAX,45\n", encoding="utf-8")
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    components_path = project / "vehicle_components.json"
    edited = json.loads(components_path.read_text(encoding="utf-8"))
    edited["Configuration template"] = "Saved in another instance"
    edited["Components"]["Flight Controller"]["Firmware"]["Version"] = "4.7.3"
    components_path.write_text(json.dumps(edited), encoding="utf-8")

    filesystem.upgrade_project_parameter_files("4.7.2")

    assert json.loads(components_path.read_text(encoding="utf-8")) == edited
    assert _read_pending_parameter_version(project) == "4.6.3"

    reopened = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    reopened.upgrade_project_parameter_files("4.7.3")

    assert _read_pending_parameter_version(project) is None
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert saved["Configuration template"] == edited["Configuration template"]
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.7.3"


def test_pending_upgrade_is_kept_when_step_files_are_missing(project_with_pending_version: Path) -> None:
    """A loaded project cannot confirm a pending upgrade if its step files disappear from disk."""
    project = project_with_pending_version
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    (project / "01_project.param").unlink()

    filesystem.upgrade_project_parameter_files("4.7.2")

    assert _read_pending_parameter_version(project) == "4.6.3"


def test_missing_step_defers_clearing_pending_upgrade_when_a_converted_step_remains(
    project_with_pending_version: Path,
) -> None:
    """
    Keep the source firmware available when the disk read omits a loaded step.

    GIVEN: The project has one converted step and one step with a legacy parameter.
    WHEN: The legacy step disappears after loading, then is restored.
    THEN: The first upgrade keeps the pending source and the retry converts the restored step.
    """
    project = project_with_pending_version
    converted_step = project / "01_project.param"
    converted_step.write_text("ATC_ANGLE_MAX,45\n", encoding="utf-8")
    legacy_step = project / "02_other.param"
    legacy_step.write_text("ANGLE_MAX,3000\n", encoding="utf-8")
    filesystem = LocalFilesystem(str(project), "ArduCopter", "", False, False)  # noqa: FBT003
    legacy_step.unlink()

    filesystem.upgrade_project_parameter_files("4.7.2")

    assert _read_pending_parameter_version(project) == "4.6.3"
    assert converted_step.read_text(encoding="utf-8") == "ATC_ANGLE_MAX,45\n"
    legacy_step.write_text("ANGLE_MAX,3000\n", encoding="utf-8")
    filesystem.upgrade_project_parameter_files("4.7.2")

    assert ParDict.from_file(str(legacy_step))["ATC_ANGLE_MAX"].value == 30
    assert _read_pending_parameter_version(project) == "4.6.3"
    filesystem.upgrade_project_parameter_files("4.7.2")
    assert _read_pending_parameter_version(project) is None


def test_pending_parameter_version_survives_a_second_firmware_change(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """Refreshing metadata twice must not lose the version of unsaved parameter files."""
    LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = download
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.8.0", False, False)  # noqa: FBT003
    assert filesystem.get_fc_fw_version_from_vehicle_components_json() == "4.8.0"
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"


def test_download_is_staged_on_the_same_filesystem_as_the_project(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """Atomic publication must work when the system temporary directory is on another filesystem."""
    LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    assert metadata_download.call_count == 1
    assert Path(metadata_download.call_args.args[1]).parent.parent == firmware_project


def test_direct_start_rejects_other_vehicle_family_before_migration(firmware_project: Path) -> None:
    """A command-line project is checked against the connected controller first."""
    state = MagicMock()
    state.args.bin_log = ""
    state.args.vehicle_dir = str(firmware_project)
    state.flight_controller.info.vehicle_type = "ArduPlane"
    original_components = (firmware_project / "vehicle_components.json").read_bytes()
    original_xml = (firmware_project / "apm.pdef.xml").read_bytes()
    with (
        patch("ardupilot_methodic_configurator.__main__.show_error_message") as show_error,
        patch.object(opener_module, "migrate_vehicle_project_if_needed") as migrate,
        pytest.raises(VehicleProjectOpenError, match="ArduPlane"),
    ):
        initialize_filesystem(state)
    migrate.assert_not_called()
    assert isinstance(show_error.call_args.args[0], str)
    assert show_error.call_args.args[0]
    assert "ArduPlane" in show_error.call_args.args[1]
    assert (firmware_project / "vehicle_components.json").read_bytes() == original_components
    assert (firmware_project / "apm.pdef.xml").read_bytes() == original_xml


@pytest.mark.parametrize("connected", [True, False])
def test_direct_start_uses_compatible_project_type(firmware_project: Path, connected: bool) -> None:
    """Use the selected project type, and ignore stale controller identity when offline."""
    state = app.ApplicationState(
        Namespace(
            vehicle_dir=str(firmware_project),
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        ),
    )
    state.flight_controller = MagicMock()
    state.flight_controller.master = MagicMock() if connected else None
    state.flight_controller.info.vehicle_type = "ArduCopter" if connected else "ArduPlane"
    state.flight_controller.info.flight_sw_version = "4.6.3" if connected else ""
    state.vehicle_type = "ArduPlane" if connected else "ArduCopter"
    with patch.object(app, "show_error_message") as show_error:
        initialize_filesystem(state)
    assert state.local_filesystem.vehicle_type == "ArduCopter"
    assert "01_project.param" in state.local_filesystem.file_parameters
    show_error.assert_not_called()


def test_explicit_copter_type_is_respected_for_an_untyped_coaxial_project(firmware_project: Path) -> None:
    """
    Use Copter steps when the user selects Copter for a coaxial controller.

    GIVEN: The controller's coaxial heartbeat maps to Heli and the project has no saved Type.
    WHEN: The user opens the project with -t ArduCopter.
    THEN: The project loads and records ArduCopter.
    """
    path = firmware_project / "vehicle_components.json"
    components = json.loads(path.read_text(encoding="utf-8"))
    del components["Components"]["Flight Controller"]["Firmware"]["Type"]
    path.write_text(json.dumps(components), encoding="utf-8")
    info = FlightControllerInfo()
    info.set_type(mavlink.MAV_TYPE_COAXIAL)
    info.flight_sw_version = "4.6.3"
    state = app.ApplicationState(
        Namespace(
            vehicle_dir=str(firmware_project),
            vehicle_dir_explicit=True,
            vehicle_type="ArduCopter",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )
    )
    state.flight_controller = MagicMock(master=object(), info=info, fc_parameters={})
    state.vehicle_type = app.resolve_vehicle_type(state.args, state.flight_controller)

    initialize_filesystem(state)

    assert state.local_filesystem.configuration_steps_filename == "configuration_steps_ArduCopter.json"
    assert state.local_filesystem.get_fc_fw_type_from_vehicle_components_json() == "ArduCopter"
    assert "OLD_PARAM" in state.local_filesystem.doc_dict


@pytest.mark.parametrize("opening_method", ["direct", "selected"])
def test_user_can_open_project_with_legacy_rover_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opening_method: str
) -> None:
    """
    Open a legacy Rover project with Rover configuration and metadata.

    GIVEN: A project records ArduRover and the connected controller reports Rover.
    WHEN: The user opens the project directly or selects it from the project opener.
    THEN: The project loads with Rover metadata.
    """
    templates = Path(__file__).parents[1] / "ardupilot_methodic_configurator" / "vehicle_templates"
    monkeypatch.setenv("AMC_COMPONENT_TEMPLATES_DIR_TEST", str(templates))
    template = templates / "Rover" / "empty_4.7.x" / "vehicle_components.json"
    components = json.loads(template.read_text(encoding="utf-8"))
    components["Components"]["Flight Controller"]["Firmware"].update(Type="ArduRover", Version="4.7.2")
    (tmp_path / "vehicle_components.json").write_text(json.dumps(components), encoding="utf-8")
    (tmp_path / "01_project.param").write_text("NEW_PARAM,1\n", encoding="utf-8")
    (tmp_path / "apm.pdef.xml").write_text(REFRESHED_METADATA.replace("ArduCopter:", "Rover:"), encoding="utf-8")
    controller = MagicMock()
    controller.info.vehicle_type = "Rover"
    controller.info.flight_sw_version = "4.7.2"

    if opening_method == "direct":
        state = MagicMock(flight_controller=controller, vehicle_type="Rover")
        state.args.bin_log = ""
        state.args.vehicle_dir = str(tmp_path)
        state.args.allow_editing_template_files = False
        state.args.save_component_to_system_templates = False
        with patch.object(app, "show_error_message"):
            initialize_filesystem(state)
        filesystem = state.local_filesystem
    else:
        filesystem = LocalFilesystem(None, "Rover", "4.7.2", False, False)  # noqa: FBT003
        manager = VehicleProjectManager(filesystem, controller)
        with patch.object(manager, "store_recently_used_vehicle_dir"):
            assert manager.open_vehicle_directory(str(tmp_path)) == str(tmp_path)

    assert filesystem.vehicle_type == "Rover"
    assert filesystem.doc_dict["NEW_PARAM"]["RebootRequired"] is True


@pytest.mark.parametrize(
    "components",
    [
        pytest.param([], id="array-at-root"),
        pytest.param({"Components": []}, id="array-in-components"),
        pytest.param({"Components": {"Flight Controller": {"Firmware": {"Type": {"name": "Rover"}}}}}, id="object-type"),
        pytest.param({"Components": {"Flight Controller": {"Firmware": {"Type": ["Rover"]}}}}, id="array-type"),
        pytest.param({"Components": {"Flight Controller": {"Firmware": {"Type": None}}}}, id="null-type"),
        pytest.param({"Components": {"Flight Controller": {"Firmware": {"Type": 1}}}}, id="numeric-type"),
    ],
)
def test_user_sees_component_file_error_for_invalid_project_structure(tmp_path: Path, components: object) -> None:
    """
    Report invalid component data before modifying the project.

    GIVEN: A project contains valid JSON with an invalid component structure or firmware type.
    WHEN: The user opens it with a controller connected.
    THEN: Startup reports the component file error and does not migrate the project.
    """
    (tmp_path / "vehicle_components.json").write_text(json.dumps(components), encoding="utf-8")
    state = MagicMock()
    state.args.bin_log = ""
    state.args.vehicle_dir = str(tmp_path)
    state.flight_controller.info.vehicle_type = "Rover"

    with (
        patch.object(opener_module, "migrate_vehicle_project_if_needed") as migrate,
        patch.object(LocalFilesystem, "load_vehicle_project") as load_project,
        patch("ardupilot_methodic_configurator.__main__.show_error_message") as show_error,
        pytest.raises(VehicleProjectOpenError, match=r"vehicle_components\.json") as error,
    ):
        initialize_filesystem(state)

    show_error.assert_called_once_with("Incompatible vehicle project", str(error.value))
    migrate.assert_not_called()
    load_project.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "download",
        "malformed_xml",
        "empty_xml",
        "invalid_range",
        "invalid_bitmask",
        "missing_code",
        "wrong_family",
        "replace_xml",
    ],
)
def test_failed_firmware_refresh_preserves_cached_version_and_can_be_retried(
    firmware_project: Path, metadata_download: MagicMock, failure: str
) -> None:
    """
    Keep the cached metadata version when XML replacement cannot complete.

    GIVEN: Old project metadata and a failed refresh
    WHEN: The user opens the project before and after the failure is resolved
    THEN: The component version follows the controller and the cache version advances after the successful retry
    """
    components_path = firmware_project / "vehicle_components.json"
    version = "4.7.2"
    filesystem = LocalFilesystem(None, "ArduCopter", version, False, False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)
    successful_download = metadata_download.side_effect

    def fail_download(url: str, destination: str) -> bool:
        if failure == "download":
            return False
        successful_download(url, destination)
        invalid_xml = {
            "malformed_xml": "<paramfile>",
            "empty_xml": "<paramfile/>",
            "invalid_range": REFRESHED_METADATA.replace('RebootRequired">True', 'Range">bad 1'),
            "invalid_bitmask": REFRESHED_METADATA.replace('RebootRequired">True', 'Bitmask">bad:flag'),
            "missing_code": REFRESHED_METADATA.replace("</param>", "<values><value>On</value></values></param>"),
            "wrong_family": REFRESHED_METADATA.replace("<paramfile>", '<paramfile><firmware git_tag="Plane-4.7.2"/>'),
        }
        if failure in invalid_xml:
            Path(destination).write_text(invalid_xml[failure], encoding="utf-8")
        return True

    metadata_download.side_effect = fail_download
    xml_path = firmware_project / "apm.pdef.xml"
    original_xml = xml_path.read_bytes()
    replacement = patch.object(Path, "replace", side_effect=PermissionError) if failure == "replace_xml" else nullcontext()
    with replacement:
        assert opener.open_vehicle_directory(str(firmware_project)) == str(firmware_project)
    assert filesystem.parameter_metadata_refresh_failed
    assert "OLD_PARAM" in filesystem.doc_dict
    assert xml_path.read_bytes() == original_xml
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == version
    assert saved["Parameter metadata firmware version"] == "4.6.3"
    assert saved["Parameter files firmware version"] == "4.6.3"

    def download_on_retry(_url: str, destination: str) -> bool:
        assert json.loads(components_path.read_text(encoding="utf-8")) == saved
        assert xml_path.read_bytes() == original_xml
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = download_on_retry
    opener.open_vehicle_directory(str(firmware_project))
    assert not filesystem.parameter_metadata_refresh_failed
    assert "Parameter metadata firmware version" not in json.loads(components_path.read_text(encoding="utf-8"))
    assert filesystem.doc_dict["NEW_PARAM"]["RebootRequired"] is True


def test_standalone_component_save_after_failed_refresh_still_retries_on_reopen(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """
    Retry stale parameter metadata after a component save records the connected firmware.

    GIVEN: A project uses cached metadata after a refresh fails.
    WHEN: The standalone component editor reloads the project and saves the connected firmware.
    THEN: The application retries the download and records the new metadata version on success.
    """

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = lambda _url, _destination: False
    version = "4.7.2"
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", version, False, False)  # noqa: FBT003
    assert filesystem.parameter_metadata_refresh_failed
    assert "OLD_PARAM" in filesystem.doc_dict

    components_path = firmware_project / "vehicle_components.json"
    disk_data = json.loads(components_path.read_text(encoding="utf-8"))
    disk_data["Configuration template"] = "Recently edited template"
    components_path.write_text(json.dumps(disk_data), encoding="utf-8")
    editor = ComponentEditorWindowBase.create_for_testing(local_filesystem=filesystem)
    assert filesystem.get_fc_fw_version_from_vehicle_components_json() == version
    editor.data_model.set_component_value(("Flight Controller", "Firmware", "Version"), version)
    assert not editor.save_component_json()

    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == version
    assert saved["Configuration template"] == "Recently edited template"
    filesystem.upgrade_project_parameter_files(version)
    assert _read_pending_parameter_version(firmware_project) is None

    metadata_download.reset_mock(side_effect=True)
    metadata_download.side_effect = download
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", version, False, False)  # noqa: FBT003

    metadata_download.assert_called_once()
    assert "NEW_PARAM" in reopened.doc_dict
    assert "OLD_PARAM" not in reopened.doc_dict
    assert saved["Parameter metadata firmware version"] == "4.6.3"
    assert saved["Parameter files firmware version"] == "4.6.3"
    assert "Parameter metadata firmware version" not in json.loads(components_path.read_text(encoding="utf-8"))


def test_throttle_controller_uses_connected_firmware_after_failed_metadata_refresh(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """
    Recompute Copter throttle gains for the connected controller while cached XML is in use.

    GIVEN: A Copter 4.6 project and a 4.7 controller whose parameter metadata download fails.
    WHEN: Startup opens the project and upgrades the step files.
    THEN: Components start clean and reverting them leaves the 4.7 throttle rules active.
    """
    step = firmware_project / "28_throttle_controller.param"
    step.write_text("ATC_THR_MIX_MAN,0.5\nMOT_THST_HOVER,0.3\nPSC_ACCZ_I,3\nPSC_ACCZ_P,2\n", encoding="utf-8")
    (firmware_project / "01_project.param").unlink()
    metadata_download.side_effect = lambda _url, _destination: False
    fc_parameters = {"MOT_THST_HOVER": 0.3, "MOT_BAT_VOLT_MAX": 0.0, "PSC_D_ACC_I": 0.3, "PSC_D_ACC_P": 0.2}
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    assert filesystem.parameter_metadata_refresh_failed
    assert not filesystem.vehicle_components_fs.has_unsaved_changes("Components")

    filesystem.upgrade_project_parameter_files("4.7.2")
    upgraded = ParDict.from_file(str(step))
    assert upgraded["PSC_D_ACC_I"].value == pytest.approx(0.3)
    assert upgraded["PSC_D_ACC_P"].value == pytest.approx(0.2)
    filesystem.vehicle_components_fs.revert_key_in_place("Components")
    changes = filesystem.calculate_derived_and_forced_param_changes(list(fc_parameters), fc_parameters)

    assert changes[step.name]["PSC_D_ACC_I"].value == pytest.approx(0.06)
    assert changes[step.name]["PSC_D_ACC_P"].value == pytest.approx(0.03)


@pytest.mark.parametrize("cached_xml", [None, "<paramfile>"])
def test_failed_firmware_refresh_requires_usable_cached_xml(
    firmware_project: Path, metadata_download: MagicMock, cached_xml: str | None
) -> None:
    """
    Report a failed refresh when the project has no usable metadata.

    GIVEN: A project whose cached XML is missing or malformed
    WHEN: The user opens it and the firmware metadata download fails
    THEN: The project reports the refresh error and keeps its recorded firmware version
    """
    metadata_path = firmware_project / "apm.pdef.xml"
    if cached_xml is None:
        metadata_path.unlink()
    else:
        metadata_path.write_text(cached_xml, encoding="utf-8")
    components_path = firmware_project / "vehicle_components.json"
    original_components = components_path.read_bytes()
    metadata_download.side_effect = None
    metadata_download.return_value = False
    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    with pytest.raises(VehicleProjectOpenError, match=r"Could not load parameter metadata for firmware 4\.7\.2"):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(firmware_project))

    assert components_path.read_bytes() == original_components


@pytest.mark.parametrize(
    "cached_xml",
    ["valid", None, "<paramfile>", "", "<paramfile/>"],
    ids=["stale-xml", "missing-xml", "malformed-xml", "empty-file", "no-definitions"],
)
def test_development_metadata_is_retried_on_reopen(
    firmware_project: Path, metadata_download: MagicMock, cached_xml: str | None
) -> None:
    """
    Use development metadata provisionally when the firmware-specific sources fail.

    GIVEN: The release and minor-version snapshot are temporarily unavailable.
    WHEN: Opening uses development metadata and the user reopens offline, then with the controller.
    THEN: Offline opens use the existing definitions or the saved fallback, and connected opens retry the release source.
    """
    xml_path = firmware_project / "apm.pdef.xml"
    components_path = firmware_project / "vehicle_components.json"
    version = "4.7.2"
    if cached_xml is None:
        xml_path.unlink()
        data = json.loads(components_path.read_text(encoding="utf-8"))
        data["Components"]["Flight Controller"]["Firmware"]["Version"] = version
        components_path.write_text(json.dumps(data), encoding="utf-8")
    elif cached_xml != "valid":
        xml_path.write_text(cached_xml, encoding="utf-8")
    original_xml = xml_path.read_bytes() if cached_xml is not None else None

    def download_development_only(url: str, destination: str) -> bool:
        if "stable-" in url or "ParameterRepository" in url:
            return False
        Path(destination).write_text(REFRESHED_METADATA.replace("NEW_PARAM", "DEVELOPMENT_PARAM"), encoding="utf-8")
        return True

    metadata_download.side_effect = download_development_only
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", version, False, False)  # noqa: FBT003
    assert "DEVELOPMENT_PARAM" in filesystem.doc_dict
    assert filesystem.parameter_metadata_refresh_failed

    def download_release_only(url: str, destination: str) -> bool:
        assert f"stable-{version}/" in url
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.reset_mock(side_effect=True)
    metadata_download.return_value = False
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == version
    if cached_xml == "valid":
        assert saved["Parameter metadata firmware version"] == "4.6.3"
    else:
        assert "Parameter metadata firmware version" not in saved
    offline = LocalFilesystem(str(firmware_project), "ArduCopter", "", False, False)  # noqa: FBT003
    if cached_xml == "valid":
        assert xml_path.read_bytes() == original_xml
        assert "OLD_PARAM" in offline.doc_dict
    else:
        assert "DEVELOPMENT_PARAM" in offline.doc_dict
    metadata_download.assert_not_called()

    metadata_download.side_effect = download_release_only
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", version, False, False)  # noqa: FBT003

    metadata_download.assert_called_once()
    assert "NEW_PARAM" in reopened.doc_dict
    assert "DEVELOPMENT_PARAM" not in reopened.doc_dict
    assert "Parameter metadata firmware version" not in json.loads(components_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("downloaded_xml", "expected_version"),
    [
        (None, None),
        (REFRESHED_METADATA, "4.7.2"),
        (REFRESHED_METADATA.replace("<paramfile>", '<paramfile><firmware git_tag="Copter-4.7.1"/>'), "4.7.1"),
        (f"<!-- Generated from git tag Copter-4.7.0 on 2026-01-01 -->\n{REFRESHED_METADATA}", "4.7.0"),
    ],
    ids=["cached-xml", "untagged-release", "embedded-git-tag", "legacy-git-tag"],
)
def test_failed_component_save_preserves_recorded_firmware_version(
    firmware_project: Path, metadata_download: MagicMock, downloaded_xml: str | None, expected_version: str | None
) -> None:
    """
    Preserve the saved version if writing the updated components fails.

    GIVEN: A project whose component JSON cannot be written
    WHEN: The user opens the project
    THEN: An offline reopen recovers the XML version separately from the saved controller firmware
    """
    components_path = firmware_project / "vehicle_components.json"
    original_components = components_path.read_bytes()
    xml_path = firmware_project / "apm.pdef.xml"
    original_xml = xml_path.read_bytes()

    def download(_url: str, destination: str) -> bool:
        if downloaded_xml is None:
            return False
        Path(destination).write_text(downloaded_xml, encoding="utf-8")
        return True

    metadata_download.side_effect = download
    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    with (
        patch(
            "ardupilot_methodic_configurator.backend_filesystem_json_with_schema.safe_write",
            side_effect=PermissionError("read-only project"),
        ),
        pytest.raises(VehicleProjectOpenError, match=r"vehicle_components\.json"),
    ):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(firmware_project))

    assert components_path.read_bytes() == original_components
    if downloaded_xml is None:
        assert xml_path.read_bytes() == original_xml
    metadata_download.reset_mock(side_effect=True, return_value=True)
    metadata_download.return_value = False
    offline = LocalFilesystem(str(firmware_project), "ArduCopter", "", False, False)  # noqa: FBT003
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert components_path.read_bytes() == original_components
    if expected_version is not None:
        assert expected_version in xml_path.read_text(encoding="utf-8")
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.6.3"
    assert ("NEW_PARAM" if downloaded_xml is not None else "OLD_PARAM") in offline.doc_dict
    metadata_download.assert_not_called()


def test_offline_development_download_retries_when_controller_connects(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """Keep unknown development provenance separate from the controller version on first open."""
    (firmware_project / "apm.pdef.xml").unlink()
    components_path = firmware_project / "vehicle_components.json"

    def download_development(url: str, destination: str) -> bool:
        if "stable-" in url or "ParameterRepository" in url:
            return False
        Path(destination).write_text(REFRESHED_METADATA.replace("NEW_PARAM", "DEVELOPMENT_PARAM"), encoding="utf-8")
        return True

    metadata_download.side_effect = download_development
    offline = LocalFilesystem(str(firmware_project), "ArduCopter", "", False, False)  # noqa: FBT003
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert "DEVELOPMENT_PARAM" in offline.doc_dict
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.6.3"
    assert "Parameter metadata firmware version" not in saved

    def download_release(url: str, destination: str) -> bool:
        assert "stable-4.6.3/" in url
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.reset_mock(side_effect=True)
    metadata_download.side_effect = download_release
    connected = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert set(connected.doc_dict) == {"NEW_PARAM"}
    assert "Parameter metadata firmware version" not in saved
    metadata_download.assert_called_once()


@pytest.mark.parametrize("tag", ["Rover", "Plane", "Heli", "Copter"])
def test_cached_release_must_match_controller_family(firmware_project: Path, tag: str) -> None:
    """Refresh a foreign release even when both the tag version and project version match."""
    path = firmware_project / "apm.pdef.xml"
    xml = path.read_text(encoding="utf-8")
    path.write_text(f"<!-- Generated from git tag {tag}-4.6.3 on 2026-01-01 -->{xml}", encoding="utf-8")

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download) as fetch:
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003

    refresh = tag in {"Rover", "Plane"}
    assert fetch.call_count == int(refresh)
    assert ("NEW_PARAM" if refresh else "OLD_PARAM") in filesystem.doc_dict


@pytest.mark.parametrize("template", [True, False])
def test_offline_metadata_recovery_respects_templates_and_read_only_projects(firmware_project: Path, template: bool) -> None:
    """Open tagged XML without attempting to write its version to the component file."""
    path = firmware_project / "apm.pdef.xml"
    path.write_text(
        REFRESHED_METADATA.replace("<paramfile>", '<paramfile><firmware git_tag="Copter-4.7.2"/>'), encoding="utf-8"
    )
    components = firmware_project / "vehicle_components.json"
    original = components.read_bytes()
    with (
        patch.object(LocalFilesystem, "_is_template_directory", return_value=template),
        patch.object(LocalFilesystem, "save_vehicle_components_json_data", return_value=(True, "read-only")) as save,
    ):
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "", True, False)  # noqa: FBT003

    save.assert_not_called()
    assert "NEW_PARAM" in filesystem.doc_dict
    assert components.read_bytes() == original


@pytest.mark.parametrize("inferred", [False, True])
def test_offline_open_replaces_foreign_metadata(firmware_project: Path, inferred: bool) -> None:
    """An offline project uses its own family even when another family's release number matches."""
    path = firmware_project / "apm.pdef.xml"
    if inferred:
        path.unlink()
    else:
        path.write_text('<paramfile><firmware git_tag="Plane-4.6.3"/></paramfile>', encoding="utf-8")

    def download(url: str, destination: str) -> bool:
        family = "ArduPlane" if "Plane" in url else "ArduCopter"
        Path(destination).write_text(REFRESHED_METADATA.replace("ArduCopter", family), encoding="utf-8")
        return True

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download) as fetch:
        if inferred:
            LocalFilesystem(str(firmware_project), "ArduPlane", "", False, False)  # noqa: FBT003
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "", False, False)  # noqa: FBT003

    assert fetch.call_count == 1 + int(inferred)
    assert "NEW_PARAM" in filesystem.doc_dict


@pytest.mark.parametrize(
    ("connected_version", "download_succeeds"),
    [
        pytest.param("", True, id="offline"),
        pytest.param("4.6.3", True, id="same-firmware"),
        pytest.param("4.6.3", False, id="same-firmware-with-cached-fallback"),
    ],
)
def test_metadata_refresh_preserves_concurrent_save(
    firmware_project: Path, connected_version: str, download_succeeds: bool
) -> None:
    """
    Preserve an edit saved by another instance while opening a project.

    GIVEN: A project needs to refresh its parameter metadata.
    WHEN: Another instance saves a component edit during the download.
    THEN: Recording metadata or firmware does not overwrite that edit.
    """
    path = firmware_project / "vehicle_components.json"
    edited = json.loads(path.read_text(encoding="utf-8"))
    edited["Configuration template"] = "Saved in another instance"
    xml_path = firmware_project / "apm.pdef.xml"
    if download_succeeds:
        xml_path.unlink()
    else:
        xml_path.write_text(
            xml_path.read_text(encoding="utf-8").replace("<paramfile>", '<paramfile><firmware git_tag="Copter-4.6.2"/>'),
            encoding="utf-8",
        )

    def download(_url: str, destination: str) -> bool:
        path.write_text(json.dumps(edited), encoding="utf-8")
        if download_succeeds:
            Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return download_succeeds

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download) as fetch:
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", connected_version, False, False)  # noqa: FBT003

    assert fetch.called
    assert ("NEW_PARAM" if download_succeeds else "OLD_PARAM") in filesystem.doc_dict
    assert json.loads(path.read_text(encoding="utf-8")) == edited


def test_firmware_upgrade_waits_for_reopen_after_concurrent_save(firmware_project: Path) -> None:
    """
    Keep the parameter files and recorded firmware in sync during startup.

    GIVEN: A Copter 4.6 project is opened with a 4.7 controller.
    WHEN: Another instance saves a component edit during the firmware metadata refresh.
    THEN: The open stops before conversion; retrying preserves the edit and records the source and target versions.
    """
    step = firmware_project / "01_project.param"
    original_params = "ANGLE_MAX,4500\n"
    step.write_text(original_params, encoding="utf-8")
    path = firmware_project / "vehicle_components.json"
    edited = json.loads(path.read_text(encoding="utf-8"))
    edited["Configuration template"] = "Saved in another instance"

    def download(_url: str, destination: str) -> bool:
        path.write_text(json.dumps(edited), encoding="utf-8")
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)
    with (
        patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download) as fetch,
        pytest.raises(VehicleProjectOpenError, match="Vehicle components changed on disk"),
    ):
        opener.open_vehicle_directory(str(firmware_project))

    fetch.assert_called_once()
    assert not filesystem.file_parameters
    assert json.loads(path.read_text(encoding="utf-8")) == edited
    assert step.read_text(encoding="utf-8") == original_params

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url") as fetch:
        opener.open_vehicle_directory(str(firmware_project))
        filesystem.upgrade_project_parameter_files("4.7.2")

    fetch.assert_not_called()
    assert filesystem.get_fc_fw_version_from_vehicle_components_json() == "4.7.2"
    assert _read_pending_parameter_version(firmware_project) == "4.6.3"
    assert json.loads(path.read_text(encoding="utf-8"))["Configuration template"] == edited["Configuration template"]
    assert "ATC_ANGLE_MAX" in ParDict.from_file(str(step))


@pytest.mark.parametrize("development_fallback", [False, True])
def test_refresh_retries_after_another_writer_replaces_tagged_xml(
    firmware_project: Path, metadata_download: MagicMock, development_fallback: bool
) -> None:
    """Keep the legacy version when another writer replaces tagged XML during a failed refresh."""
    components_path = firmware_project / "vehicle_components.json"
    data = json.loads(components_path.read_text(encoding="utf-8"))
    data["Parameter metadata firmware version"] = "4.6.3"
    components_path.write_text(json.dumps(data), encoding="utf-8")
    xml_path = firmware_project / "apm.pdef.xml"
    untagged = xml_path.read_text(encoding="utf-8")
    xml_path.write_text(untagged.replace("<paramfile>", '<paramfile><firmware git_tag="Copter-4.6.3"/>'), encoding="utf-8")

    def replace_during_download(url: str, destination: str) -> bool:
        xml_path.write_text(untagged, encoding="utf-8")
        if development_fallback and "stable-" not in url and "ParameterRepository" not in url:
            Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
            return True
        return False

    metadata_download.side_effect = replace_during_download
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    assert filesystem.parameter_metadata_refresh_failed
    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.7.2"
    assert saved["Parameter metadata firmware version"] == "4.6.3"

    def retry(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.reset_mock()
    metadata_download.side_effect = retry
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    metadata_download.assert_called_once()
    assert "NEW_PARAM" in reopened.doc_dict
    assert "Parameter metadata firmware version" not in json.loads(components_path.read_text(encoding="utf-8"))


RANGEFINDER_47_METADATA = (
    '<paramfile><param name="ArduCopter:NEW_PARAM" humanName="New parameter" documentation="New firmware metadata"/>'
    '<param name="RNGFND1_TYPE" humanName="Rangefinder type" documentation="Type of connected rangefinder"><values>'
    '<value code="0">None</value><value code="20">BenewakeTFmini-Serial</value></values></param></paramfile>'
)


def _save_project_rangefinder(project: Path, protocol: str | None) -> dict:
    """Save a project without a Rangefinder component (None), or with one that uses this sensor name."""
    path = project / "vehicle_components.json"
    data: dict = json.loads(path.read_text(encoding="utf-8"))
    data["Components"].pop("Rangefinder", None)
    if protocol is not None:
        data["Components"]["Rangefinder"] = {
            "Product": {"Manufacturer": "", "Model": ""},
            "FC Connection": {"Type": "SERIAL5", "Protocol": protocol},
        }
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


@pytest.mark.parametrize("download_succeeds", [True, False])
@pytest.mark.parametrize(
    ("saved_protocol", "protocol_in_47"),
    [
        pytest.param(None, "None", id="saved before the component existed"),
        pytest.param("Benewake-Serial", "BenewakeTFmini-Serial", id="sensor renamed in 4.7"),
    ],
)
def test_rangefinder_changes_made_on_load_do_not_stop_a_firmware_upgrade(
    firmware_project: Path, saved_protocol: str | None, protocol_in_47: str, download_succeeds: bool
) -> None:
    """
    Opening a project changes its Rangefinder in memory, which is not an edit by another instance.

    GIVEN: A Copter 4.6 project without a Rangefinder, or with a sensor name that 4.7 renamed
    WHEN: It is opened with a 4.7 controller, upgraded, and opened again
    THEN: It opens, the upgrade completes, and the Rangefinder is saved with the name of the loaded metadata
    AND: The change alone is not an unsaved component edit
    """
    _save_project_rangefinder(firmware_project, saved_protocol)
    step = firmware_project / "01_project.param"
    step.write_text("ANGLE_MAX,4500\n", encoding="utf-8")

    def download(_url: str, destination: str) -> bool:
        if download_succeeds:
            Path(destination).write_text(RANGEFINDER_47_METADATA, encoding="utf-8")
        return download_succeeds

    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)
    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download):
        # The first pass converts the parameter files, the second one confirms that from disk.
        for _ in range(2):
            opener.open_vehicle_directory(str(firmware_project))
            assert not filesystem.vehicle_components_fs.has_unsaved_changes("Components")
            filesystem.upgrade_project_parameter_files("4.7.2")

    assert "ATC_ANGLE_MAX" in ParDict.from_file(str(step))
    assert _read_pending_parameter_version(firmware_project) is None
    saved = json.loads((firmware_project / "vehicle_components.json").read_text(encoding="utf-8"))["Components"]
    assert saved["Flight Controller"]["Firmware"]["Version"] == "4.7.2"
    expected = protocol_in_47 if download_succeeds or saved_protocol is None else saved_protocol
    assert saved["Rangefinder"]["FC Connection"]["Protocol"] == expected


@pytest.mark.parametrize("saved_protocol", [None, "Benewake-Serial"])
def test_concurrent_save_still_stops_the_upgrade_of_a_project_changed_on_load(
    firmware_project: Path, saved_protocol: str | None
) -> None:
    """
    An edit by another instance is still noticed if loading changes the Rangefinder.

    GIVEN: A Copter 4.6 project without a Rangefinder, or with a sensor name that 4.7 renamed
    WHEN: Another instance saves a component edit while the project is opened with a 4.7 controller
    THEN: Opening stops and that edit is not overwritten
    """
    edited = _save_project_rangefinder(firmware_project, saved_protocol)
    edited["Configuration template"] = "Saved in another instance"
    path = firmware_project / "vehicle_components.json"

    def download(_url: str, destination: str) -> bool:
        path.write_text(json.dumps(edited), encoding="utf-8")
        Path(destination).write_text(RANGEFINDER_47_METADATA, encoding="utf-8")
        return True

    opener = VehicleProjectOpener(LocalFilesystem(None, "ArduCopter", "4.7.2", False, False))  # noqa: FBT003
    with (
        patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download),
        pytest.raises(VehicleProjectOpenError, match="Vehicle components changed on disk"),
    ):
        opener.open_vehicle_directory(str(firmware_project))

    assert json.loads(path.read_text(encoding="utf-8")) == edited


def test_cached_xml_release_tag_overrides_stale_json_version(firmware_project: Path, metadata_download: MagicMock) -> None:
    """Reuse tagged XML matching the controller even if the recorded XML version is older."""
    xml_path = firmware_project / "apm.pdef.xml"
    tagged_xml = REFRESHED_METADATA.replace("<paramfile>", '<paramfile><firmware git_tag="Copter-4.7.2"/>')
    xml_path.write_text(tagged_xml, encoding="utf-8")
    components_path = firmware_project / "vehicle_components.json"
    data = json.loads(components_path.read_text(encoding="utf-8"))
    data["Parameter metadata firmware version"] = "4.6.3"
    components_path.write_text(json.dumps(data), encoding="utf-8")

    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    saved = json.loads(components_path.read_text(encoding="utf-8"))
    assert "Parameter metadata firmware version" not in saved
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.7.2"
    assert saved["Parameter files firmware version"] == "4.6.3"
    assert set(filesystem.doc_dict) == {"NEW_PARAM"}
    assert xml_path.read_text(encoding="utf-8") == tagged_xml
    metadata_download.assert_not_called()


@pytest.mark.parametrize("fc_version", ["", "4.6.3"])
def test_matching_or_offline_project_keeps_its_metadata_and_component_json(
    firmware_project: Path, metadata_download: MagicMock, fc_version: str
) -> None:
    """
    Reuse project metadata when firmware matches or there is no connected FC version.

    GIVEN: A project whose firmware matches the FC, or an offline session
    WHEN: The project is opened
    THEN: Its XML and component JSON remain unchanged and no download is attempted
    """
    metadata_bytes = (firmware_project / "apm.pdef.xml").read_bytes()
    component_bytes = (firmware_project / "vehicle_components.json").read_bytes()

    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", fc_version, False, False)  # noqa: FBT003

    assert "OLD_PARAM" in filesystem.doc_dict
    assert (firmware_project / "apm.pdef.xml").read_bytes() == metadata_bytes
    assert (firmware_project / "vehicle_components.json").read_bytes() == component_bytes
    metadata_download.assert_not_called()


@pytest.mark.parametrize(
    "release_xml",
    [
        pytest.param(None, id="empty-response"),
        pytest.param("<paramfile>", id="malformed"),
        pytest.param("<paramfile/>", id="empty"),
        pytest.param(
            REFRESHED_METADATA.replace("<paramfile>", '<paramfile><firmware git_tag="Plane-4.6.3"/>'), id="wrong-family"
        ),
        pytest.param(REFRESHED_METADATA.replace("NEW_PARAM", "FSTRATE_ENABLE"), id="incompatible"),
    ],
)
def test_matching_project_downloads_snapshot_when_release_metadata_is_unusable(
    firmware_project: Path, monkeypatch: pytest.MonkeyPatch, release_xml: str | None
) -> None:
    """
    Open a project with a valid snapshot when the exact release cannot be used.

    GIVEN: A connected controller, no cached definitions, and a usable snapshot.
    WHEN: Opening the project cannot download or validate the exact release XML.
    THEN: The project opens with the snapshot definitions and caches them with the snapshot version.
    """
    xml_path = firmware_project / "apm.pdef.xml"
    xml_path.unlink()
    monkeypatch.chdir(firmware_project)
    requests: list[Request] = []
    release_url = "https://autotest.ardupilot.org/Parameters/versioned/Copter/stable-4.6.3/apm.pdef.xml"
    snapshot_xml = REFRESHED_METADATA + "\n<!-- Parameter metadata for the ArduCopter 4.6 firmware series -->\n"

    def respond(request: Request) -> Response:
        requests.append(request)
        url = str(request.url)
        if url == release_url:
            return Response(200, text=release_xml or "")
        if "/Copter-4.6/apm.pdef.xml" not in url:
            return Response(200, content=b"")
        content = snapshot_xml.encode()
        requested_range = request.headers.get("Range")
        if requested_range:
            start = int(requested_range.removeprefix("bytes=").removesuffix("-"))
            return Response(
                206, headers={"Content-Range": f"bytes {start}-{len(content) - 1}/{len(content)}"}, content=content[start:]
            )
        return Response(200, content=content)

    with (
        Client(transport=MockTransport(respond)) as client,
        patch("ardupilot_methodic_configurator.backend_internet.httpx2_stream", client.stream),
    ):
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003

    assert set(filesystem.doc_dict) == {"NEW_PARAM"}
    assert not filesystem.parameter_metadata_refresh_failed
    assert xml_path.read_text(encoding="utf-8").startswith(snapshot_xml)
    saved = json.loads((firmware_project / "vehicle_components.json").read_text(encoding="utf-8"))
    assert "Parameter metadata firmware version" not in saved
    assert "<!-- AMC parameter metadata: Copter 4.6 -->" in xml_path.read_text(encoding="utf-8")
    assert len(requests) == 2
    assert str(requests[0].url) == release_url
    assert "/Copter-4.6/apm.pdef.xml" in str(requests[1].url)
    assert "Range" not in requests[1].headers


def test_new_blank_project_does_not_inherit_template_firmware_version(firmware_project: Path) -> None:
    """Without a connected FC, a blanked template must not retain its old firmware identity."""
    filesystem = LocalFilesystem(None, "ArduCopter", "", False, False)  # noqa: FBT003
    filesystem.re_init(str(firmware_project), "ArduCopter", blank_component_data=True)
    assert filesystem.fw_version == ""


def test_startup_upgrades_parameters_in_new_project_from_older_template(
    firmware_project: Path, metadata_download: MagicMock, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """
    Save converted parameters when creating a project from an older template.

    GIVEN: A 4.6 template containing legacy parameter names and a connected 4.7 controller
    WHEN: Startup creates a new project from the template
    THEN: The new project's step file contains the converted names and values
    """
    template_params = firmware_project / "01_project.param"
    template_params.write_text("ATC_ACCEL_P_MAX,1000\nPSC_ACCZ_I,2\nANGLE_MAX,4500\nLAND_SPEED,50\n", encoding="utf-8")
    filesystem = LocalFilesystem(None, "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    controller = MagicMock(fc_parameters={"ATC_ANGLE_MAX": 45.0})
    controller.info.vehicle_type = "ArduCopter"
    controller.info.flight_sw_version = "4.7.2"
    manager = VehicleProjectManager(filesystem, controller)

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = download
    args = Namespace(bin_log="")
    state = app.ApplicationState(args)
    state.flight_controller = controller
    state.local_filesystem = filesystem
    state.vehicle_project_manager = manager

    def create_project(_state: app.ApplicationState) -> None:
        vehicles = tmp_path_factory.mktemp("vehicles")
        manager.create_new_vehicle_from_template(
            str(firmware_project), str(vehicles), "NewVehicle", NewVehicleProjectSettings()
        )

    with ExitStack() as stack:
        for patcher in (
            patch.object(manager, "store_recently_used_template_dirs"),
            patch.object(manager, "store_recently_used_vehicle_dir"),
            patch.object(app, "_run_validation_command", return_value=False),
            patch.object(app, "create_argument_parser", return_value=MagicMock(parse_args=MagicMock(return_value=args))),
            patch.object(app, "_validate_command_line_args"),
            patch.object(app, "ApplicationState", return_value=state),
            patch.object(app, "register_plugins"),
            patch.object(app.FreeDesktop, "create_desktop_icon_if_needed"),
            patch.object(app, "setup_logging"),
            patch.object(app.ProgramSettings, "migrate_settings_to_latest_version"),
            patch.object(app.ProgramSettings, "get_setting", return_value=False),
            patch.object(app, "check_updates", return_value=False),
            patch.object(app.PopupWindow, "should_display", return_value=False),
            patch.object(app, "initialize_flight_controller"),
            patch.object(app, "initialize_filesystem"),
            patch.object(app, "vehicle_directory_selection", side_effect=create_project),
            patch.object(app.plugin_factory, "validate_configuration_steps"),
            patch.object(app, "run_initial_component_editor"),
            patch.object(app, "backup_fc_parameters"),
            patch.object(app, "parameter_editor_and_uploader"),
        ):
            stack.enter_context(patcher)

        with pytest.raises(SystemExit) as exit_info:
            app.main()

    assert exit_info.value.code == 0
    saved_params = ParDict.from_file(str(Path(filesystem.vehicle_dir) / template_params.name))
    assert {name: par.value for name, par in saved_params.items()} == pytest.approx(
        {"ATC_ACC_P_MAX": 10.0, "PSC_D_ACC_I": 0.2, "ATC_ANGLE_MAX": 45.0, "LAND_SPD_MS": 0.5}
    )
    assert _read_pending_parameter_version(Path(filesystem.vehicle_dir)) == "4.6.3"


@pytest.mark.parametrize("has_firmware_block", [False, True], ids=["missing-firmware", "empty-version"])
def test_first_connected_open_establishes_metadata_version_for_offline_project(
    firmware_project: Path, metadata_download: MagicMock, has_firmware_block: bool
) -> None:
    """
    Refresh unversioned metadata when the first controller is connected.

    GIVEN: An offline project with cached template XML and no recorded firmware version
    WHEN: It is opened with a controller, then reopened with the same firmware
    THEN: The cached metadata is replaced and the new version is recorded and reused
    """
    components_path = firmware_project / "vehicle_components.json"
    components = json.loads(components_path.read_text(encoding="utf-8"))
    flight_controller = components["Components"]["Flight Controller"]
    if has_firmware_block:
        flight_controller["Firmware"]["Version"] = ""
    else:
        del flight_controller["Firmware"]
    components_path.write_text(json.dumps(components), encoding="utf-8")

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = download
    opened = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    assert "NEW_PARAM" in opened.doc_dict
    assert "OLD_PARAM" not in reopened.doc_dict
    assert reopened.get_fc_fw_version_from_vehicle_components_json() == "4.7.2"
    assert reopened.get_fc_fw_type_from_vehicle_components_json() == "ArduCopter"
    assert metadata_download.call_count == 1


def test_incompatible_fallback_does_not_advance_cached_46_firmware(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """
    Reject development metadata before publishing it for a 4.6 controller.

    GIVEN: Neither the exact release nor its snapshot can be downloaded
    WHEN: Refresh falls back to development metadata containing FSTRATE_ENABLE
    THEN: The cached XML and its recorded version are preserved for a later retry
    """
    original_xml = (firmware_project / "apm.pdef.xml").read_bytes()

    def download_fallback(url: str, destination: str) -> bool:
        if "/versioned/" in url or "ParameterRepository" in url:
            return False
        Path(destination).write_text(REFRESHED_METADATA.replace("NEW_PARAM", "FSTRATE_ENABLE"), encoding="utf-8")
        return True

    metadata_download.side_effect = download_fallback
    filesystem = LocalFilesystem(None, "ArduCopter", "4.6.4", False, False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)
    assert opener.open_vehicle_directory(str(firmware_project)) == str(firmware_project)

    assert "OLD_PARAM" in filesystem.doc_dict
    saved = json.loads((firmware_project / "vehicle_components.json").read_text(encoding="utf-8"))
    assert saved["Components"]["Flight Controller"]["Firmware"]["Version"] == "4.6.4"
    assert saved["Parameter metadata firmware version"] == "4.6.3"
    assert (firmware_project / "apm.pdef.xml").read_bytes() == original_xml


def test_project_without_xml_downloads_metadata_instead_of_using_working_directory(
    firmware_project: Path, metadata_download: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Fetch project metadata when the local cache is missing.

    GIVEN: The recorded firmware matches the controller but the project XML was removed
    WHEN: The user opens the project from a directory containing unrelated XML
    THEN: The editor loads the requested firmware's metadata from a fresh download
    """
    xml_path = firmware_project / "apm.pdef.xml"
    xml_path.unlink()
    other_project = firmware_project / "other_project"
    other_project.mkdir()
    (other_project / "apm.pdef.xml").write_text('<paramfile><param name="WRONG_CWD_PARAM"/></paramfile>', encoding="utf-8")
    monkeypatch.chdir(other_project)

    def download(_url: str, destination: str) -> bool:
        assert not xml_path.exists()
        Path(destination).write_text(REFRESHED_METADATA, encoding="utf-8")
        return True

    metadata_download.side_effect = download
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003

    assert "NEW_PARAM" in filesystem.doc_dict
    assert "WRONG_CWD_PARAM" not in filesystem.doc_dict
    assert metadata_download.call_count == 1


def test_firmware_suffix_does_not_cause_repeated_metadata_refresh(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """A version with a release suffix fetches the right metadata only once."""
    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2 official", False, False)  # noqa: FBT003
    assert "NEW_PARAM" in filesystem.doc_dict
    assert "/stable-4.7.2/" in metadata_download.call_args.args[0]
    reopened = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2 official", False, False)  # noqa: FBT003
    assert "NEW_PARAM" in reopened.doc_dict
    assert metadata_download.call_count == 1


def test_refreshed_metadata_records_the_vehicle_type_used_for_loading(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """Component identity remains aligned with the type used to load new metadata."""

    def download(_url: str, destination: str) -> bool:
        Path(destination).write_text(REFRESHED_METADATA.replace("ArduCopter:", "Helicopter:"), encoding="utf-8")
        return True

    metadata_download.side_effect = download
    filesystem = LocalFilesystem(str(firmware_project), "Heli", "4.7.2", False, False)  # noqa: FBT003
    assert "NEW_PARAM" in filesystem.doc_dict
    components = json.loads((firmware_project / "vehicle_components.json").read_text(encoding="utf-8"))
    assert components["Components"]["Flight Controller"]["Firmware"]["Type"] == "Heli"


def test_reading_template_metadata_does_not_change_its_recorded_firmware(
    firmware_project: Path, metadata_download: MagicMock
) -> None:
    """
    Protect template component files when loading metadata for a connected FC.

    GIVEN: A template loaded for reading with template editing disabled
    WHEN: The template is inspected while different FC firmware is connected
    THEN: Its cached XML loads without changing template files or downloading replacement metadata
    """
    components = firmware_project / "vehicle_components.json"
    original = components.read_bytes()
    original_xml = (firmware_project / "apm.pdef.xml").read_bytes()
    with patch(
        "ardupilot_methodic_configurator.backend_filesystem_program_settings.ProgramSettings.get_templates_base_dir",
        return_value=str(firmware_project),
    ):
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.7.2", False, False)  # noqa: FBT003

    assert "OLD_PARAM" in filesystem.doc_dict
    assert components.read_bytes() == original
    assert (firmware_project / "apm.pdef.xml").read_bytes() == original_xml
    metadata_download.assert_not_called()


def _run_git_in_test_project(project: Path, *arguments: str) -> str:
    """Run Git in an isolated test repository without invoking configured commands."""
    git_executable = which("git")
    if git_executable is None:
        pytest.skip("Git is unavailable")
    return run(  # noqa: S603
        [git_executable, "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os_devnull}", "-C", str(project), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture(name="external_git_project")
def fixture_external_git_project(tmp_path: Path) -> Path:
    """Provide tracked project files outside the installation, in a repository subdirectory."""
    project = tmp_path / "external-project"
    steps = project / "steps"
    steps.mkdir(parents=True)
    (steps / "old.param").write_text("PARAM,1\n", encoding="utf-8")
    (steps / "old.pdef.xml").write_text("<parameters />", encoding="utf-8")
    _run_git_in_test_project(project, "init", "--quiet")
    _run_git_in_test_project(project, "add", "--", "steps/old.param", "steps/old.pdef.xml")
    return project


@pytest.mark.parametrize("editing_templates", [False, True])
def test_external_git_project_renames_tracked_parameters_and_documentation(
    external_git_project: Path, editing_templates: bool
) -> None:
    """Opening a tracked external project stages both renames regardless of template-editing mode."""
    filesystem = LocalFilesystem(
        str(external_git_project / "steps"),
        "ArduCopter",
        "4.3.0",
        allow_editing_template_files=editing_templates,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.configuration_steps = {"new.param": {"old_filenames": ["old.param"]}}

    filesystem.rename_parameter_files()

    assert (external_git_project / "steps/new.param").read_text(encoding="utf-8") == "PARAM,1\n"
    assert (external_git_project / "steps/new.pdef.xml").read_text(encoding="utf-8") == "<parameters />"
    assert _run_git_in_test_project(external_git_project, "ls-files").splitlines() == [
        "steps/new.param",
        "steps/new.pdef.xml",
    ]


def test_external_git_project_with_locked_index_still_renames_files(
    external_git_project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An index lock leaves the index untouched while the project and its documentation migrate."""
    filesystem = LocalFilesystem(
        str(external_git_project / "steps"),
        "ArduCopter",
        "4.3.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.configuration_steps = {"new.param": {"old_filenames": ["old.param"]}}
    (external_git_project / ".git/index.lock").write_text("", encoding="utf-8")

    filesystem.rename_parameter_files()

    assert (external_git_project / "steps/new.param").read_text(encoding="utf-8") == "PARAM,1\n"
    assert (external_git_project / "steps/new.pdef.xml").exists()
    assert _run_git_in_test_project(external_git_project, "ls-files").splitlines() == [
        "steps/old.param",
        "steps/old.pdef.xml",
    ]
    assert "falling back to filesystem rename" in caplog.text


@pytest.mark.parametrize("tracked", [False, True])
def test_external_git_project_rename_does_not_execute_fsmonitor_or_hooks(external_git_project: Path, tracked: bool) -> None:
    """Project Git configuration cannot invoke fsmonitor or index hooks during tracked or untracked renames."""
    monitor = external_git_project / "fsmonitor-hook.sh"
    monitor.write_text("#!/bin/sh\nprintf 'ran' > fsmonitor-called\nprintf 'token\\000'\n", encoding="utf-8")
    monitor.chmod(0o755)
    hooks = external_git_project / "hooks"
    hooks.mkdir()
    index_hook = hooks / "post-index-change"
    index_hook.write_text("#!/bin/sh\nprintf 'ran' > index-hook-called\n", encoding="utf-8")
    index_hook.chmod(0o755)
    _run_git_in_test_project(external_git_project, "config", "core.fsmonitor", monitor.as_posix())
    _run_git_in_test_project(external_git_project, "config", "core.hooksPath", hooks.as_posix())
    if not tracked:
        _run_git_in_test_project(external_git_project, "rm", "--cached", "--", "steps/old.param", "steps/old.pdef.xml")

    # Prove that both harmless marker scripts work before checking their suppression.
    _run_git_in_test_project(
        external_git_project,
        "-c",
        f"core.fsmonitor={monitor.as_posix()}",
        "-c",
        f"core.hooksPath={hooks.as_posix()}",
        "update-index",
        "--force-write-index",
    )
    monitor_marker = external_git_project / "fsmonitor-called"
    hook_marker = external_git_project / "index-hook-called"
    assert monitor_marker.exists()
    assert hook_marker.exists()
    monitor_marker.unlink()
    hook_marker.unlink()
    filesystem = LocalFilesystem(
        str(external_git_project / "steps"),
        "ArduCopter",
        "4.3.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.configuration_steps = {"new.param": {"old_filenames": ["old.param"]}}

    filesystem.rename_parameter_files()

    assert (external_git_project / "steps/new.param").read_text(encoding="utf-8") == "PARAM,1\n"
    assert (external_git_project / "steps/new.pdef.xml").exists()
    assert not monitor_marker.exists()
    assert not hook_marker.exists()
    expected_paths = ["steps/new.param", "steps/new.pdef.xml"] if tracked else []
    assert _run_git_in_test_project(external_git_project, "ls-files").splitlines() == expected_paths


@pytest.mark.parametrize(
    ("version", "expected_source"),
    [
        ("4.6.3", "https://autotest.ardupilot.org/Parameters/versioned/Plane/stable-4.6.3/apm.pdef.xml"),
        ("4.7.0", "https://autotest.ardupilot.org/Parameters/versioned/Plane/stable-4.7.0/apm.pdef.xml"),
        ("4.7.1", "https://autotest.ardupilot.org/Parameters/versioned/Plane/stable-4.7.1/apm.pdef.xml"),
        ("4.7.2", "https://firmware.ardupilot.org/Plane/stable-4.7.2/__METADATA__/apm.pdef.xml"),
    ],
)
def test_standalone_metadata_uses_connected_firmware_and_normalizes_reboot_field(version: str, expected_source: str) -> None:
    """
    A standalone editor downloads and normalizes metadata for its connected firmware.

    GIVEN: A connected flight controller running a historical or current release
    WHEN: Its parameter documentation is loaded
    THEN: The correct upstream URL is downloaded and reboot metadata is normalized
    """
    filesystem = LocalFilesystem(None, "ArduPlane", version, False, False)  # noqa: FBT003
    metadata = {
        "ROLL_P": {
            "humanName": "Roll P",
            "documentation": [],
            "fields": {"RebootRequired": "True"},
            "values": {},
        }
    }
    with (
        patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", return_value=True) as download,
        patch("ardupilot_methodic_configurator.backend_filesystem.parse_parameter_metadata", return_value=metadata) as parse,
    ):
        source = filesystem.load_parameter_metadata_for_flight_controller("ArduPlane", version)

    assert source == expected_source
    assert download.call_args.args[0] == source
    assert parse.call_args.args[0] == ""
    assert parse.call_args.args[3] == "ArduPlane"
    assert filesystem.doc_dict["ROLL_P"]["RebootRequired"] is True


@pytest.mark.parametrize("vehicle_type", ["AntennaTracker", "AP_Periph", "Blimp", "SITL"])
@pytest.mark.parametrize("version", ["4.7.1", "4.7.2"])
def test_project_and_log_metadata_allow_optional_fallbacks(tmp_path: Path, vehicle_type: str, version: str) -> None:
    """
    Load cached vehicle metadata through both project and log-analysis consumers.

    GIVEN: A vehicle with matching cached metadata whose snapshot fallback was previously rejected
    WHEN: Project loading and log analysis read its cached parameter documentation
    THEN: Both paths parse the metadata without a fallback construction error
    """
    (tmp_path / "apm.pdef.xml").write_text(
        '<paramfile><param name="TEST_PARAM" humanName="Test" documentation="Test metadata">'
        '<field name="RebootRequired">True</field></param></paramfile>',
        encoding="utf-8",
    )
    (tmp_path / "vehicle_components.json").write_text(
        json.dumps({"Components": {"Flight Controller": {"Firmware": {"Type": vehicle_type, "Version": version}}}}),
        encoding="utf-8",
    )
    (tmp_path / "01_setup.param").write_text("TEST_PARAM,1\n", encoding="utf-8")
    filesystem = LocalFilesystem(
        str(tmp_path),
        vehicle_type,
        version,
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
    )
    log_metadata = load_apm_pdef(str(tmp_path), vehicle_type, version)

    assert filesystem.doc_dict["TEST_PARAM"]["RebootRequired"] is True
    assert log_metadata is not None
    assert log_metadata["TEST_PARAM"]["humanName"] == "Test"


@pytest.mark.parametrize(
    ("vehicle_type", "firmware_directory", "fallback_directory"),
    [
        ("AntennaTracker", "AntennaTracker", "Tracker-4.7"),
        ("AP_Periph", "AP_Periph", "AP_Periph-4.7"),
        ("Blimp", "Blimp", "Blimp-4.7"),
        ("SITL", "SITL", None),
    ],
)
def test_log_metadata_recovers_after_primary_download_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    vehicle_type: str,
    firmware_directory: str,
    fallback_directory: str | None,
) -> None:
    """
    Try supported snapshots or development metadata after a failed release download.

    GIVEN: A vehicle whose exact-release metadata cannot be downloaded
    WHEN: Log analysis requests its parameter documentation
    THEN: It loads the correct snapshot, or skips directly to development metadata for SITL
    """
    monkeypatch.chdir(tmp_path)
    requested_urls: list[str] = []

    def download_metadata(url: str, destination: str) -> bool:
        requested_urls.append(url)
        if len(requested_urls) == 1:
            return False
        Path(destination).write_text('<paramfile><param name="TEST_PARAM" humanName="Test"/></paramfile>', encoding="utf-8")
        return True

    with patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url", side_effect=download_metadata):
        metadata = load_apm_pdef(str(tmp_path), vehicle_type, "4.7.2")

    expected_fallback = (
        f"https://raw.githubusercontent.com/ArduPilot/ParameterRepository/refs/heads/main/{fallback_directory}/apm.pdef.xml"
        if fallback_directory is not None
        else f"https://autotest.ardupilot.org/Parameters/{vehicle_type}/apm.pdef.xml"
    )
    assert requested_urls == [
        f"https://firmware.ardupilot.org/{firmware_directory}/stable-4.7.2/__METADATA__/apm.pdef.xml",
        expected_fallback,
    ]
    assert metadata is not None
    assert metadata["TEST_PARAM"]["humanName"] == "Test"


def test_fc_metadata_fetch_ignores_unrelated_xml_in_current_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cached XML from another vehicle must not replace the connected FC metadata."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "apm.pdef.xml").write_text("<stale/>", encoding="utf-8")

    def download_metadata(_url: str, destination: str) -> bool:
        Path(destination).write_text(
            '<parameters><param name="ArduPlane:ROLL_P" humanName="Roll P" documentation="">'
            '<field name="RebootRequired">True</field></param></parameters>',
            encoding="utf-8",
        )
        return True

    with patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", side_effect=download_metadata):
        filesystem = LocalFilesystem.for_external_parameter_file(str(tmp_path), "ArduPlane", "4.6.3", ParDict())

    assert filesystem.doc_dict["ROLL_P"]["RebootRequired"] is True


def test_standalone_metadata_rejects_generic_fallback() -> None:
    """A failed exact-version download must stop before upload metadata is created."""
    with (
        patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", return_value=False) as download,
        pytest.raises(ValueError, match=r"stable-4\.6\.3/apm\.pdef\.xml"),
    ):
        LocalFilesystem.for_external_parameter_file(".", "ArduPlane", "4.6.3", ParDict())

    download.assert_called_once()


def test_vehicle_configuration_file_size_distinguishes_missing_empty_and_ready_files(tmp_path: Path) -> None:
    """The filesystem reports enough state to validate upload candidates without direct Path access."""
    filesystem = LocalFilesystem(
        str(tmp_path),
        "ArduCopter",
        "4.3.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    empty_file = tmp_path / "empty.lua"
    empty_file.touch()
    ready_file = tmp_path / "ready.lua"
    ready_file.write_bytes(b"return true")
    directory = tmp_path / "directory"
    directory.mkdir()

    assert filesystem.vehicle_configuration_file_size("missing.lua") is None
    assert filesystem.vehicle_configuration_file_size("empty.lua") == 0
    assert filesystem.vehicle_configuration_file_size("ready.lua") == len(b"return true")
    assert filesystem.vehicle_configuration_file_size("directory") is None


def test_re_init_reuses_metadata_for_the_same_vehicle_firmware(firmware_project: Path) -> None:
    """
    Reuse the parsed metadata when reopening the same project.

    GIVEN: A project with cached XML for the connected controller
    WHEN: The user opens the project twice
    THEN: Both opens use the metadata parsed on the first open
    """
    with patch(
        "ardupilot_methodic_configurator.backend_filesystem_parameter_metadata.create_doc_dict", wraps=create_doc_dict
    ) as parse:
        filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003
        filesystem.re_init(str(firmware_project), "ArduCopter")

    parse.assert_called_once()
    assert "OLD_PARAM" in filesystem.doc_dict


def test_metadata_cache_is_scoped_to_project_xml_directory(firmware_project: Path) -> None:
    """
    Load the selected project's own cached XML.

    GIVEN: Two projects record the same firmware version and ship different metadata
    WHEN: The user switches from one project to the other
    THEN: Each project displays its own parameter documentation
    """
    second = firmware_project / "second"
    second.mkdir()
    for filename in ("vehicle_components.json", "01_project.param"):
        (second / filename).write_bytes((firmware_project / filename).read_bytes())
    (second / "apm.pdef.xml").write_text(REFRESHED_METADATA, encoding="utf-8")

    filesystem = LocalFilesystem(str(firmware_project), "ArduCopter", "4.6.3", False, False)  # noqa: FBT003
    assert "OLD_PARAM" in filesystem.doc_dict
    filesystem.re_init(str(second), "ArduCopter")
    assert set(filesystem.doc_dict) == {"NEW_PARAM"}


class TestLocalFilesystem(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """LocalFilesystem test class."""

    def test_read_params_from_files(self) -> None:
        """Test reading parameters from files with proper filtering."""
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        with (
            patch(
                "ardupilot_methodic_configurator.backend_filesystem.os_listdir",
                return_value=["02_test.param", "00_default.param", "01_ignore_readonly.param"],
            ),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir", return_value=True),
            patch(
                "ardupilot_methodic_configurator.backend_filesystem.ParDict.load_param_file_into_dict",
                return_value=ParDict({"PARAM1": Par(1.0)}),
            ),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join", side_effect=os_path.join),
        ):
            result = filesystem.read_params_from_files()
            assert len(result) == 1
            assert "02_test.param" in result
            # Compare ParDict object - check it has the expected parameter
            assert isinstance(result["02_test.param"], ParDict)
            assert "PARAM1" in result["02_test.param"]
            assert result["02_test.param"]["PARAM1"].value == 1.0

    def test_str_to_bool(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        assert lfs.str_to_bool("true")
        assert lfs.str_to_bool("yes")
        assert lfs.str_to_bool("1")
        assert not lfs.str_to_bool("false")
        assert not lfs.str_to_bool("no")
        assert not lfs.str_to_bool("0")
        assert lfs.str_to_bool("maybe") is None

    def test_re_init(self) -> None:
        """Test reinitializing the filesystem with new parameters."""
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        with (
            patch.object(filesystem, "load_vehicle_components_json_data", return_value={"Components": {}}),
            patch.object(filesystem, "get_fc_fw_version_from_vehicle_components_json", return_value="4.3.0"),
            patch.object(filesystem, "get_fc_fw_type_from_vehicle_components_json", return_value="ArduCopter"),
            patch.object(filesystem, "rename_parameter_files"),
            patch.object(filesystem, "read_params_from_files", return_value={}),
        ):
            filesystem.re_init(mock_vehicle_dir, "ArduCopter")
            assert filesystem.vehicle_dir == mock_vehicle_dir
            assert filesystem.vehicle_type == "ArduCopter"

    def test_re_init_refreshes_auto_detected_firmware_version_for_each_project(self) -> None:
        """Opening another project refreshes a firmware version that was auto-detected."""
        filesystem = LocalFilesystem(
            None,
            "",
            "",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        with (
            patch.object(filesystem, "load_vehicle_components_json_data", return_value={"Components": {}}),
            patch.object(filesystem, "get_fc_fw_version_from_vehicle_components_json", side_effect=["4.7.0", "4.6.3"]),
            patch.object(filesystem, "get_fc_fw_type_from_vehicle_components_json", return_value="ArduCopter"),
            patch.object(filesystem, "rename_parameter_files"),
            patch.object(filesystem, "read_params_from_files", return_value={}),
        ):
            filesystem.re_init("/projects/4.7", "")
            filesystem.re_init("/projects/4.6", "")

        assert filesystem.fw_version == "4.6.3"

    def test_vehicle_configuration_files_exist(self) -> None:
        """Test checking if vehicle configuration files exist."""
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        # Create mock file objects with name attribute
        mock_file1 = MagicMock()
        mock_file1.name = "vehicle_components.json"
        mock_file1.is_file.return_value = True
        mock_file2 = MagicMock()
        mock_file2.name = "02_test.param"
        mock_file2.is_file.return_value = True

        mock_path = MagicMock()
        mock_path.exists.return_value = True
        mock_path.is_dir.return_value = True
        mock_path.iterdir.return_value = [mock_file1, mock_file2]

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.Path", return_value=mock_path),
            patch("ardupilot_methodic_configurator.backend_filesystem.platform_system", return_value="Linux"),
        ):
            assert filesystem.vehicle_configuration_files_exist(mock_vehicle_dir)

        # Test with invalid files
        mock_invalid_file = MagicMock()
        mock_invalid_file.name = "invalid.txt"
        mock_invalid_file.is_file.return_value = True

        mock_path_invalid = MagicMock()
        mock_path_invalid.exists.return_value = True
        mock_path_invalid.is_dir.return_value = True
        mock_path_invalid.iterdir.return_value = [mock_invalid_file]

        with patch("ardupilot_methodic_configurator.backend_filesystem.Path", return_value=mock_path_invalid):
            assert not filesystem.vehicle_configuration_files_exist(mock_vehicle_dir)

    def test_remove_created_files_and_vehicle_dir_not_exists(self) -> None:
        """
        Remove created files and vehicle directory if they exist.

        GIVEN: A LocalFilesystem whose vehicle directory does not exist
        WHEN: remove_created_files_and_vehicle_dir is called
        THEN: It should return a localized error message indicating the directory is missing.
        """
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists", return_value=False) as mock_exists,
            patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir") as mock_listdir,
        ):
            ret = filesystem.remove_created_files_and_vehicle_dir()
            # Should return a non-empty error message mentioning the removed vehicle directory
            assert isinstance(ret, str)
            assert "Vehicle directory to remove does not exist" in ret
            # listdir must not have been called when directory doesn't exist
            assert not mock_listdir.called
            mock_exists.assert_called()

    def test_remove_created_files_and_vehicle_dir_success(self) -> None:
        """
        Test removing created files and vehicle directory with success.

        GIVEN: A LocalFilesystem with files, a dir and a symlink in the vehicle directory
        WHEN: remove_created_files_and_vehicle_dir is called
        THEN: It should remove files/dirs/links and return an empty string on success.
        """
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        items = ["file1", "dir1", "link1"]

        real_join = os_path.join

        def join_side_effect(a, b) -> str:
            return real_join(a, b)

        def islink_side_effect(p) -> bool:
            return p.endswith("link1")

        def isdir_side_effect(p) -> bool:
            return p.endswith("dir1")

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists", return_value=True),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir", return_value=items),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join", side_effect=join_side_effect),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.islink", side_effect=islink_side_effect),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir", side_effect=isdir_side_effect),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_remove") as mock_remove,
            patch("ardupilot_methodic_configurator.backend_filesystem.shutil_rmtree") as mock_rmtree,
            patch("ardupilot_methodic_configurator.backend_filesystem.os_rmdir") as mock_rmdir,
        ):
            ret = filesystem.remove_created_files_and_vehicle_dir()
            assert ret == ""
            # file1 and link1 should trigger os_remove twice
            assert mock_remove.call_count == 2
            # dir1 should trigger shutil.rmtree
            mock_rmtree.assert_called_once()
            # vehicle directory removal attempted
            mock_rmdir.assert_called_once_with(mock_vehicle_dir)

    def test_remove_created_files_and_vehicle_dir_with_errors(self) -> None:
        """
        Test removing created files and vehicle directory with errors.

        GIVEN: A LocalFilesystem where removal operations raise OSError
        WHEN: remove_created_files_and_vehicle_dir is called
        THEN: It should collect error messages and return a combined error string.
        """
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        items = ["file_err"]

        real_join = os_path.join

        def join_side_effect(a, b) -> str:
            return real_join(a, b)

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists", return_value=True),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir", return_value=items),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join", side_effect=join_side_effect),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.islink", return_value=False),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir", return_value=False),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_remove", side_effect=OSError("perm denied")),
            patch("ardupilot_methodic_configurator.backend_filesystem.os_rmdir", side_effect=OSError("dir remove failed")),
            patch("ardupilot_methodic_configurator.backend_filesystem.logging_exception"),
            patch("ardupilot_methodic_configurator.backend_filesystem.logging_error"),
        ):
            ret = filesystem.remove_created_files_and_vehicle_dir()
            assert isinstance(ret, str)
            # Should indicate there was an error removing created files
            assert "Error removing created files" in ret
            # Both error messages should be present (joined by "; ")
            assert "perm denied" in ret
            assert "dir remove failed" in ret

    def test_rename_parameter_files(self) -> None:
        """Project parameter renames preserve Git history when available."""
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=True,
            save_component_to_system_templates=False,
        )
        filesystem.configuration_steps = {"new_file.param": {"old_filenames": ["old_file.param"]}}

        with (
            patch.object(filesystem, "vehicle_configuration_file_exists") as mock_exists,
            patch("ardupilot_methodic_configurator.backend_filesystem._rename_file_preserving_git_history") as mock_rename,
            patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join", side_effect=os_path.join),
        ):
            mock_exists.side_effect = lambda x: x == "old_file.param"
            filesystem.rename_parameter_files()
            expected_old = Path(os_path.join("/mock/dir", "old_file.param"))
            expected_new = Path(os_path.join("/mock/dir", "new_file.param"))
            mock_rename.assert_called_once_with(expected_old, expected_new)

    def test_git_mv_failure_logs_and_falls_back_to_filesystem_rename(self) -> None:
        """A locked Git index must not prevent the file rename from completing."""
        source = Path("old_file.param")
        destination = Path("new_file.param")
        git_error = CalledProcessError(1, ["git", "mv"])

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.shutil_which", return_value="git"),
            patch("ardupilot_methodic_configurator.backend_filesystem.run", side_effect=[None, git_error]) as mock_run,
            patch("ardupilot_methodic_configurator.backend_filesystem.os_rename") as mock_rename,
            patch("ardupilot_methodic_configurator.backend_filesystem.logging_warning") as mock_warning,
        ):
            _rename_file_preserving_git_history(source, destination)

        mock_rename.assert_called_once_with(str(source), str(destination))
        mock_warning.assert_called_once()
        assert mock_run.call_count == 2
        for git_call in mock_run.call_args_list:
            command = git_call.args[0]
            assert "core.fsmonitor=false" in command
            assert f"core.hooksPath={os_devnull}" in command

    def test_vehicle_configuration_file_exists_comprehensive(self) -> None:
        """Test checking if a specific configuration file exists with comprehensive path and size checks."""
        mock_vehicle_dir = "/mock/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        # Test with all conditions met (file exists, is a file, and has size > 0)
        with (
            patch("os.path.exists", return_value=True) as mock_exists,
            patch("os.path.isfile", return_value=True) as mock_isfile,
            patch("os.path.getsize", return_value=100) as mock_getsize,
            patch("os.path.join", side_effect=os_path.join) as mock_join,
        ):
            assert filesystem.vehicle_configuration_file_exists("test.param")
            mock_exists.assert_called_once()
            mock_isfile.assert_called_once()
            mock_getsize.assert_called_once()
            mock_join.assert_called_once_with(mock_vehicle_dir, "test.param")

        # Test with file that exists but is empty
        with (
            patch("os.path.exists", return_value=True),
            patch("os.path.isfile", return_value=True),
            patch("os.path.getsize", return_value=0),
            patch("os.path.join", side_effect=os_path.join),
        ):
            assert not filesystem.vehicle_configuration_file_exists("empty.param")

        # Test with directory instead of file
        with (
            patch("os.path.exists", return_value=True),
            patch("os.path.isfile", return_value=False),
            patch("os.path.join", side_effect=os_path.join),
        ):
            assert not filesystem.vehicle_configuration_file_exists("dir.param")

        # Test with nonexistent file
        with patch("os.path.exists", return_value=False), patch("os.path.join", side_effect=os_path.join):
            assert not filesystem.vehicle_configuration_file_exists("nonexistent.param")

    @patch("os.path.exists")
    @patch("os.path.isfile")
    def test_zip_file_exists(self, mock_isfile, mock_exists) -> None:
        mock_exists.return_value = True
        mock_isfile.return_value = True
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.zip_file_exists()
        assert result
        mock_exists.assert_called_once()
        mock_isfile.assert_called_once()

    @patch("os.path.exists")
    @patch("os.path.isfile")
    def test_vehicle_image_exists(self, mock_isfile, mock_exists) -> None:
        mock_exists.return_value = True
        mock_isfile.return_value = True
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.vehicle_image_exists()
        assert result
        mock_exists.assert_called_once()
        mock_isfile.assert_called_once()

    @patch("os.path.exists")
    @patch("os.path.isdir")
    def test_directory_exists(self, mock_isdir, mock_exists) -> None:
        mock_exists.return_value = True
        mock_isdir.return_value = True
        result = LocalFilesystem.directory_exists("test_directory")
        assert result
        mock_exists.assert_called_once_with("test_directory")
        mock_isdir.assert_called_once_with("test_directory")

    def test_getcwd(self) -> None:
        """Test getting current working directory."""
        mock_vehicle_dir = "/mock/dir"
        mock_cwd = "/test/dir"
        filesystem = LocalFilesystem(
            mock_vehicle_dir,
            "ArduCopter",
            "4.3.0",
            allow_editing_template_files=False,
            save_component_to_system_templates=False,
        )

        with patch("ardupilot_methodic_configurator.backend_filesystem.os_getcwd", return_value=mock_cwd) as mock_getcwd:
            result = filesystem.getcwd()
            assert result == mock_cwd
            mock_getcwd.assert_called_once()

    @patch("os.path.join")
    def test_new_vehicle_dir(self, mock_join) -> None:
        mock_join.return_value = "base_dir/new_dir"
        result = LocalFilesystem.new_vehicle_dir("base_dir", "new_dir")
        assert result == "base_dir/new_dir"
        mock_join.assert_called_once_with("base_dir", "new_dir")

    @patch("os.path.basename")
    @patch("os.path.split")
    @patch("os.path.normpath")
    def test_get_directory_name_from_full_path(self, mock_normpath, mock_split, mock_basename) -> None:
        mock_normpath.return_value = "normalized_path"
        mock_split.return_value = ("head", "tail")
        mock_basename.return_value = "tail"
        result = LocalFilesystem.get_directory_name_from_full_path("full_path")
        assert result == "tail"
        mock_normpath.assert_called_once_with("full_path")
        mock_split.assert_called_once_with("normalized_path")
        mock_basename.assert_called_once_with("tail")

    def test_vehicle_image_filepath(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        with patch("os.path.join") as mock_join:
            mock_join.return_value = "vehicle_dir/vehicle.jpg"
            result = lfs.vehicle_image_filepath()
            assert result == "vehicle_dir/vehicle.jpg"
            mock_join.assert_called_once_with("vehicle_dir", "vehicle.jpg")

    def test_tempcal_imu_result_param_tuple(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        with patch("os.path.join") as mock_join:
            mock_join.return_value = "vehicle_dir/03_imu_temperature_calibration_results.param"
            result = lfs.tempcal_imu_result_param_tuple()
            assert result == (
                "03_imu_temperature_calibration_results.param",
                "vehicle_dir/03_imu_temperature_calibration_results.param",
            )
            mock_join.assert_called_once_with("vehicle_dir", "03_imu_temperature_calibration_results.param")

    def test_zip_file_path(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        with patch("os.path.join") as mock_join:
            mock_join.return_value = "vehicle_dir/vehicle_name.zip"
            lfs.get_vehicle_directory_name = MagicMock(return_value="vehicle_name")
            result = lfs.zip_file_path()
            assert result == "vehicle_dir/vehicle_name.zip"
            mock_join.assert_called_once_with("vehicle_dir", "vehicle_name.zip")

    def test_add_configuration_file_to_zip(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        with patch("os.path.join") as mock_join:
            mock_join.return_value = "vehicle_dir/test_file.param"
            lfs.vehicle_configuration_file_exists = MagicMock(return_value=True)
            mock_zipfile = MagicMock()
            lfs.add_configuration_file_to_zip(mock_zipfile, "test_file.param")
            mock_join.assert_called_once_with("vehicle_dir", "test_file.param")
            mock_zipfile.write.assert_called_once_with("vehicle_dir/test_file.param", arcname="test_file.param")

    def test_get_upload_local_and_remote_filenames_missing_file(self) -> None:
        """Test get_upload_local_and_remote_filenames with missing file."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.get_upload_local_and_remote_filenames("missing_file")
        assert result == ("", "")

    def test_get_upload_local_and_remote_filenames_missing_upload_section(self) -> None:
        """Test get_upload_local_and_remote_filenames with missing upload section."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {"selected_file": {}}
        result = lfs.get_upload_local_and_remote_filenames("selected_file")
        assert result == ("", "")

    def test_get_download_url_and_local_filename_missing_file(self) -> None:
        """Test get_download_url_and_local_filename with missing file."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.get_download_url_and_local_filename("missing_file")
        assert result == ("", "")

    def test_get_download_url_and_local_filename_missing_download_section(self) -> None:
        """Test get_download_url_and_local_filename with missing download section."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {"selected_file": {}}
        result = lfs.get_download_url_and_local_filename("selected_file")
        assert result == ("", "")

    def test_write_and_read_last_uploaded_filename_error_handling(self) -> None:
        """Test error handling in write_and_read_last_uploaded_filename."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        test_filename = "test.param"

        # Test write error
        with patch("builtins.open", side_effect=OSError("Write error")):
            lfs.write_last_uploaded_filename(test_filename)
            # Should not raise exception, just log error

        # Test read error
        with patch("builtins.open", side_effect=OSError("Read error")):
            result = lfs._LocalFilesystem__read_last_uploaded_filename()  # pylint: disable=protected-access
            assert result == ""

    def test_get_start_file_empty_files(self) -> None:
        """Test get_start_file with empty files list."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.file_parameters = {}
        result = lfs.get_start_file(1, tcal_available=True)
        assert result == ""

    def test_get_start_file_empty_files_no_explicit_index(self) -> None:
        """
        Regression: get_start_file must not crash with an empty file list.

        GIVEN: A vehicle directory with no intermediate parameter files
        WHEN: get_start_file is called with the implicit (-1) index
        THEN: An empty string is returned for both tcal branches instead of an
              IndexError on files[0] / files[2].
        """
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.file_parameters = {}

        assert lfs.get_start_file(-1, tcal_available=True) == ""
        assert lfs.get_start_file(-1, tcal_available=False) == ""

    def test_get_start_file_fewer_than_three_files_no_tcal(self) -> None:
        """
        Regression: get_start_file must not raise IndexError on files[2].

        It must not raise when fewer than three intermediate parameter files
        exist and IMU temperature calibration is not available.

        GIVEN: A vehicle directory with one or two parameter files
        WHEN: get_start_file is called with implicit index and tcal_available=False
        THEN: A valid filename is returned (the last file) rather than crashing.
        """
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        lfs.file_parameters = {"01_only.param": {}}
        assert lfs.get_start_file(-1, tcal_available=False) == "01_only.param"

        lfs.file_parameters = {"01_a.param": {}, "02_b.param": {}}
        assert lfs.get_start_file(-1, tcal_available=False) == "02_b.param"

    def test_get_eval_variables_with_none(self) -> None:
        """Test get_eval_variables with None values."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.vehicle_components_fs.data = None
        lfs.doc_dict = None
        result = lfs.get_eval_variables()
        assert not result

    def test_tolerance_check_with_zero_values(self) -> None:
        """Test numerical value comparison with zero values."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Test zero values
        x, y = 0.0, 0.0
        assert abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test small positive vs zero
        x, y = 1e-10, 0.0
        assert abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test writing
        test_filename = "test_param.param"
        expected_path = os_path.join("vehicle_dir", "last_uploaded_filename.txt")
        with patch("builtins.open", mock_open()) as mock_file:
            lfs.write_last_uploaded_filename(test_filename)
            mock_file.assert_called_once_with(expected_path, "w", encoding="utf-8", newline="\n")
            mock_file().write.assert_called_once_with(test_filename)

        # Test reading
        with patch("builtins.open", mock_open(read_data=test_filename)) as mock_file:
            result = lfs._LocalFilesystem__read_last_uploaded_filename()  # pylint: disable=protected-access
            assert result == test_filename
            mock_file.assert_called_once_with(expected_path, encoding="utf-8")

    def test_set_param_default_values_if_different(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Test with new values
        new_values = {"PARAM1": MagicMock(value=1.0)}
        result = lfs.set_param_default_values_if_different(new_values)
        assert result is True
        assert lfs.param_default_dict == new_values

        # Test with same values (no change)
        result = lfs.set_param_default_values_if_different(new_values)
        assert result is False

    def test_get_start_file(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.file_parameters = {"01_file.param": {}, "02_file.param": {}, "03_file.param": {}}

        # Test with explicit index
        result = lfs.get_start_file(1, tcal_available=True)
        assert result == "02_file.param"

        # Test with out of range index
        result = lfs.get_start_file(5, tcal_available=True)
        assert result == "03_file.param"

        # Test with tcal available
        result = lfs.get_start_file(-1, tcal_available=True)
        assert result == "01_file.param"

        # Test with tcal not available
        result = lfs.get_start_file(-1, tcal_available=False)
        assert result == "03_file.param"

    def test_get_start_file_after_final_file_skips_default(self) -> None:
        """
        After the sequence completes, restart skips 00_default.param (see #1507).

        The configuration flow records the last uploaded filename on every step.
        When the user reaches the final step (``53_everyday_use.param``) and
        relaunches the program, ``get_start_file`` should not present the
        read-only ``00_default.param`` snapshot -- that is not an editable
        configuration step.
        """
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.file_parameters = {
            "00_default.param": {},
            "01_tcal.param": {},
            "02_first_real.param": {},
            "53_everyday_use.param": {},
        }

        # tcal available -> start_file = files[0] = 00_default.param, so we must
        # move off it to the first non-default file.
        with patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value="53_everyday_use.param"):
            result = lfs.get_start_file(-1, tcal_available=True)
        assert result != "00_default.param"
        assert result == "01_tcal.param"

        # tcal NOT available -> start_file is already files[2] (first non-tcal
        # editable step), which is the correct wraparound target. The fix must
        # not clobber that by walking forward and landing on 01_tcal.param.
        with patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value="53_everyday_use.param"):
            result = lfs.get_start_file(-1, tcal_available=False)
        assert result == "02_first_real.param"

        # When 00_default.param is the only remaining entry, raise rather than
        # silently hand the user a non-editable file to edit.
        lfs.file_parameters = {"00_default.param": {}}
        with (
            patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value="00_default.param"),
            pytest.raises(ValueError, match=r"00_default\.param"),
        ):
            lfs.get_start_file(-1, tcal_available=True)

    def test_get_eval_variables(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Test with empty components and doc_dict
        result = lfs.get_eval_variables()
        assert not result

        # Test with components and doc_dict
        lfs.vehicle_components_fs.data = {"Components": {"test": "value"}}
        lfs.doc_dict = {"param": "doc"}
        result = lfs.get_eval_variables()
        assert "vehicle_components" in result
        assert "doc_dict" in result
        assert result["vehicle_components"] == {"test": "value"}
        assert result["doc_dict"] == {"param": "doc"}

    def test_tolerance_check(self) -> None:
        """Test numerical value comparison with tolerances."""
        LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Test exact match
        x, y = 1.0, 1.0
        assert abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test within absolute tolerance
        x, y = 1.0, 1.00000001
        assert abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test within relative tolerance
        x, y = 1.0, 1.001
        assert abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test outside both tolerances
        x, y = 1.0, 1.1
        assert not abs(x - y) <= 1e-08 + (1e-03 * abs(y))

        # Test with custom tolerances
        x, y = 1.0, 1.5
        assert abs(x - y) <= 1.0 + (1e-03 * abs(y))  # atol=1.0
        x, y = 1.0, 2.0
        assert abs(x - y) <= 1e-08 + (1.0 * abs(y))  # rtol=1.0

    def test_categorize_parameters(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.param_default_dict = {"PARAM1": MagicMock(value=1.0)}
        lfs.doc_dict = {"PARAM1": {"ReadOnly": True}, "PARAM2": {"Calibration": True}, "PARAM3": {}}

        test_params = ParDict({"PARAM1": Par(2.0), "PARAM2": Par(2.0), "PARAM3": Par(2.0)})

        readonly, calibration, ids, other = lfs.categorize_parameters(test_params)

        assert "PARAM1" in readonly
        assert "PARAM2" in calibration
        assert "PARAM3" in other
        assert not ids

    def test_calculate_derived_and_forced_param_changes(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        # Test with empty file_parameters - returns empty dict
        result = lfs.calculate_derived_and_forced_param_changes([])
        assert not result  # Empty dict means no pending changes

        # Test with file_parameters and configuration steps:
        # Phase 1 must NOT mutate self.file_parameters
        param1 = Par(0.0, None)
        param2 = Par(0.0, None)

        # Create a ParDict instead of a regular dict
        param_dict = ParDict({"PARAM1": param1, "PARAM2": param2})
        lfs.file_parameters = {"test.param": param_dict}
        lfs.configuration_steps = {"test.param": {"forced": {}, "derived": {}}}

        lfs.derived_parameters = {"test.param": {"PARAM1": Par(1.0, None), "PARAM2": Par(2.0, None)}}
        lfs.compute_parameters = MagicMock(return_value="")
        result = lfs.calculate_derived_and_forced_param_changes([])
        # Derived values (1.0, 2.0) differ from loaded values (0.0, 0.0) so pending is non-empty
        assert result  # Non-empty dict means pending changes detected
        assert "test.param" in result
        # Original Par objects in file_parameters must be untouched
        assert param1.value == 0.0  # NOT mutated by Phase 1
        assert param2.value == 0.0  # NOT mutated by Phase 1

        # apply_computed_changes updates file_parameters
        computed = ParDict({"PARAM1": Par(1.0, None), "PARAM2": Par(2.0, None)})
        lfs.apply_computed_changes({"test.param": computed})
        assert lfs.file_parameters["test.param"] is computed

        # save_vehicle_params_to_files writes the current file_parameters to disk
        with (
            patch.object(computed, "export_to_param") as mock_export,
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict._format_params") as mock_format,
        ):
            mock_format.return_value = "formatted_params"
            lfs.save_vehicle_params_to_files(list(lfs.file_parameters))
            mock_export.assert_called_once_with(os_path.join("vehicle_dir", "test.param"))

    def test_write_param_default_values_to_file(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        param_mock = MagicMock()
        param_mock.value = 1.0
        # Create a ParDict instead of a regular dict
        param_default_values = ParDict({"PARAM1": param_mock})

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict.export_to_param") as mock_export,
        ):
            # Test with new values
            lfs.write_param_default_values_to_file(param_default_values)
            assert lfs.param_default_dict == param_default_values
            mock_export.assert_called_with(os_path.join("vehicle_dir", "00_default.param"))

            # Test with same values (no change)
            mock_export.reset_mock()
            lfs.write_param_default_values_to_file(param_default_values)
            mock_export.assert_not_called()

    def test_export_to_param(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        param_mock = MagicMock()
        param_mock.value = 1.0
        test_params = ParDict({"PARAM1": param_mock})

        with (
            patch.object(test_params, "export_to_param") as mock_export,
            patch("ardupilot_methodic_configurator.backend_filesystem.update_parameter_documentation") as mock_update,
        ):
            # Test with documentation annotation
            lfs.export_to_param(test_params, "test.param", annotate_doc=True)
            mock_export.assert_called_with(os_path.join("vehicle_dir", "test.param"))
            mock_update.assert_called_once()

            # Test without documentation annotation
            mock_export.reset_mock()
            mock_update.reset_mock()
            lfs.export_to_param(test_params, "test.param", annotate_doc=False)
            mock_export.assert_called_with(os_path.join("vehicle_dir", "test.param"))
            mock_update.assert_not_called()

    def test_all_intermediate_parameter_file_comments(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.file_parameters = {
            "file1.param": {"PARAM1": MagicMock(comment="Comment 1"), "PARAM2": MagicMock(comment="Comment 2")},
            "file2.param": {"PARAM2": MagicMock(comment="Override comment 2"), "PARAM3": MagicMock(comment="Comment 3")},
        }

        result = lfs._LocalFilesystem__all_intermediate_parameter_file_comments()  # pylint: disable=protected-access
        assert result == {"PARAM1": "Comment 1", "PARAM2": "Override comment 2", "PARAM3": "Comment 3"}

    def test_get_git_commit_hash(self) -> None:
        test_hash = "abcdef1234567890"

        # Test with valid git repo
        with patch("ardupilot_methodic_configurator.backend_filesystem.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = test_hash + "\n"
            result = LocalFilesystem.get_git_commit_hash()
            assert result == test_hash
            mock_run.assert_called_once()

        # Test with no git repo but git_hash.txt exists
        with patch("ardupilot_methodic_configurator.backend_filesystem.run") as mock_run:
            mock_run.side_effect = SubprocessError()
            with patch("builtins.open", mock_open(read_data=test_hash)):
                result = LocalFilesystem.get_git_commit_hash()
                assert result == test_hash

        # Test with no git repo and no git_hash.txt
        with patch("ardupilot_methodic_configurator.backend_filesystem.run") as mock_run:
            mock_run.side_effect = SubprocessError()
            with patch("builtins.open") as mock_file:
                mock_file.side_effect = FileNotFoundError()
                result = LocalFilesystem.get_git_commit_hash()
                assert result == ""

    def test_extend_and_reformat_parameter_documentation_metadata(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        test_doc_dict = {
            "PARAM1": {
                "humanName": "Test Param",
                "documentation": ["Test documentation"],
                "fields": {
                    "Units": "m/s (meters per second)",
                    "Range": "0 100",
                    "Calibration": "true",
                    "ReadOnly": "yes",
                    "RebootRequired": "1",
                    "Bitmask": "0:Option1, 1:Option2",
                },
                "values": {"1": "Value1", "2": "Value2"},
            }
        }

        lfs.doc_dict = test_doc_dict
        lfs.param_default_dict = {"PARAM1": MagicMock(value=50.0)}

        lfs._LocalFilesystem__extend_and_reformat_parameter_documentation_metadata()  # pylint: disable=protected-access

        result = lfs.doc_dict["PARAM1"]
        assert result["unit"] == "m/s"
        assert result["unit_tooltip"] == "meters per second"
        assert result["min"] == 0.0
        assert result["max"] == 100.0
        assert result["Calibration"] is True
        assert result["ReadOnly"] is True
        assert result["RebootRequired"] is True
        assert result["Bitmask"] == {0: "Option1", 1: "Option2"}
        assert result["Values"] == {1: "Value1", 2: "Value2"}
        assert "Default: 50" in result["doc_tooltip"]

    def test_add_argparse_arguments(self) -> None:
        parser = ArgumentParser()
        LocalFilesystem.add_argparse_arguments(parser)

        # Verify all expected arguments are added
        args = vars(parser.parse_args([]))
        assert "vehicle_type" in args
        assert "vehicle_dir" in args
        assert "n" in args
        assert "allow_editing_template_files" in args

        # Test default values
        assert args["vehicle_type"] == ""
        assert args["n"] == -1
        assert args["allow_editing_template_files"] is False

        # Test with parameters
        args = vars(parser.parse_args(["-t", "ArduCopter", "--n", "1", "--allow-editing-template-files"]))
        assert args["vehicle_type"] == "ArduCopter"
        assert args["n"] == 1
        assert args["allow_editing_template_files"] is True

    def test_bin_log_help_explains_the_explicit_vehicle_directory_destination(self) -> None:
        """The CLI help documents how --vehicle-dir changes a .bin-log project's destination."""
        parser = ArgumentParser()
        LocalFilesystem.add_argparse_arguments(parser)

        help_text = " ".join(parser.format_help().split())

        assert "an explicitly supplied value is the complete destination project directory" in help_text
        assert "explicitly supplied --vehicle-dir" in help_text
        assert "By default, the project is created in the default vehicles directory" in help_text
        assert "validates the vehicle type reported by the log" in help_text

    def test_annotate_intermediate_comments_to_param_dict(self) -> None:
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Set up mock comments in file_parameters
        mock_param1 = MagicMock()
        mock_param1.comment = "Comment 1"
        mock_param2 = MagicMock()
        mock_param2.comment = "Comment 2"

        lfs.file_parameters = {"file1.param": {"PARAM1": mock_param1}, "file2.param": {"PARAM2": mock_param2}}

        input_dict = {"PARAM1": 1.0, "PARAM2": 2.0, "PARAM3": 3.0}
        result = lfs.annotate_intermediate_comments_to_param_dict(input_dict)

        assert len(result) == 3
        assert result["PARAM1"].value == 1.0
        assert result["PARAM1"].comment == "Comment 1"
        assert result["PARAM2"].value == 2.0
        assert result["PARAM2"].comment == "Comment 2"
        assert result["PARAM3"].value == 3.0
        assert result["PARAM3"].comment == ""

    def test_summary_comments_omit_serial_editor_metadata(self) -> None:
        """
        Keep the human-readable reasons in the exported summary.

        GIVEN: A saved serial detour on an editor-disabled row and a comment mentioning the marker as plain text
        WHEN: Intermediate comments are collected for a summary
        THEN: Both reasons appear without either marker, and the detour remains in the source step.
        """
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        reason = "Free the port while testing"
        plain_text = "Document @serial_detour for maintainers"
        step = ParDict(
            {"SERIAL1_PROTOCOL": mark_serial_protocol_disabled(Par(-1.0, reason)), "SERIAL1_BAUD": Par(57.0, plain_text)}
        )
        detour = SerialDetour("SERIAL1", "SERIAL1", Par(2.0, "Use MAVLink 2"))
        detour.save_to(step)
        lfs.file_parameters = {"telemetry.param": step}

        result = lfs.annotate_intermediate_comments_to_param_dict({"SERIAL1_PROTOCOL": -1.0, "SERIAL1_BAUD": 57.0})

        assert result["SERIAL1_PROTOCOL"].comment == reason
        assert result["SERIAL1_BAUD"].comment == plain_text
        assert SerialDetour.load_from(step) == detour

    def test_find_lowest_available_backup_number(self) -> None:
        """Test finding the lowest available backup number."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Test when no backups exist
        with patch.object(lfs, "vehicle_configuration_file_exists", return_value=False):
            result = lfs.find_lowest_available_backup_number()
            assert result == 1

        # Test when backups 1-3 exist, but 4 doesn't
        with patch.object(
            lfs, "vehicle_configuration_file_exists", side_effect=lambda x: int(x.split("_")[1].split(".")[0]) < 4
        ):
            result = lfs.find_lowest_available_backup_number()
            assert result == 4

        # Test when all backups up to limit exist
        with patch.object(lfs, "vehicle_configuration_file_exists", return_value=True):
            result = lfs.find_lowest_available_backup_number()
            assert result == 99  # Should return the cap value

    def test_backup_fc_parameters_to_file(self) -> None:
        """Test backing up flight controller parameters to a file."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        test_params = {"PARAM1": 1.0, "PARAM2": 2.0}

        # Test when file doesn't exist and no last uploaded filename
        with (
            patch.object(lfs, "vehicle_configuration_file_exists", return_value=False),
            patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value=""),
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict.export_to_param") as mock_export,
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict._format_params") as mock_format,
        ):
            mock_format.return_value = "formatted_params"
            lfs.backup_fc_parameters_to_file(test_params, "backup.param")
            mock_export.assert_called_once()

        # Test with existing file (should not overwrite by default)
        with (
            patch.object(lfs, "vehicle_configuration_file_exists", return_value=True),
            patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value=""),
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict.export_to_param") as mock_export,
        ):
            lfs.backup_fc_parameters_to_file(test_params, "backup.param")
            mock_export.assert_not_called()

        # Test with force overwrite
        with (
            patch.object(lfs, "vehicle_configuration_file_exists", return_value=True),
            patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value=""),
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict.export_to_param") as mock_export,
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict._format_params") as mock_format,
        ):
            mock_format.return_value = "formatted_params"
            lfs.backup_fc_parameters_to_file(test_params, "backup.param", overwrite_existing_file=True)
            mock_export.assert_called_once()

        # Test with last uploaded filename exists and even_if_last_uploaded_filename_exists=False
        with (
            patch.object(lfs, "vehicle_configuration_file_exists", return_value=False),
            patch.object(lfs, "_LocalFilesystem__read_last_uploaded_filename", return_value="last_file.param"),
            patch("ardupilot_methodic_configurator.backend_filesystem.ParDict.export_to_param") as mock_export,
        ):
            lfs.backup_fc_parameters_to_file(test_params, "backup.param", even_if_last_uploaded_filename_exists=False)
            mock_export.assert_not_called()

    def test_zip_files(self) -> None:
        """Test zipping files functionality."""
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Setup mock file parameters and file paths
        lfs.file_parameters = {"01_file.param": {}, "02_file.param": {}}
        lfs.get_vehicle_directory_name = MagicMock(return_value="test_vehicle")

        with (
            patch("ardupilot_methodic_configurator.backend_filesystem.ZipFile") as mock_zipfile,
            patch.object(lfs, "add_configuration_file_to_zip") as mock_add_file,
            patch("os.path.join", return_value="vehicle_dir/test_vehicle.zip"),
        ):
            mock_zipfile_instance = MagicMock()
            mock_zipfile.return_value.__enter__.return_value = mock_zipfile_instance

            # Test with valid files_to_zip list
            files_to_zip = [(True, "summary1.txt"), (False, "summary2.txt")]
            lfs.zip_files(files_to_zip)

            # Should call add_configuration_file_to_zip for each parameter file
            assert mock_add_file.call_count >= 2
            # Should add all files where the first tuple value is True
            mock_add_file.assert_any_call(mock_zipfile_instance, "summary1.txt")
            # Should not add files where the first tuple value is False
            for call_args in mock_add_file.call_args_list:
                assert call_args[0][1] != "summary2.txt"

    def test_get_download_url_and_local_filename_with_valid_config(self) -> None:
        """Test get_download_url_and_local_filename with valid configuration."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            lfs = LocalFilesystem(
                tmp_dir, "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
            )
            lfs.configuration_steps = {
                "test_file.param": {
                    "download_file": [{"source_url": "https://example.com/file.bin", "dest_local": "local_file.bin"}]
                }
            }

            url, local_path = lfs.get_download_url_and_local_filename("test_file.param")
            assert url == "https://example.com/file.bin"
            assert local_path == os_path.realpath(os_path.join(tmp_dir, "local_file.bin"))

    def test_get_upload_local_and_remote_filenames_with_valid_config(self) -> None:
        """Test get_upload_local_and_remote_filenames with valid configuration."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            lfs = LocalFilesystem(
                tmp_dir, "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
            )
            lfs.configuration_steps = {
                "test_file.param": {
                    "upload_file": [{"source_local": "local_file.bin", "dest_on_fc": "/fs/microsd/APM/file.bin"}]
                }
            }

            local_path, remote_path = lfs.get_upload_local_and_remote_filenames("test_file.param")
            assert local_path == os_path.realpath(os_path.join(tmp_dir, "local_file.bin"))
            assert remote_path == "/fs/microsd/APM/file.bin"

    def test_multiple_step_files_are_resolved_in_order(self) -> None:
        """Both scripts are resolved relative to the vehicle directory."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            lfs = LocalFilesystem(
                tmp_dir, "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
            )
            lfs.configuration_steps = {
                "step.param": {
                    "download_file": [
                        {"source_url": "https://example.com/a", "dest_local": "a.lua"},
                        {"source_url": "https://example.com/b", "dest_local": "b.lua"},
                    ],
                    "upload_file": [
                        {"source_local": "a.lua", "dest_on_fc": "/APM/Scripts/a.lua"},
                        {"source_local": "b.lua", "dest_on_fc": "/APM/Scripts/b.lua"},
                    ],
                }
            }
            assert lfs.get_download_files("step.param") == [
                ("https://example.com/a", os_path.realpath(os_path.join(tmp_dir, "a.lua"))),
                ("https://example.com/b", os_path.realpath(os_path.join(tmp_dir, "b.lua"))),
            ]
            assert lfs.get_upload_files("step.param") == [
                (os_path.realpath(os_path.join(tmp_dir, "a.lua")), "/APM/Scripts/a.lua"),
                (os_path.realpath(os_path.join(tmp_dir, "b.lua")), "/APM/Scripts/b.lua"),
            ]

    def test_second_file_cannot_escape_vehicle_directory(self) -> None:
        """Validate every array entry, not just the first."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            lfs = LocalFilesystem(
                tmp_dir, "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
            )
            lfs.configuration_steps = {
                "step.param": {
                    "download_file": [
                        {"source_url": "https://example.com/a", "dest_local": "a.lua"},
                        {"source_url": "https://example.com/b", "dest_local": "../escape.lua"},
                    ]
                }
            }
            with pytest.raises(ValueError, match="escapes vehicle directory"):
                lfs.get_download_files("step.param")


class TestPathTraversalPrevention:
    """Tests that file path operations reject path traversal attempts."""

    def test_download_rejects_path_traversal_via_dest_local(self, tmp_path) -> None:
        """
        Path traversal via dest_local is blocked.

        GIVEN: A configuration step with dest_local containing '..' components
        WHEN: get_download_url_and_local_filename is called
        THEN: A ValueError is raised to prevent writing outside vehicle_dir
        """
        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {"download_file": [{"source_url": "https://example.com/payload", "dest_local": "../../.bashrc"}]}
        }

        with pytest.raises(ValueError, match="Path escapes vehicle directory"):
            lfs.get_download_url_and_local_filename("test.param")

    def test_upload_rejects_path_traversal_via_source_local(self, tmp_path) -> None:
        """
        Path traversal via source_local is blocked.

        GIVEN: A configuration step with source_local containing '..' components
        WHEN: get_upload_local_and_remote_filenames is called
        THEN: A ValueError is raised to prevent reading outside vehicle_dir
        """
        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {"upload_file": [{"source_local": "../../../etc/passwd", "dest_on_fc": "/fs/microsd/file"}]}
        }

        with pytest.raises(ValueError, match="Path escapes vehicle directory"):
            lfs.get_upload_local_and_remote_filenames("test.param")

    def test_download_allows_valid_dest_local(self, tmp_path) -> None:
        """
        Valid dest_local paths within vehicle_dir are allowed.

        GIVEN: A configuration step with a safe dest_local filename
        WHEN: get_download_url_and_local_filename is called
        THEN: The resolved path is returned without error
        """
        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {"download_file": [{"source_url": "https://example.com/file.lua", "dest_local": "script.lua"}]}
        }

        url, local_path = lfs.get_download_url_and_local_filename("test.param")
        assert url == "https://example.com/file.lua"
        assert local_path == str(tmp_path / "script.lua")

    def test_download_rejects_absolute_path(self, tmp_path) -> None:
        """
        Absolute dest_local paths are blocked.

        GIVEN: A configuration step with an absolute dest_local path
        WHEN: get_download_url_and_local_filename is called
        THEN: A ValueError is raised
        """
        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {
                "download_file": [{"source_url": "https://example.com/payload", "dest_local": "/tmp/evil"}],  # noqa: S108
            }
        }

        with pytest.raises(ValueError, match="Path escapes vehicle directory"):
            lfs.get_download_url_and_local_filename("test.param")

    def test_download_rejects_dest_local_resolving_to_base_dir(self, tmp_path) -> None:
        """
        dest_local='.' resolves to vehicle_dir itself and is rejected.

        GIVEN: A configuration step with dest_local='.' (resolves to base directory)
        WHEN: get_download_url_and_local_filename is called
        THEN: A ValueError is raised because a directory path is not a valid file target
        """
        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {"download_file": [{"source_url": "https://example.com/payload", "dest_local": "."}]}
        }

        with pytest.raises(ValueError, match="Path escapes vehicle directory"):
            lfs.get_download_url_and_local_filename("test.param")

    def test_download_rejects_symlink_escape(self, tmp_path) -> None:
        """
        Symlink pointing outside vehicle_dir is blocked.

        GIVEN: A symlink inside vehicle_dir that points to an external directory
        WHEN: dest_local references a file through the symlink
        THEN: A ValueError is raised because the resolved path escapes vehicle_dir
        """
        # Create a symlink inside tmp_path pointing outside vehicle_dir
        symlink_path = tmp_path / "escape_link"
        try:
            symlink_path.symlink_to(tempfile.gettempdir())
        except OSError:
            pytest.skip("Cannot create symlinks in this environment")

        lfs = LocalFilesystem(
            str(tmp_path), "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        lfs.configuration_steps = {
            "test.param": {"download_file": [{"source_url": "https://example.com/payload", "dest_local": "escape_link/evil"}]}
        }

        with pytest.raises(ValueError, match="Path escapes vehicle directory"):
            lfs.get_download_url_and_local_filename("test.param")


class TestTransformParamDict:
    """Unit tests for LocalFilesystem._transform_param_dict (pure in-memory, no filesystem)."""

    def test_blank_change_reason_strips_all_comments(self) -> None:
        """
        Blank-change-reason strips every comment from the parameter dict.

        GIVEN: A ParDict where every parameter has a comment
        WHEN: _transform_param_dict is called with blank_change_reason=True
        THEN: All comments should be None in the result
        """
        params = ParDict({"PARAM1": Par(1.0, "keep me not"), "PARAM2": Par(2.0, "and me too")})
        LocalFilesystem._transform_param_dict(params, blank_change_reason=True, use_fc_params=False, fc_parameters=None)
        assert params["PARAM1"].comment is None
        assert params["PARAM2"].comment is None
        assert params["PARAM1"].value == 1.0
        assert params["PARAM2"].value == 2.0

    def test_blank_change_reason_false_preserves_comments(self) -> None:
        """
        When blank_change_reason is False comments are left untouched.

        GIVEN: A ParDict where parameters have comments
        WHEN: _transform_param_dict is called with blank_change_reason=False
        THEN: Comments should remain unchanged
        """
        params = ParDict({"PARAM1": Par(1.0, "keep me")})
        LocalFilesystem._transform_param_dict(params, blank_change_reason=False, use_fc_params=False, fc_parameters=None)
        assert params["PARAM1"].comment == "keep me"

    def test_use_fc_params_substitutes_differing_values(self) -> None:
        """
        FC values that differ beyond tolerance replace template values.

        GIVEN: A ParDict with PARAM1=1.0
        WHEN: _transform_param_dict is called with use_fc_params=True and fc_parameters={PARAM1: 42.0}
        THEN: PARAM1 value should be 42.0
        """
        params = ParDict({"PARAM1": Par(1.0, "original")})
        LocalFilesystem._transform_param_dict(
            params, blank_change_reason=False, use_fc_params=True, fc_parameters={"PARAM1": 42.0}
        )
        assert params["PARAM1"].value == 42.0
        assert params["PARAM1"].comment == "original"  # comment preserved

    def test_use_fc_params_preserves_within_tolerance_values(self) -> None:
        """
        FC values within tolerance do not replace template values.

        GIVEN: A ParDict with PARAM1=2.0
        WHEN: _transform_param_dict is called with an FC value of 2.000001 (within tolerance)
        THEN: PARAM1 value should remain 2.0
        """
        params = ParDict({"PARAM1": Par(2.0)})
        LocalFilesystem._transform_param_dict(
            params, blank_change_reason=False, use_fc_params=True, fc_parameters={"PARAM1": 2.000001}
        )
        assert params["PARAM1"].value == 2.0

    def test_use_fc_params_does_not_add_params_absent_from_template(self) -> None:
        """
        FC parameters not present in the template are not added.

        GIVEN: A ParDict with only PARAM1
        WHEN: fc_parameters also contains EXTRA_PARAM not in the dict
        THEN: EXTRA_PARAM should not appear in the result
        """
        params = ParDict({"PARAM1": Par(1.0)})
        LocalFilesystem._transform_param_dict(
            params, blank_change_reason=False, use_fc_params=True, fc_parameters={"PARAM1": 5.0, "EXTRA_PARAM": 99.0}
        )
        assert "EXTRA_PARAM" not in params
        assert params["PARAM1"].value == 5.0

    def test_use_fc_params_true_with_none_fc_parameters_leaves_dict_unchanged(self) -> None:
        """
        use_fc_params=True with fc_parameters=None leaves the dict unchanged.

        GIVEN: use_fc_params is True but fc_parameters is None
        WHEN: _transform_param_dict is called
        THEN: No values or comments should be modified
        """
        params = ParDict({"PARAM1": Par(1.0, "comment")})
        LocalFilesystem._transform_param_dict(params, blank_change_reason=False, use_fc_params=True, fc_parameters=None)
        assert params["PARAM1"].value == 1.0
        assert params["PARAM1"].comment == "comment"

    def test_both_transformations_applied_together(self) -> None:
        """
        blank_change_reason and use_fc_params can be applied together in one call.

        GIVEN: A ParDict with PARAM1=1.0 and a comment
        WHEN: _transform_param_dict is called with both blank_change_reason=True and use_fc_params=True
        THEN: The value should be replaced by the FC value AND the comment should be stripped
        """
        params = ParDict({"PARAM1": Par(1.0, "drop this")})
        LocalFilesystem._transform_param_dict(
            params, blank_change_reason=True, use_fc_params=True, fc_parameters={"PARAM1": 7.0}
        )
        assert params["PARAM1"].value == 7.0
        assert params["PARAM1"].comment is None


class TestCopyTemplateFilesToNewVehicleDir(unittest.TestCase):
    """Copy Template Files To New Vehicle Directory testclass."""

    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copytree")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copy2")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir")
    def test_user_can_copy_mixed_files_and_dirs_without_transformation(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self, mock_isdir, mock_copy2, mock_copytree, mock_join, mock_listdir, mock_exists
    ) -> None:
        """
        Files, subdirectories and hidden files are all copied correctly when no transformation is requested.

        GIVEN: A template directory with a .param file, a text file, two subdirectories and a hidden file
        WHEN: copy_template_files_to_new_vehicle_dir is called with blank_change_reason=False and use_fc_params=False
        THEN: The .param and text files should be copied with shutil_copy2
         AND: The subdirectories should be copied with shutil_copytree
         AND: The hidden file should be copied
         AND: No error string should be returned
        """
        mock_exists.side_effect = lambda path: path in ["template_dir", "new_vehicle_dir"]
        mock_listdir.return_value = ["01_file1.param", "file2.txt", "dir1", ".hidden_file", "dir2"]
        mock_join.side_effect = lambda *args: "/".join(args)
        mock_isdir.side_effect = lambda path: path.endswith(("dir1", "dir2"))

        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "template_dir", "new_vehicle_dir", blank_change_reason=False, copy_vehicle_image=False
        )

        assert result == ""

        # Verify directory copies
        mock_copytree.assert_any_call("template_dir/dir1", "new_vehicle_dir/dir1")
        mock_copytree.assert_any_call("template_dir/dir2", "new_vehicle_dir/dir2")

        # Verify file copies
        mock_copy2.assert_any_call("template_dir/01_file1.param", "new_vehicle_dir/01_file1.param")
        mock_copy2.assert_any_call("template_dir/file2.txt", "new_vehicle_dir/file2.txt")
        mock_copy2.assert_any_call("template_dir/.hidden_file", "new_vehicle_dir/.hidden_file")

    def test_user_sees_error_when_template_dir_does_not_exist(self) -> None:
        """
        An error string is returned when the template directory does not exist.

        GIVEN: A template directory path that does not exist on the filesystem
        WHEN: copy_template_files_to_new_vehicle_dir is called
        THEN: A non-empty error string should be returned describing the problem
        """
        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "/nonexistent/template", "/some/dest", blank_change_reason=False, copy_vehicle_image=False
        )
        assert result != ""
        assert "nonexistent" in result or "exist" in result.lower()

    def test_user_sees_error_when_new_vehicle_dir_does_not_exist(self) -> None:
        """
        An error string is returned when the destination directory does not exist.

        GIVEN: A valid template directory but a destination path that does not exist
        WHEN: copy_template_files_to_new_vehicle_dir is called
        THEN: A non-empty error string should be returned describing the problem
        """
        with tempfile.TemporaryDirectory() as template_dir:
            lfs = LocalFilesystem(
                "vehicle_dir",
                "vehicle_type",
                None,
                allow_editing_template_files=False,
                save_component_to_system_templates=False,
            )
            result = lfs.copy_template_files_to_new_vehicle_dir(
                template_dir, "/nonexistent/dest", blank_change_reason=False, copy_vehicle_image=False
            )
        assert result != ""
        assert "nonexistent" in result or "exist" in result.lower()

    def test_skip_files_and_non_numbered_param_files_are_excluded(self) -> None:
        """
        Known skip-list files and non-numbered .param files are never copied.

        GIVEN: A template directory containing apm.pdef.xml, last_uploaded_filename.txt,
               tempcal_acc.png, tempcal_gyro.png and a non-numbered param file (foo.param)
        WHEN: copy_template_files_to_new_vehicle_dir is called
        THEN: None of those files should appear in the destination directory
        """
        with tempfile.TemporaryDirectory() as template_dir, tempfile.TemporaryDirectory() as new_vehicle_dir:
            skip_items = ["apm.pdef.xml", "last_uploaded_filename.txt", "tempcal_acc.png", "tempcal_gyro.png", "foo.param"]
            for name in skip_items:
                with open(os_path.join(template_dir, name), "w", encoding="utf-8") as f:
                    f.write("content")
            # Add one file that should be copied to verify the function ran
            with open(os_path.join(template_dir, "01_setup.param"), "w", encoding="utf-8") as f:
                f.write("PARAM1,1.0\n")

            lfs = LocalFilesystem(
                "vehicle_dir",
                "vehicle_type",
                None,
                allow_editing_template_files=False,
                save_component_to_system_templates=False,
            )
            result = lfs.copy_template_files_to_new_vehicle_dir(
                template_dir, new_vehicle_dir, blank_change_reason=False, copy_vehicle_image=False
            )

            assert result == ""
            for name in skip_items:
                assert not os_path.exists(os_path.join(new_vehicle_dir, name)), f"{name} should have been skipped"
            # The numbered param file must be present
            assert os_path.exists(os_path.join(new_vehicle_dir, "01_setup.param"))

    def test_copy_template_files_with_blank_change_reason(self) -> None:
        """
        Parameter file comments are stripped when blank_change_reason is True.

        GIVEN: A template .param file with comments on each line and a plain text file
        WHEN: copy_template_files_to_new_vehicle_dir is called with blank_change_reason=True
        THEN: The output .param file should contain parameters with correct values but no comments
         AND: The plain text file should be copied verbatim
        """
        with tempfile.TemporaryDirectory() as template_dir, tempfile.TemporaryDirectory() as new_vehicle_dir:
            # Create test param file with comments in the template
            param_file = os_path.join(template_dir, "01_file1.param")
            with open(param_file, "w", encoding="utf-8") as f:
                f.write("PARAM1,1.0 # test comment\nPARAM2,2.0 # another comment\n")

            # Create a non-param text file
            txt_file = os_path.join(template_dir, "file2.txt")
            with open(txt_file, "w", encoding="utf-8") as f:
                f.write("some content")

            lfs = LocalFilesystem(
                "vehicle_dir",
                "vehicle_type",
                "4.5.0",
                allow_editing_template_files=False,
                save_component_to_system_templates=False,
            )

            result = lfs.copy_template_files_to_new_vehicle_dir(
                template_dir, new_vehicle_dir, blank_change_reason=True, copy_vehicle_image=False
            )
            assert result == ""

            # Output param file must exist and contain correct values but no comments
            output_param = os_path.join(new_vehicle_dir, "01_file1.param")
            assert os_path.exists(output_param)
            with open(output_param, encoding="utf-8") as f:
                content = f.read()
            assert "# test comment" not in content, f"Comment should be stripped, got: {content!r}"
            assert "# another comment" not in content, f"Comment should be stripped, got: {content!r}"
            assert "PARAM1,1" in content, f"Expected PARAM1 value 1, got: {content!r}"
            assert "PARAM2,2" in content, f"Expected PARAM2 value 2, got: {content!r}"

            # Non-param file must be copied verbatim
            output_txt = os_path.join(new_vehicle_dir, "file2.txt")
            assert os_path.exists(output_txt)
            with open(output_txt, encoding="utf-8") as f:
                assert f.read() == "some content"

    def test_copy_template_files_with_use_fc_params(
        self,
    ) -> None:
        """
        FC parameter values replace differing template values; within-tolerance and absent params are unchanged.

        GIVEN: A template .param file with PARAM1=1.0 (comment) and PARAM2=2.0 (no comment)
        WHEN: copy_template_files_to_new_vehicle_dir is called with use_fc_params=True
          AND fc_parameters contains PARAM1=42.0 (different), PARAM2=2.000001 (within tolerance)
          AND fc_parameters also contains EXTRA_PARAM=99.0 (not in template)
        THEN: PARAM1 value should be 42 in output
         AND: PARAM1 comment should be preserved (blank_change_reason is False)
         AND: PARAM2 value should remain 2 (within tolerance)
         AND: EXTRA_PARAM should not appear in the output file
        """
        with tempfile.TemporaryDirectory() as template_dir, tempfile.TemporaryDirectory() as new_vehicle_dir:
            param_file = os_path.join(template_dir, "01_file1.param")
            with open(param_file, "w", encoding="utf-8") as f:
                f.write("PARAM1,1.0 # original comment\nPARAM2,2.0\n")

            lfs = LocalFilesystem(
                "vehicle_dir",
                "vehicle_type",
                "4.5.0",
                allow_editing_template_files=False,
                save_component_to_system_templates=False,
            )

            fc_parameters = {"PARAM1": 42.0, "PARAM2": 2.000001, "EXTRA_PARAM": 99.0}
            result = lfs.copy_template_files_to_new_vehicle_dir(
                template_dir,
                new_vehicle_dir,
                blank_change_reason=False,
                copy_vehicle_image=False,
                use_fc_params=True,
                fc_parameters=fc_parameters,
            )
            assert result == ""

            output_param = os_path.join(new_vehicle_dir, "01_file1.param")
            with open(output_param, encoding="utf-8") as f:
                content = f.read()

            assert "PARAM1,42" in content, f"Expected PARAM1 to be 42, got: {content!r}"
            assert "original comment" in content, f"Expected comment to be preserved, got: {content!r}"
            assert "PARAM2,2" in content, f"Expected PARAM2 to be present, got: {content!r}"
            # PARAM2 is within tolerance so it must not have jumped to 2.000001
            assert "PARAM2,2.000001" not in content, f"PARAM2 should stay at 2, got: {content!r}"
            assert "EXTRA_PARAM" not in content, f"EXTRA_PARAM should not be added, got: {content!r}"

    def test_copy_template_files_with_both_blank_reason_and_fc_params(self) -> None:
        """
        Both blank_change_reason and use_fc_params transformations are applied in a single pass.

        GIVEN: A template .param file with PARAM1=1.0 and a comment
        WHEN: copy_template_files_to_new_vehicle_dir is called with both blank_change_reason=True
          AND use_fc_params=True with fc_parameters containing PARAM1=7.0
        THEN: PARAM1 value should be 7 in output
         AND: The comment should be absent from the output
        """
        with tempfile.TemporaryDirectory() as template_dir, tempfile.TemporaryDirectory() as new_vehicle_dir:
            param_file = os_path.join(template_dir, "01_file1.param")
            with open(param_file, "w", encoding="utf-8") as f:
                f.write("PARAM1,1.0 # drop this comment\n")

            lfs = LocalFilesystem(
                "vehicle_dir",
                "vehicle_type",
                None,
                allow_editing_template_files=False,
                save_component_to_system_templates=False,
            )
            result = lfs.copy_template_files_to_new_vehicle_dir(
                template_dir,
                new_vehicle_dir,
                blank_change_reason=True,
                copy_vehicle_image=False,
                use_fc_params=True,
                fc_parameters={"PARAM1": 7.0},
            )
            assert result == ""

            with open(os_path.join(new_vehicle_dir, "01_file1.param"), encoding="utf-8") as f:
                content = f.read()
            assert "PARAM1,7" in content, f"Expected PARAM1=7, got: {content!r}"
            assert "drop this comment" not in content, f"Comment should be stripped, got: {content!r}"

    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copy2")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir")
    def test_user_can_copy_vehicle_image_from_template(
        self, mock_isdir, mock_copy2, mock_join, mock_listdir, mock_exists
    ) -> None:
        """
        User can copy vehicle image file when creating a new vehicle from template.

        GIVEN: A template directory containing a vehicle.jpg file
        WHEN: The user creates a new vehicle with copy_vehicle_image=True
        THEN: The vehicle.jpg file should be copied to the new vehicle directory
        """
        # Arrange: Set up template directory with vehicle.jpg
        mock_exists.side_effect = lambda path: path in ["template_dir", "new_vehicle_dir"]
        mock_listdir.return_value = ["vehicle.jpg", "01_config.param"]
        mock_join.side_effect = lambda *args: "/".join(args)
        mock_isdir.return_value = False

        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Act: Copy template files with copy_vehicle_image=True
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "template_dir", "new_vehicle_dir", blank_change_reason=False, copy_vehicle_image=True
        )

        # Assert: Vehicle image should be copied
        assert result == ""  # No error
        mock_copy2.assert_any_call("template_dir/vehicle.jpg", "new_vehicle_dir/vehicle.jpg")
        mock_copy2.assert_any_call("template_dir/01_config.param", "new_vehicle_dir/01_config.param")

    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copy2")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir")
    def test_user_can_skip_copying_vehicle_image_from_template(
        self, mock_isdir, mock_copy2, mock_join, mock_listdir, mock_exists
    ) -> None:
        """
        User can choose not to copy vehicle image file when creating a new vehicle from template.

        GIVEN: A template directory containing a vehicle.jpg file
        WHEN: The user creates a new vehicle with copy_vehicle_image=False
        THEN: The vehicle.jpg file should not be copied to the new vehicle directory
        AND: Other files should still be copied normally
        """
        # Arrange: Set up template directory with vehicle.jpg and other files
        mock_exists.side_effect = lambda path: path in ["template_dir", "new_vehicle_dir"]
        mock_listdir.return_value = ["vehicle.jpg", "01_config.param", "readme.txt"]
        mock_join.side_effect = lambda *args: "/".join(args)
        mock_isdir.return_value = False

        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", None, allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Act: Copy template files with copy_vehicle_image=False
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "template_dir", "new_vehicle_dir", blank_change_reason=False, copy_vehicle_image=False
        )

        # Assert: Vehicle image should not be copied, but other files should be
        assert result == ""  # No error

        # Verify vehicle.jpg was NOT copied
        copy_calls = [call.args for call in mock_copy2.call_args_list]
        vehicle_jpg_calls = [call for call in copy_calls if "vehicle.jpg" in str(call)]
        assert len(vehicle_jpg_calls) == 0, "vehicle.jpg should not be copied when copy_vehicle_image=False"

        # Verify other files were copied
        mock_copy2.assert_any_call("template_dir/01_config.param", "new_vehicle_dir/01_config.param")
        mock_copy2.assert_any_call("template_dir/readme.txt", "new_vehicle_dir/readme.txt")

    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copy2")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir")
    def test_copy_vehicle_image_defaults_to_false(self, mock_isdir, mock_copy2, mock_join, mock_listdir, mock_exists) -> None:
        """
        Vehicle image copying defaults to disabled.

        GIVEN: A template directory containing a vehicle.jpg file
        WHEN: The user creates a new vehicle with copy_vehicle_image=False
        THEN: The vehicle.jpg file should not be copied
        """
        # Arrange: Set up template directory with vehicle.jpg
        mock_exists.side_effect = lambda path: path in ["template_dir", "new_vehicle_dir"]
        mock_listdir.return_value = ["vehicle.jpg", "01_config.param"]
        mock_join.side_effect = lambda *args: "/".join(args)
        mock_isdir.return_value = False

        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", "", allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Act: Copy template files with copy_vehicle_image=False
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "template_dir", "new_vehicle_dir", blank_change_reason=False, copy_vehicle_image=False
        )

        # Assert: No error and vehicle image should not be copied
        assert result == ""  # No error

        # Verify vehicle.jpg was NOT copied
        copy_calls = [call.args for call in mock_copy2.call_args_list]
        vehicle_jpg_calls = [call for call in copy_calls if "vehicle.jpg" in str(call)]
        assert len(vehicle_jpg_calls) == 0, "vehicle.jpg should not be copied when copy_vehicle_image=False"

        # Verify other files were copied
        mock_copy2.assert_any_call("template_dir/01_config.param", "new_vehicle_dir/01_config.param")

    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.exists")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_listdir")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.join")
    @patch("ardupilot_methodic_configurator.backend_filesystem.shutil_copy2")
    @patch("ardupilot_methodic_configurator.backend_filesystem.os_path.isdir")
    def test_copy_vehicle_image_with_no_image_file_present(
        self, mock_isdir, mock_copy2, mock_join, mock_listdir, mock_exists
    ) -> None:
        """
        Vehicle image copying gracefully handles missing vehicle.jpg file.

        GIVEN: A template directory without a vehicle.jpg file
        WHEN: The user creates a new vehicle with copy_vehicle_image=True
        THEN: No error should occur and other files should be copied normally
        """
        # Arrange: Set up template directory without vehicle.jpg
        mock_exists.side_effect = lambda path: path in ["template_dir", "new_vehicle_dir"]
        mock_listdir.return_value = ["01_config.param", "readme.txt"]  # No vehicle.jpg
        mock_join.side_effect = lambda *args: "/".join(args)
        mock_isdir.return_value = False

        lfs = LocalFilesystem(
            "vehicle_dir", "vehicle_type", "", allow_editing_template_files=False, save_component_to_system_templates=False
        )

        # Act: Copy template files with copy_vehicle_image=True (but no vehicle.jpg exists)
        result = lfs.copy_template_files_to_new_vehicle_dir(
            "template_dir", "new_vehicle_dir", blank_change_reason=False, copy_vehicle_image=True
        )

        # Assert: No error and other files copied normally
        assert result == ""  # No error
        mock_copy2.assert_any_call("template_dir/01_config.param", "new_vehicle_dir/01_config.param")
        mock_copy2.assert_any_call("template_dir/readme.txt", "new_vehicle_dir/readme.txt")


def test_merge_forced_or_derived_parameters_comprehensive() -> None:
    """Test merge_forced_or_derived_parameters with various scenarios."""
    lfs = LocalFilesystem(
        "vehicle_dir", "vehicle_type", "", allow_editing_template_files=False, save_component_to_system_templates=False
    )
    test_file = "test_file"

    # Test 1: Empty input parameters
    lfs.file_parameters = {test_file: {"PARAM1": Par(1.0, "original")}}
    assert lfs.merge_forced_or_derived_parameters(test_file, {}, []) is False
    assert len(lfs.file_parameters[test_file]) == 1

    # Test 2: Value change within tolerance
    lfs.file_parameters = {test_file: {"PARAM1": Par(1.0, "original")}}
    new_params = {test_file: {"PARAM1": Par(1.0001, "new")}}
    fc_parameters = ["PARAM1"]
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, fc_parameters) is False
    assert abs(lfs.file_parameters[test_file]["PARAM1"].value - 1.0) <= 1e-08 + (1e-03 * abs(1.0))

    # Test 3: Value change outside tolerance
    lfs.file_parameters = {test_file: {"PARAM1": Par(1.0, "original")}}
    new_params = {test_file: {"PARAM1": Par(1.5, "new")}}
    fc_parameters = ["PARAM1"]
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, fc_parameters) is True
    assert lfs.file_parameters[test_file]["PARAM1"].value == 1.5

    # Test 4: Multiple parameters
    lfs.file_parameters = {test_file: {"PARAM1": Par(1.0, "original1"), "PARAM2": Par(2.0, "original2")}}
    new_params = {test_file: {"PARAM1": Par(1.5, "new1"), "PARAM2": Par(2.0, "new2"), "PARAM3": Par(3.0, "new3")}}
    fc_parameters = ["PARAM1", "PARAM2", "PARAM3"]
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, fc_parameters) is True
    assert len(lfs.file_parameters[test_file]) == 3

    # Test 5: FC parameter filtering
    lfs.file_parameters = {test_file: {}}
    new_params = {test_file: {"PARAM1": Par(1.0, "new1"), "PARAM2": Par(2.0, "new2")}}
    fc_parameters = ["PARAM1"]  # Only PARAM1 exists in FC
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, fc_parameters) is True
    assert "PARAM1" in lfs.file_parameters[test_file]
    assert "PARAM2" not in lfs.file_parameters[test_file]

    # Test 6: Different file keys
    lfs.file_parameters = {"other_file": {}}
    new_params = {test_file: {"PARAM1": Par(1.0, "new")}}
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, []) is False
    assert len(lfs.file_parameters["other_file"]) == 0

    # Test 7: Empty FC parameters list (should add all params)
    lfs.file_parameters = {test_file: {}}
    new_params = {test_file: {"PARAM1": Par(1.0, "new")}}
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, []) is True
    assert "PARAM1" in lfs.file_parameters[test_file]

    # Test 8: None FC parameters list (should add all params)
    lfs.file_parameters = {test_file: {}}
    new_params = {test_file: {"PARAM1": Par(1.0, "new")}}
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, None) is True
    assert "PARAM1" in lfs.file_parameters[test_file]

    # Test 9: Comment overwrite
    original_param = Par(1.0, "original comment")
    lfs.file_parameters = {test_file: {"PARAM1": original_param}}
    new_params = {test_file: {"PARAM1": Par(1.5, "new comment")}}
    fc_parameters = ["PARAM1"]
    assert lfs.merge_forced_or_derived_parameters(test_file, new_params, fc_parameters) is True
    assert lfs.file_parameters[test_file]["PARAM1"].comment == "new comment"


def test_merge_forced_or_derived_parameters_none_parameters() -> None:
    """Test merge_forced_or_derived_parameters handles None parameters."""
    lfs = LocalFilesystem(
        "vehicle_dir", "vehicle_type", "", allow_editing_template_files=False, save_component_to_system_templates=False
    )
    test_file = "test.json"
    lfs.file_parameters = {test_file: {}}  # Test with empty dict instead of None (None is not valid type)
    lfs.merge_forced_or_derived_parameters(test_file, {}, [])
    assert lfs.file_parameters[test_file] == {}

    # Test with empty dict
    lfs.merge_forced_or_derived_parameters(test_file, {}, [])
    assert lfs.file_parameters[test_file] == {}


if __name__ == "__main__":
    unittest.main()
