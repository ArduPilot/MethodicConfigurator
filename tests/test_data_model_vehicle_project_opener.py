#!/usr/bin/env python3

"""
Behavior-driven tests for vehicle project opening data model.

This file contains comprehensive BDD tests for the VehicleProjectOpener class
following the project's testing guidelines and behavior-driven development principles.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo
from ardupilot_methodic_configurator.data_model_vehicle_project import VehicleProjectManager
from ardupilot_methodic_configurator.data_model_vehicle_project_opener import (
    VehicleProjectNotFoundError,
    VehicleProjectOpener,
    VehicleProjectOpenError,
)

_TEMPLATE_COMPONENTS = (
    Path(__file__).parents[1]
    / "ardupilot_methodic_configurator"
    / "vehicle_templates"
    / "ArduCopter"
    / "empty_4.6.x"
    / "vehicle_components.json"
)


def _write_project(directory: Path, vehicle_type: str, parameter: str, *, record_vehicle_type: bool = True) -> None:
    """Write a real project whose metadata can be loaded without a network connection."""
    directory.mkdir(parents=True, exist_ok=True)
    components = json.loads(_TEMPLATE_COMPONENTS.read_text(encoding="utf-8"))
    firmware = components["Components"]["Flight Controller"]["Firmware"]
    if record_vehicle_type:
        firmware["Type"] = vehicle_type
    else:
        firmware.pop("Type", None)
    (directory / "vehicle_components.json").write_text(json.dumps(components), encoding="utf-8")
    (directory / "01_project.param").write_text(f"{parameter},1\n", encoding="utf-8")
    (directory / "apm.pdef.xml").write_text(
        f'<paramfile><param name="{vehicle_type}:{parameter}" humanName="{parameter}"/></paramfile>',
        encoding="utf-8",
    )


@pytest.mark.parametrize("open_last", [False, True], ids=["directory", "history"])
@pytest.mark.parametrize(
    ("damage", "error_type", "feedback"),
    [
        (
            "missing-components",
            VehicleProjectNotFoundError,
            "Invalid Vehicle Directory Selected: Selected directory must contain a vehicle_components.json file.",
        ),
        (
            "missing-parameters",
            VehicleProjectNotFoundError,
            "No parameter files found: No intermediate parameter files found in the selected directory: {directory}",
        ),
        ("invalid-components", VehicleProjectOpenError, "vehicle_components.json"),
        ("invalid-format-version", VehicleProjectOpenError, "Format version"),
        ("invalid-firmware-version", VehicleProjectOpenError, "firmware version"),
        ("invalid-xml", VehicleProjectOpenError, "Fatal error reading parameter files"),
    ],
)
def test_failed_open_preserves_the_active_project_and_can_be_retried(
    tmp_path: Path, open_last: bool, damage: str, error_type: type[VehicleProjectOpenError], feedback: str
) -> None:
    """
    Keep the last successful project until the next one loads.

    GIVEN: A Copter project is open and the selected Plane project cannot load.
    WHEN: The user opens the Plane project, repairs it, and tries again.
    THEN: The first attempt keeps the Copter active; only the successful attempt updates history and loads Plane data.
    """
    current_dir = tmp_path / "current"
    target_dir = tmp_path / "target"
    _write_project(current_dir, "ArduCopter", "CURRENT_PARAM")
    _write_project(target_dir, "ArduPlane", "TARGET_PARAM")
    filesystem = LocalFilesystem(str(current_dir), "ArduCopter", "", False, False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem)
    open_project = manager.open_last_vehicle_directory if open_last else manager.open_vehicle_directory
    if damage == "missing-components":
        (target_dir / "vehicle_components.json").unlink()
    elif damage == "missing-parameters":
        (target_dir / "01_project.param").unlink()
    elif damage == "invalid-components":
        (target_dir / "vehicle_components.json").write_text("{invalid", encoding="utf-8")
    elif damage in {"invalid-format-version", "invalid-firmware-version"}:
        component_path = target_dir / "vehicle_components.json"
        components = json.loads(component_path.read_text(encoding="utf-8"))
        if damage == "invalid-format-version":
            components["Format version"] = "2"
        else:
            components["Components"]["Flight Controller"]["Firmware"]["Version"] = 47
        component_path.write_text(json.dumps(components), encoding="utf-8")
    else:
        (target_dir / "apm.pdef.xml").write_text("<invalid", encoding="utf-8")

    with patch.object(manager, "store_recently_used_vehicle_dir") as store_recent:
        with pytest.raises(error_type) as result:
            open_project(str(target_dir))
        assert feedback.format(directory=target_dir) in f"{result.value.title}: {result.value.message}"
        assert manager.get_vehicle_directory() == str(current_dir)
        assert filesystem.vehicle_type == "ArduCopter"
        assert filesystem.configuration_steps_filename == "configuration_steps_ArduCopter.json"
        assert "CURRENT_PARAM" in filesystem.file_parameters["01_project.param"]
        assert "CURRENT_PARAM" in filesystem.doc_dict
        assert filesystem.get_fc_fw_type_from_vehicle_components_json() == "ArduCopter"
        store_recent.assert_not_called()

        _write_project(target_dir, "ArduPlane", "TARGET_PARAM")
        assert open_project(str(target_dir)) == str(target_dir)
        assert manager.get_vehicle_directory() == str(target_dir)
        assert filesystem.vehicle_type == "ArduPlane"
        assert "TARGET_PARAM" in filesystem.file_parameters["01_project.param"]
        assert "CURRENT_PARAM" not in filesystem.doc_dict
        store_recent.assert_called_once_with(str(target_dir))


@pytest.mark.parametrize("open_last", [False, True], ids=["directory", "history"])
@pytest.mark.parametrize("has_saved_type", [True, False], ids=["saved-type", "no-saved-type"])
def test_offline_chooser_uses_saved_vehicle_type_before_fallback(
    tmp_path: Path, open_last: bool, has_saved_type: bool
) -> None:
    """
    Use the project's saved type when opening offline.

    GIVEN: A saved Rover project with a Copter fallback, or an untyped Plane project with a Plane fallback.
    WHEN: The user opens the project offline from the directory or history and later reopens without a fallback.
    THEN: Both opens use the project's own steps and keep its metadata.
    """
    expected_type = "Rover" if has_saved_type else "ArduPlane"
    fallback_type = "ArduCopter" if has_saved_type else "ArduPlane"
    _write_project(tmp_path, expected_type, "PROJECT_PARAM", record_vehicle_type=has_saved_type)
    step_filename = "05_board_orientation.param" if has_saved_type else "01_project.param"
    if has_saved_type:
        (tmp_path / "01_project.param").rename(tmp_path / step_filename)
    xml_path = tmp_path / "apm.pdef.xml"
    original_xml = xml_path.read_bytes()
    filesystem = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem, fallback_vehicle_type=fallback_type)
    open_project = manager.open_last_vehicle_directory if open_last else manager.open_vehicle_directory
    reopened = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003

    with (
        patch.object(manager, "store_recently_used_vehicle_dir"),
        patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url") as download,
    ):
        assert open_project(str(tmp_path)) == str(tmp_path)
        VehicleProjectOpener(reopened).open_vehicle_directory(str(tmp_path))

    for opened in (filesystem, reopened):
        assert opened.configuration_steps_filename == f"configuration_steps_{expected_type}.json"
        assert step_filename in opened.file_parameters
        assert "PROJECT_PARAM" in opened.doc_dict
    assert xml_path.read_bytes() == original_xml
    download.assert_not_called()


def test_open_reports_parameter_read_error_with_its_cause(tmp_path: Path) -> None:
    """
    Preserve the reason a project's parameter files could not be read.

    GIVEN: A local project that encounters an I/O failure during loading.
    WHEN: The user opens the project.
    THEN: The error includes a title and the underlying I/O failure.
    """
    _write_project(tmp_path, "ArduCopter", "PROJECT_PARAM")
    filesystem = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)
    read_error = OSError("permission denied while reading parameters")

    with (
        patch.object(filesystem, "load_vehicle_project", side_effect=read_error),
        pytest.raises(VehicleProjectOpenError) as result,
    ):
        opener.open_vehicle_directory(str(tmp_path))

    assert result.value.title == "Fatal error reading parameter files"
    assert result.value.message == "Fatal error reading parameter files: permission denied while reading parameters"
    assert str(result.value) == result.value.message
    assert result.value.__cause__ is read_error


@pytest.mark.parametrize("open_last", [False, True], ids=["directory", "history"])
@pytest.mark.parametrize(("vehicle_type", "version"), [("ArduCopter", "4.6.3"), ("ArduRover", "4.7.2")])
def test_open_restores_missing_step_files_from_legacy_project(
    tmp_path: Path, open_last: bool, vehicle_type: str, version: str
) -> None:
    """
    Allow migration to recover a project with missing step files.

    GIVEN: A version-one project has its component metadata and all step files are missing.
    WHEN: The user opens it from the directory or history.
    THEN: Migration restores the step files and opening activates the recovered project.
    """
    target_dir = tmp_path / "legacy"
    _write_project(target_dir, vehicle_type, "LEGACY_PARAM")
    (target_dir / "01_project.param").unlink()
    component_path = target_dir / "vehicle_components.json"
    components = json.loads(component_path.read_text(encoding="utf-8"))
    components["Format version"] = 1
    components["Components"]["Flight Controller"]["Firmware"]["Version"] = version
    component_path.write_text(json.dumps(components), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem)
    open_project = manager.open_last_vehicle_directory if open_last else manager.open_vehicle_directory

    templates_root = _TEMPLATE_COMPONENTS.parents[2]
    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(templates_root)),
        patch.object(manager, "store_recently_used_vehicle_dir") as store_recent,
    ):
        assert open_project(str(target_dir)) == str(target_dir)

    assert filesystem.file_parameters
    assert json.loads(component_path.read_text(encoding="utf-8"))["Format version"] == 2
    store_recent.assert_called_once_with(str(target_dir))


@pytest.mark.parametrize("has_canonical_gnss", [False, True], ids=["legacy-gnss", "both-gnss-keys"])
def test_open_restores_missing_steps_from_historical_components(tmp_path: Path, *, has_canonical_gnss: bool) -> None:
    """
    Recover a project with the component fields written by an older release.

    GIVEN: The June 2024 Chimera7 document contains a legacy GNSS key and a numeric propeller model.
    WHEN: The user opens the project with its step files missing.
    THEN: The project opens with restored steps, preferring the canonical GNSS record if present.
    """
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    # Chimera7 vehicle_components.json from ca4a3d66.
    historical_document = Path(__file__).with_name("fixtures") / "chimera7_2024_06_vehicle_components.json"
    original = json.loads(historical_document.read_bytes())
    gnss = original["Components"]["GNSS receiver"]
    if has_canonical_gnss:
        gnss = {**gnss, "Notes": "Updated receiver configuration"}
        original["Components"]["GNSS Receiver"] = gnss
    component_path.write_text(json.dumps(original), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    with patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert "18_gnss.param" in filesystem.file_parameters
    migrated = json.loads(component_path.read_text(encoding="utf-8"))
    assert migrated["Format version"] == 2
    assert migrated["Components"]["GNSS Receiver"] == gnss
    assert "GNSS receiver" not in migrated["Components"]
    assert migrated["Components"]["Propellers"]["Product"]["Model"] == "7040"


@pytest.mark.parametrize("capacity", [None, "", "  "], ids=["missing", "empty", "whitespace"])
def test_open_restores_missing_steps_with_early_template_specifications(tmp_path: Path, capacity: str | None) -> None:
    """
    Recover a project with specifications written by early templates.

    GIVEN: A step-less format 1 project with the numeric strings and unset capacity of early editors.
    WHEN: The user opens the project.
    THEN: The project restores its steps and saves numeric specifications with the default capacity.
    """
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    original = json.loads(component_path.read_text(encoding="utf-8"))
    original["Format version"] = 1
    components = original["Components"]
    components["Battery"]["Specifications"] = {
        "Volt per cell max": "4.2",
        "Volt per cell low": "3.8",
        "Volt per cell crit": "3.6",
        "Number of cells": "4",
    }
    if capacity is not None:
        components["Battery"]["Specifications"]["Capacity mAh"] = capacity
    components["Motors"]["Specifications"] = {"Poles": "14"}
    components["Propellers"]["Specifications"] = {"Diameter_inches": "3"}
    component_path.write_text(json.dumps(original), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    with patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert "18_gnss.param" in filesystem.file_parameters
    migrated = json.loads(component_path.read_text(encoding="utf-8"))
    assert migrated["Format version"] == 2
    components = migrated["Components"]
    assert components["Battery"]["Specifications"] == {
        "Volt per cell max": 4.2,
        "Volt per cell low": 3.8,
        "Volt per cell crit": 3.6,
        "Number of cells": 4,
        "Capacity mAh": 0,
    }
    assert components["Motors"]["Specifications"] == {"Poles": 14}
    assert components["Propellers"]["Specifications"] == {"Diameter_inches": 3.0}


@pytest.mark.parametrize(
    ("field_path", "value", "expected"),
    [
        (("Flight Controller", "Specifications", "MCU Series"), 743, "743"),
        (("Flight Controller", "Specifications", "MCU Series"), True, None),
        (("RC Receiver", "Firmware", "Type"), 7, "7"),
        (("Telemetry", "Firmware", "Type"), 915.5, "915.5"),
        (("RC Receiver", "Firmware", "Type"), True, None),
        (("Flight Controller", "Firmware", "Type"), 7, None),
        (("Battery", "Specifications", "Number of cells"), "", None),
    ],
)
def test_step_restoration_validates_legacy_field_types(
    tmp_path: Path, field_path: tuple[str, str, str], value: str | float, expected: str | None
) -> None:
    """Restore numeric legacy text fields while rejecting invalid types without changing the project."""
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    path = tmp_path / "vehicle_components.json"
    original = json.loads(path.read_text(encoding="utf-8"))
    original["Format version"] = 1
    component, section, field = field_path
    original["Components"][component].setdefault(section, {})[field] = value
    path.write_text(json.dumps(original), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    with patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])):
        opener = VehicleProjectOpener(filesystem)
        if expected is None:
            with pytest.raises(VehicleProjectOpenError):
                opener.open_vehicle_directory(str(tmp_path))
            assert not list(tmp_path.glob("*.param"))
            assert json.loads(path.read_text(encoding="utf-8")) == original
            return
        opener.open_vehicle_directory(str(tmp_path))

    assert "18_gnss.param" in filesystem.file_parameters
    assert json.loads(path.read_text(encoding="utf-8"))["Components"][component][section][field] == expected


@pytest.mark.parametrize(("notes", "expected"), [(123456, "123456"), (12.5, "12.5")])
def test_open_restores_missing_steps_with_numeric_legacy_notes(tmp_path: Path, notes: float, expected: str) -> None:
    """
    Recover notes that an older component editor stored as numbers.

    GIVEN: A format 1 project has numeric notes and no step files.
    WHEN: The user opens the project.
    THEN: The missing steps are restored and the notes are saved as text.
    """
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    original = json.loads(component_path.read_text(encoding="utf-8"))
    original["Format version"] = 1
    original["Components"]["Flight Controller"]["Notes"] = notes
    component_path.write_text(json.dumps(original), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    with patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert "18_gnss.param" in filesystem.file_parameters
    migrated = json.loads(component_path.read_text(encoding="utf-8"))
    assert migrated["Format version"] == 2
    assert migrated["Components"]["Flight Controller"]["Notes"] == expected


@pytest.mark.parametrize(
    ("blank_field", "populated_field", "blank_value"),
    [("TOW max Kg", "TOW min Kg", ""), ("TOW min Kg", "TOW max Kg", " \t")],
    ids=["blank-maximum", "whitespace-minimum"],
)
def test_open_restores_missing_steps_with_blank_legacy_takeoff_weight(
    tmp_path: Path, blank_field: str, populated_field: str, blank_value: str
) -> None:
    """
    Recover projects whose old editor saved an unset takeoff weight as text.

    GIVEN: A format 1 project has one blank takeoff weight, one numeric weight, and no step files.
    WHEN: The user opens the project.
    THEN: The missing steps are restored and only the numeric weight is saved.
    """
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    original = json.loads(component_path.read_text(encoding="utf-8"))
    original["Format version"] = 1
    original["Components"]["Frame"]["Specifications"] = {blank_field: blank_value, populated_field: 0.6}
    component_path.write_text(json.dumps(original), encoding="utf-8")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    with patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert "18_gnss.param" in filesystem.file_parameters
    migrated = json.loads(component_path.read_text(encoding="utf-8"))
    assert migrated["Format version"] == 2
    assert migrated["Components"]["Frame"]["Specifications"] == {populated_field: 0.6}


def test_restoration_refuses_incomplete_components_replaced_before_migration(tmp_path: Path) -> None:
    """
    Check the component document used to restore steps.

    GIVEN: A step-less project whose complete component document is replaced during opening.
    WHEN: The replacement contains only a firmware version.
    THEN: Opening refuses the replacement and leaves the directory untouched.
    """
    _write_project(tmp_path, "ArduCopter", "LEGACY_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    components = json.loads(component_path.read_text(encoding="utf-8"))
    components["Format version"] = 1
    component_path.write_text(json.dumps(components), encoding="utf-8")
    replacement = json.dumps({"Format version": 1, "Components": {"Flight Controller": {"Firmware": {"Version": "4.6.3"}}}})
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003

    is_read_only_template = filesystem.is_read_only_template

    def replace_before_migration(vehicle_dir: str) -> bool:
        component_path.write_text(replacement, encoding="utf-8")
        return is_read_only_template(vehicle_dir)

    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])),
        patch.object(filesystem, "is_read_only_template", side_effect=replace_before_migration),
        pytest.raises(VehicleProjectNotFoundError, match="Validation error"),
    ):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["apm.pdef.xml", "vehicle_components.json"]
    assert component_path.read_text(encoding="utf-8") == replacement


@pytest.mark.parametrize("auxiliary_file", [None, "00_default.param", "01_ignore_readonly.param"])
def test_migration_can_be_retried_after_user_restores_steps(tmp_path: Path, auxiliary_file: str | None) -> None:
    """
    Preserve the precedence of configuration steps restored by the user.

    GIVEN: A project uses the legacy GNSS key, no template can restore its steps, and it may have an auxiliary file.
    WHEN: The user tries to open it, restores their steps, then reopens it.
    THEN: The refused open leaves format 1 pending without a new inventory.
    AND: The retry saves the canonical GNSS key and preserves the later step's parameter value.
    """
    _write_project(tmp_path, "ArduCopter", "PROJECT_PARAM")
    (tmp_path / "01_project.param").unlink()
    component_path = tmp_path / "vehicle_components.json"
    components = json.loads(component_path.read_text(encoding="utf-8"))
    components["Format version"] = 1
    components["Components"]["Flight Controller"]["Firmware"]["Version"] = ""
    gnss = components["Components"].pop("GNSS Receiver")
    components["Components"]["GNSS receiver"] = gnss
    component_path.write_text(json.dumps(components), encoding="utf-8")
    if auxiliary_file:
        (tmp_path / auxiliary_file).write_text("FENCE_ACTION,1\n", encoding="utf-8")
    filesystem = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003
    opener = VehicleProjectOpener(filesystem)

    with pytest.raises(VehicleProjectNotFoundError, match="No intermediate parameter files found"):
        opener.open_vehicle_directory(str(tmp_path))

    assert json.loads(component_path.read_text(encoding="utf-8"))["Format version"] == 1
    assert not (tmp_path / ".migration-v1-to-v2.json").exists()
    (tmp_path / "14_mp_setup_mandatory_hardware.param").write_text("FENCE_ACTION,3\n", encoding="utf-8")
    safety_step = tmp_path / "24_safety_setup.param"
    safety_step.write_text("FENCE_ACTION,4\n", encoding="utf-8")

    opener.open_vehicle_directory(str(tmp_path))

    migrated = json.loads(component_path.read_text(encoding="utf-8"))
    assert migrated["Format version"] == 2
    assert migrated["Components"]["GNSS Receiver"] == gnss
    assert "GNSS receiver" not in migrated["Components"]
    assert filesystem.file_parameters[safety_step.name]["FENCE_ACTION"].value == 4


@pytest.mark.parametrize("open_last", [False, True], ids=["directory", "history"])
def test_open_allows_project_in_unrelated_directory_named_vehicle_templates(tmp_path: Path, open_last: bool) -> None:
    """
    Allow projects in an unrelated directory named vehicle_templates.

    GIVEN: A local project is outside the configured template root.
    WHEN: The user opens it with template editing disabled.
    THEN: Opening succeeds even though a parent has the same name as the bundled template directory.
    """
    target_dir = tmp_path / "vehicle_templates" / "project"
    _write_project(target_dir, "ArduCopter", "PROJECT_PARAM")
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem)
    open_project = manager.open_last_vehicle_directory if open_last else manager.open_vehicle_directory

    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(tmp_path / "installed_templates")),
        patch.object(manager, "store_recently_used_vehicle_dir"),
    ):
        assert open_project(str(target_dir)) == str(target_dir)

    assert "PROJECT_PARAM" in filesystem.file_parameters["01_project.param"]


@pytest.mark.parametrize("open_last", [False, True], ids=["directory", "history"])
def test_template_requires_permission_regardless_of_how_it_is_opened(tmp_path: Path, open_last: bool) -> None:
    """
    Respect the template editing option for both project chooser actions.

    GIVEN: A valid bundled template and editing is disabled.
    WHEN: The user selects the template directly or from history.
    THEN: The opener refuses it until editing is enabled.
    """
    templates_root = tmp_path / "installed_templates"
    target_dir = templates_root / "project"
    _write_project(target_dir, "ArduCopter", "TEMPLATE_PARAM")
    filesystem = LocalFilesystem(str(tmp_path), "ArduCopter", "", False, False, load_project=False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem)
    open_project = manager.open_last_vehicle_directory if open_last else manager.open_vehicle_directory

    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(templates_root)),
        patch.object(manager, "store_recently_used_vehicle_dir"),
    ):
        with pytest.raises(VehicleProjectOpenError, match="Please do not edit") as result:
            open_project(str(target_dir))
        assert result.value.title == "Invalid Vehicle Directory Selected"
        assert manager.get_vehicle_directory() == str(tmp_path)

        filesystem.allow_editing_template_files = True
        assert open_project(str(target_dir)) == str(target_dir)
        assert "TEMPLATE_PARAM" in filesystem.file_parameters["01_project.param"]


@pytest.mark.parametrize("data", [{}, {"Components": {}}, {"Components": {"Flight Controller": {}}}])
def test_empty_component_data_without_steps_is_left_untouched(tmp_path: Path, data: dict) -> None:
    """
    Reject directories without usable component data or steps.

    GIVEN: A directory has an empty component file and no step files.
    WHEN: The user tries to open it.
    THEN: No step files are restored and the original file is unchanged.
    """
    path = tmp_path / "vehicle_components.json"
    original = json.dumps(data)
    path.write_text(original, encoding="utf-8")
    filesystem = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003

    with pytest.raises(VehicleProjectNotFoundError):
        VehicleProjectOpener(filesystem).open_vehicle_directory(str(tmp_path))

    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == original


def test_step_restoration_refuses_incomplete_legacy_components(tmp_path: Path) -> None:
    """GIVEN only a firmware version WHEN opening a legacy project THEN no steps or version markers are written."""
    _write_project(tmp_path, "ArduCopter", "PROJECT_PARAM", record_vehicle_type=False)
    (tmp_path / "01_project.param").unlink()
    path = tmp_path / "vehicle_components.json"
    original = json.dumps({"Format version": 1, "Components": {"Flight Controller": {"Firmware": {"Version": "4.6.3"}}}})
    path.write_text(original, encoding="utf-8")
    filesystem = LocalFilesystem(None, "", "", False, False, load_project=False)  # noqa: FBT003

    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])),
        pytest.raises(VehicleProjectOpenError, match="Validation error"),
    ):
        VehicleProjectOpener(filesystem, fallback_vehicle_type="ArduCopter").open_vehicle_directory(str(tmp_path))

    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["apm.pdef.xml", "vehicle_components.json"]
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("step_files_missing", [False, True], ids=["with-steps", "without-steps"])
def test_connected_plane_identifies_an_untyped_project_for_future_offline_opens(
    tmp_path: Path, step_files_missing: bool
) -> None:
    """
    Restore Plane steps and remember the vehicle type even at the existing firmware version.

    GIVEN: A Plane project records its firmware version but has no Type.
    WHEN: The user opens it with a Plane controller and then reopens offline.
    THEN: Both sessions use Plane steps and the cached Plane metadata.
    """
    _write_project(tmp_path, "ArduPlane", "PLANE_PARAM")
    component_path = tmp_path / "vehicle_components.json"
    components = json.loads(component_path.read_text(encoding="utf-8"))
    components["Components"]["Flight Controller"]["Firmware"] = {"Version": "4.7.2"}
    components["Parameter metadata firmware version"] = "4.7.2"
    if step_files_missing:
        components["Format version"] = 1
        (tmp_path / "01_project.param").unlink()
    component_path.write_text(json.dumps(components), encoding="utf-8")
    xml_path = tmp_path / "apm.pdef.xml"
    original_xml = xml_path.read_bytes()

    info = FlightControllerInfo()
    info.firmware_type = "ArduPlane"
    controller = MagicMock(master=object(), info=info, fc_parameters={})
    connected = LocalFilesystem(str(tmp_path), "", "4.7.2", False, False, load_project=False)  # noqa: FBT003
    offline = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003
    with (
        patch.object(ProgramSettings, "get_templates_base_dir", return_value=str(_TEMPLATE_COMPONENTS.parents[2])),
        patch("ardupilot_methodic_configurator.annotate_params.download_file_from_url") as download,
    ):
        if step_files_missing:
            with pytest.raises(VehicleProjectNotFoundError):
                VehicleProjectOpener(offline).open_vehicle_directory(str(tmp_path))
            assert json.loads(component_path.read_text(encoding="utf-8"))["Format version"] == 1

        VehicleProjectOpener(connected, controller).open_vehicle_directory(str(tmp_path))
        VehicleProjectOpener(offline).open_vehicle_directory(str(tmp_path))

    saved = json.loads(component_path.read_text(encoding="utf-8"))
    assert saved["Format version"] == 2
    assert saved["Components"]["Flight Controller"]["Firmware"] == {"Type": "ArduPlane", "Version": "4.7.2"}
    assert "Parameter files firmware version" not in saved
    for filesystem in (connected, offline):
        assert filesystem.vehicle_type == "ArduPlane"
        assert filesystem.configuration_steps_filename == "configuration_steps_ArduPlane.json"
        assert filesystem.file_parameters
        assert "PLANE_PARAM" in filesystem.doc_dict
    assert xml_path.read_bytes() == original_xml
    download.assert_not_called()


def test_open_last_reports_when_no_project_has_been_opened(tmp_path: Path) -> None:
    """
    Explain why Open Last cannot proceed without history.

    GIVEN: The user has no previous project.
    WHEN: They try to open the last project.
    THEN: They are asked to select a directory.
    """
    filesystem = LocalFilesystem(str(tmp_path), "", "", False, False, load_project=False)  # noqa: FBT003
    manager = VehicleProjectManager(filesystem)

    with pytest.raises(VehicleProjectNotFoundError, match="Please select a directory manually") as result:
        manager.open_last_vehicle_directory("")

    assert result.value.title == "No Last Vehicle Directory Found"
