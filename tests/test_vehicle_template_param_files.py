#!/usr/bin/env python3

r"""
Tests for vehicle template parameter file structure and content validity.

Each vehicle template subdirectory must contain parameter files whose names follow the
``\d\d_*.param`` convention with two-digit numeric prefixes that:

- Are monotonically increasing (no number used twice, prefixes within the format's range)
- Respect reserved step numbers for their format and vehicle type
- Contain valid content (parseable, no intra-file duplicate parameter names)

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import re
from pathlib import Path

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_parameter_upgrade import PARAM_UPGRADE_DICT_47

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TEMPLATES_ROOT = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "vehicle_templates"

# Two-digit prefix pattern for parameter files
_NUMBERED_PARAM_RE = re.compile(r"^(\d{2})_.+\.param$")

# Reserved prefixes for formats 0/1.
# 01 and 58 are reserved / never used. 59 is reserved outside ArduPlane,
# where it is used by the range-finder step in the empty template.
ALWAYS_ABSENT: frozenset[int] = frozenset({1, 58, 59})

# Prefixes with a vehicle-specific exception to ALWAYS_ABSENT.
VEHICLE_SPECIFIC_PREFIXES: dict[int, str] = {59: "ArduPlane"}

# Valid range for numeric prefixes
PREFIX_MIN = 0
PREFIX_MAX = 66
PREFIX_MAX_V2 = 70


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _collect_leaf_template_dirs() -> list[Path]:
    r"""Return every leaf directory under TEMPLATES_ROOT that contains at least one ``\d\d_*.param`` file."""
    leaves: list[Path] = []
    for candidate in sorted(TEMPLATES_ROOT.rglob("*")):
        if not candidate.is_dir():
            continue
        param_files = [f for f in candidate.iterdir() if f.is_file() and _NUMBERED_PARAM_RE.match(f.name)]
        if param_files:
            leaves.append(candidate)
    return leaves


def _numbered_param_files(template_dir: Path) -> list[tuple[int, Path]]:
    r"""Return a sorted list of ``(prefix_number, file_path)`` for all ``\d\d_*.param`` files in *template_dir*."""
    result: list[tuple[int, Path]] = []
    for f in template_dir.iterdir():
        if not f.is_file():
            continue
        m = _NUMBERED_PARAM_RE.match(f.name)
        if m:
            result.append((int(m.group(1)), f))
    return sorted(result, key=lambda t: t[0])


@pytest.fixture(name="template_format_version")
def read_template_format_version(template_dir: Path) -> int:
    """Read the template format independently of the application's migration target."""
    with (template_dir / "vehicle_components.json").open(encoding="utf-8-sig") as components_file:
        return int(json.load(components_file).get("Format version", 0))


# ---------------------------------------------------------------------------
# Parametrize over template directories
# ---------------------------------------------------------------------------

_LEAF_DIRS = _collect_leaf_template_dirs()
_LEAF_IDS = [d.relative_to(TEMPLATES_ROOT).as_posix() for d in _LEAF_DIRS]

# Template directories whose duplicate-prefix issues are known and not yet fixed.
_KNOWN_DUPLICATE_PREFIX_TEMPLATES: frozenset[str] = frozenset()


@pytest.mark.parametrize(
    ("template_name", "parameter_name", "expected_value", "obsolete_name"),
    [
        ("normal_plane", "ARMING_CHECK", 1, "ARMING_SKIPCHK"),
        ("empty_4.7.x", "ARMING_SKIPCHK", 0, "ARMING_CHECK"),
    ],
)
@pytest.mark.parametrize("step_name", ["24_safety_setup.param", "61_analytical_pid_optimization.param"])
def test_generic_plane_arming_check_templates_match_firmware(
    template_name: str, parameter_name: str, expected_value: int, obsolete_name: str, step_name: str
) -> None:
    """Each firmware template uses only its supported all-checks parameter."""
    parameters = ParDict.from_file(str(TEMPLATES_ROOT / "ArduPlane" / template_name / step_name))

    assert parameters[parameter_name].value == expected_value
    assert obsolete_name not in parameters


@pytest.mark.parametrize(
    ("parameter_name", "expected_value", "obsolete_name"),
    [("ARMING_CHECK", 1, "ARMING_SKIPCHK"), ("ARMING_SKIPCHK", 0, "ARMING_CHECK")],
)
@pytest.mark.parametrize("step_name", ["24_safety_setup.param", "61_analytical_pid_optimization.param"])
def test_plane_arming_check_forcing_uses_available_fc_parameter(
    parameter_name: str, expected_value: int, obsolete_name: str, step_name: str
) -> None:
    """The real forced-parameter evaluator selects only the FC-supported name and value."""
    configuration_file = TEMPLATES_ROOT.parent / "configuration_steps_ArduPlane.json"
    step = json.loads(configuration_file.read_text(encoding="utf-8"))["steps"][step_name]
    configuration_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")

    error = configuration_steps.compute_parameters(
        step_name, step, "forced", {"fc_parameters": {parameter_name: expected_value}}
    )

    assert error == ""
    forced = configuration_steps.forced_parameters[step_name]
    assert forced[parameter_name].value == expected_value
    assert obsolete_name not in forced
    if step_name == "61_analytical_pid_optimization.param":
        assert forced["Q_A_RATE_FF_ENAB"].value == 1
        assert forced["SID_AXIS"].value == 0
        assert set(forced) == {parameter_name, "Q_A_RATE_FF_ENAB", "SID_AXIS"}


@pytest.mark.parametrize("template_name", ["normal_plane", "empty_4.7.x"])
def test_generic_plane_step_23_does_not_override_accel_filter(template_name: str) -> None:
    """Generic Plane templates leave the Step 13 10 Hz setting in place during Step 23."""
    template_dir = TEMPLATES_ROOT / "ArduPlane" / template_name
    initial = ParDict.from_file(str(template_dir / "13_initial_atc.param"))
    general = ParDict.from_file(str(template_dir / "23_general_configuration.param"))

    assert initial["INS_ACCEL_FILTER"].value == 10
    assert "INS_ACCEL_FILTER" not in general
    assert set(general) == {"BRD_RTC_TZ_MIN", "INS_POS1_X", "INS_POS1_Y", "SCHED_LOOP_RATE", "SCR_ENABLE"}
    assert general["SCHED_LOOP_RATE"].value == 50
    assert general["SCR_ENABLE"].value == (1 if template_name == "normal_plane" else 0)


def test_plane_step_13_still_forces_10_hz_accel_filter() -> None:
    """The configuration-step rule that establishes the Plane accelerometer cutoff remains unchanged."""
    configuration_file = TEMPLATES_ROOT.parent / "configuration_steps_ArduPlane.json"
    step = json.loads(configuration_file.read_text(encoding="utf-8"))["steps"]["13_initial_atc.param"]

    assert step["forced_parameters"]["INS_ACCEL_FILTER"]["New Value"] == "10"


@pytest.mark.parametrize("template_name", ["normal_plane", "empty_4.7.x"])
def test_generic_plane_compounded_steps_keep_10_hz_accel_filter(template_name: str) -> None:
    """Compounding actual template files retains the initial accelerometer-filter setting."""
    template_dir = TEMPLATES_ROOT / "ArduPlane" / template_name
    filesystem = LocalFilesystem(
        str(template_dir),
        "ArduPlane",
        "4.7.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.file_parameters = filesystem.read_params_from_files()

    compounded, _first_step = filesystem.compound_params()

    assert compounded["INS_ACCEL_FILTER"].value == 10


def test_saved_plane_project_can_retain_its_own_accel_filter(tmp_path: Path) -> None:
    """A saved project's later filter value remains authoritative when its files are compounded."""
    (tmp_path / "13_initial_atc.param").write_text("INS_ACCEL_FILTER,10\n", encoding="utf-8")
    (tmp_path / "23_general_configuration.param").write_text("INS_ACCEL_FILTER,17\nSCHED_LOOP_RATE,50\n", encoding="utf-8")
    filesystem = LocalFilesystem(
        str(tmp_path),
        "ArduPlane",
        "4.7.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.file_parameters = filesystem.read_params_from_files()

    compounded, _first_step = filesystem.compound_params()

    assert compounded["INS_ACCEL_FILTER"].value == 17
    assert (tmp_path / "23_general_configuration.param").read_text(encoding="utf-8").startswith("INS_ACCEL_FILTER,17\n")


def test_copter_general_template_still_sets_its_own_accel_filter() -> None:
    """The Plane-specific correction does not alter ArduCopter's Step 23 template."""
    general = ParDict.from_file(str(TEMPLATES_ROOT / "ArduCopter" / "empty_4.7.x" / "23_general_configuration.param"))

    assert general["INS_ACCEL_FILTER"].value == 20


def test_x500_template_uses_copter_47_parameter_names() -> None:
    """Given the 4.7 X500 template, every step can be read without legacy parameter renames."""
    template_dir = TEMPLATES_ROOT / "ArduCopter" / "Holybro_X500"
    legacy_names = set(PARAM_UPGRADE_DICT_47) | {"ARMING_CHECK"}

    for _prefix, path in _numbered_param_files(template_dir):
        obsolete = legacy_names.intersection(ParDict.from_file(str(path)))
        assert not obsolete, f"{path.name}: {sorted(obsolete)}"


@pytest.mark.parametrize(("parameter", "enabled_checks"), [("ARMING_CHECK", 1), ("ARMING_SKIPCHK", 0)])
def test_copter_analytical_pid_step_restores_supported_arming_checks(parameter: str, enabled_checks: int) -> None:
    """Given either arming-check interface, finishing system identification restores all checks."""
    step_name = "61_analytical_pid_optimization.param"
    configuration_file = TEMPLATES_ROOT.parent / "configuration_steps_ArduCopter.json"
    step = json.loads(configuration_file.read_text(encoding="utf-8"))["steps"][step_name]
    evaluator = ConfigurationSteps("", "ArduCopter")

    errors = evaluator.compute_forced_and_derived_parameters(step_name, step, {"fc_parameters": {parameter: 32}})

    assert errors == ("", "")
    arming_parameters = {
        name: param.value for name, param in evaluator.forced_parameters[step_name].items() if name.startswith("ARMING_")
    }
    assert arming_parameters == {parameter: enabled_checks}


@pytest.mark.parametrize("template_dir", _LEAF_DIRS, ids=_LEAF_IDS)
class TestVehicleTemplateParamFiles:
    """Validate parameter file naming and content for each vehicle template."""

    def test_param_file_prefixes_are_within_valid_range(self, template_dir: Path, template_format_version: int) -> None:
        """
        Every numbered parameter file has a prefix within its format's range.

        GIVEN: A vehicle template directory with numbered parameter files
        WHEN: The two-digit numeric prefixes of all .param files are inspected
        THEN: Every prefix is in 00-66 for formats 0/1, or the vehicle workflow range for format 2
        """
        # Arrange
        numbered = _numbered_param_files(template_dir)

        # Act
        prefix_max = PREFIX_MAX
        if template_format_version >= 2:
            prefix_max = 92 if template_dir.parent.name == "Heli" else PREFIX_MAX_V2
        out_of_range = [(n, f.name) for n, f in numbered if not PREFIX_MIN <= n <= prefix_max]

        # Assert
        assert not out_of_range, (
            f"[{template_dir.relative_to(TEMPLATES_ROOT)}] "
            f"Prefix(es) outside [{PREFIX_MIN:02d}-{prefix_max:02d}]: {out_of_range}"
        )

    def test_param_file_prefixes_are_unique(self, template_dir: Path) -> None:
        """
        Each numeric step prefix is used by at most one parameter file.

        GIVEN: A vehicle template directory with numbered parameter files
        WHEN: The two-digit numeric prefixes of all .param files are collected
        THEN: No prefix may appear on more than one file (no duplicate step numbers)
        """
        # Arrange
        template_id = template_dir.relative_to(TEMPLATES_ROOT).as_posix()
        if template_id in _KNOWN_DUPLICATE_PREFIX_TEMPLATES:
            pytest.xfail(f"{template_id} has known duplicate-numbered param files not yet fixed")
        numbered = _numbered_param_files(template_dir)

        # Act
        seen: dict[int, list[str]] = {}
        for n, f in numbered:
            seen.setdefault(n, []).append(f.name)
        duplicates = {n: names for n, names in seen.items() if len(names) > 1}

        # Assert
        assert not duplicates, (
            f"[{template_dir.relative_to(TEMPLATES_ROOT)}] "
            f"Duplicate prefix(es): { {f'{n:02d}': names for n, names in duplicates.items()} }"
        )

    def test_param_file_prefixes_are_monotonically_increasing(self, template_dir: Path) -> None:
        """
        Numeric prefixes form a strictly increasing sequence across all parameter files.

        GIVEN: A vehicle template directory with numbered parameter files
        WHEN: The files are sorted by their two-digit numeric prefix
        THEN: The resulting prefix sequence must be strictly increasing (no equal or decreasing steps)
        """
        # Arrange
        template_id = template_dir.relative_to(TEMPLATES_ROOT).as_posix()
        if template_id in _KNOWN_DUPLICATE_PREFIX_TEMPLATES:
            pytest.xfail(f"{template_id} has known duplicate-numbered param files not yet fixed")
        numbered = _numbered_param_files(template_dir)

        # Act
        prefixes = [n for n, _ in numbered]
        violations = [(prefixes[i], prefixes[i + 1]) for i in range(len(prefixes) - 1) if prefixes[i] >= prefixes[i + 1]]

        # Assert
        assert not violations, f"[{template_dir.relative_to(TEMPLATES_ROOT)}] Non-increasing prefix pair(s): {violations}"

    def test_always_absent_prefixes_are_not_present(self, template_dir: Path, template_format_version: int) -> None:
        """
        Reserved step numbers respect the template format and vehicle type.

        GIVEN: A vehicle template directory with numbered parameter files
        WHEN: The two-digit numeric prefixes of all .param files are inspected
        THEN: Prefix 01 is absent; formats 0/1 also reserve 58 and restrict 59 to ArduPlane
        """
        # Arrange
        numbered = _numbered_param_files(template_dir)

        # Act
        vehicle_type = template_dir.relative_to(TEMPLATES_ROOT).parts[0]
        reserved = frozenset({1}) if template_format_version >= 2 else ALWAYS_ABSENT
        forbidden = [(n, f.name) for n, f in numbered if n in reserved and VEHICLE_SPECIFIC_PREFIXES.get(n) != vehicle_type]

        # Assert
        assert not forbidden, f"[{template_dir.relative_to(TEMPLATES_ROOT)}] Forbidden prefix(es) found: {forbidden}"

    def test_param_files_have_valid_content(self, template_dir: Path) -> None:
        """
        Every parameter file loads successfully with valid, non-duplicate parameters.

        GIVEN: A vehicle template directory with numbered parameter files
        WHEN: Each .param file is parsed by the parameter file loader
        THEN: Parsing must succeed for every file without raising ParamFileError,
              validating format, parameter names, numeric values,
              and the absence of intra-file duplicate parameter names
        """
        # Arrange
        numbered = _numbered_param_files(template_dir)

        # Act & Assert: each file must load without error
        for _n, f in numbered:
            ParDict.load_param_file_into_dict(str(f))


@pytest.mark.parametrize("template_id", ["Heli/OMP_M4", "Rover/AION_R1", "Rover/Carisma_SCA-1E"])
def test_separate_calibration_steps_preserve_the_existing_vehicle_settings(template_id: str) -> None:
    """
    Splitting hardware configuration preserves the vehicle's effective settings.

    GIVEN: An independently captured historical template with measured calibration and output settings
    WHEN: The packaged template uses separate calibration, output and mode steps
    THEN: Its final parameter values match history apart from the OMP M4 GNSS port, the Rover battery failsafes
          and the Rover range finder step, which selects no sensor
    """
    fixture = Path(__file__).parent / "fixtures" / "vehicle_templates_v1.json"
    historical_files = json.loads(fixture.read_text(encoding="utf-8"))[template_id]["files"]
    expected: dict[str, float] = {}
    for filename, content in sorted(historical_files.items()):
        if filename == "00_default.param":
            continue
        for line in content.splitlines():
            if line.strip() and not line.startswith("#"):
                name, _, value = line.partition(",")
                expected[name] = float(value.partition("#")[0])

    if template_id == "Heli/OMP_M4":
        # The GNSS step now sets the GPS protocol explicitly for the receiver on SERIAL4.
        expected["SERIAL4_PROTOCOL"] = 5.0
    elif template_id.startswith("Rover/"):
        # The later battery fix intentionally replaces historical defaults with RTL then Hold.
        expected.update(
            BATT_FS_LOW_ACT=1.0,
            BATT_FS_CRT_ACT=2.0,
            BATT2_FS_LOW_ACT=1.0,
            BATT2_FS_CRT_ACT=2.0,
        )
        # The range finder step was added later. These vehicles have no rangefinder.
        expected["RNGFND1_TYPE"] = 0.0

    template_dir = TEMPLATES_ROOT / template_id
    actual: dict[str, float] = {}
    for parameter_file in sorted(template_dir.glob("*.param")):
        if parameter_file.name != "00_default.param":
            actual.update({name: parameter.value for name, parameter in ParDict.from_file(str(parameter_file)).items()})

    assert actual == expected
    vehicle_type = template_id.split("/", maxsplit=1)[0]
    configuration = TEMPLATES_ROOT.parent / f"configuration_steps_{vehicle_type}.json"
    steps = json.loads(configuration.read_text(encoding="utf-8"))["steps"]
    assert {path.name for path in template_dir.glob("*.param")} - {"00_default.param"} <= set(steps)


@pytest.mark.parametrize("template_name", ["normal_plane", "empty_4.7.x"])
def test_generic_plane_initial_attitude_template_only_sets_common_filter(template_name: str) -> None:
    """GIVEN a generic Plane template, WHEN reading Step 13, THEN only the common filter is preassigned."""
    parameters = ParDict.from_file(str(TEMPLATES_ROOT / "ArduPlane" / template_name / "13_initial_atc.param"))
    assert {name: par.value for name, par in parameters.items()} == {"INS_ACCEL_FILTER": 10}
