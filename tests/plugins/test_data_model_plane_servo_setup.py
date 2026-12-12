#!/usr/bin/env python3

"""
Behavior-driven tests for the plane servo output setup data model.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.plugins.data_model_plane_servo_setup import (
    FALLBACK_OUTPUT_COUNT,
    SINGLE_DUAL_TAILSITTER_MARKER,
    FunctionCategory,
    OutputSetup,
    PlaneServoSetupDataModel,
    SingleDualType,
    TravelLimits,
    parse_rcout_banner,
)

# pytest injects fixtures by matching the test function parameter name.
# pylint: disable=redefined-outer-name, too-many-lines

ModelFactory = Callable[..., PlaneServoSetupDataModel]


@pytest.fixture
def model_factory(staging_editor_factory) -> ModelFactory:
    """Build a model with a banner, parameter docs and parameter values like the real application."""

    def create(
        *,
        banner: list[str] | None = None,
        fc_parameters: dict[str, float] | None = None,
        staged: dict[str, float] | None = None,
        frame_class: str = "Undefined",
        doc_dict: dict | None = None,
    ) -> PlaneServoSetupDataModel:
        flight_controller = SimpleNamespace(banner_text_buffer=banner or [])
        filesystem = SimpleNamespace(
            doc_dict=doc_dict or {},
            vehicle_components_fs=SimpleNamespace(
                data={"Components": {"Frame": {"Specifications": {"Frame class": frame_class}}}}
            ),
        )
        editor = staging_editor_factory(fc_parameters=fc_parameters, staged=staged)
        return PlaneServoSetupDataModel(flight_controller, filesystem, editor)  # type: ignore[arg-type]

    return create


class TestOutputCountFromBanner:
    """The user only sees the servo outputs their flight controller has."""

    def test_banner_ranges_give_every_output_number(self) -> None:
        """
        A banner with several output modes lists every output once.

        GIVEN: A flight controller banner "RCOut: PWM:1-8 DS600:9-12 NeoP:13"
        WHEN: The banner is parsed
        THEN: Outputs 1 to 13 are listed
        """
        assert parse_rcout_banner(["ArduPlane V4.7.0", "RCOut: PWM:1-8 DS600:9-12 NeoP:13"]) == list(range(1, 14))

    @pytest.mark.parametrize("line", ["RCOut: None", "RCOut: Initialising", "ChibiOS: 1234"])
    def test_banner_without_outputs_gives_nothing(self, line: str) -> None:
        """
        A banner that lists no outputs is not used.

        GIVEN: A banner with no output ranges
        WHEN: The banner is parsed
        THEN: No outputs are listed
        """
        assert parse_rcout_banner([line]) == []

    def test_user_sees_every_output_up_to_the_highest_listed(self, model_factory: ModelFactory) -> None:
        """
        An output set to GPIO is missing from the banner but is still offered.

        GIVEN: A banner listing outputs 1-4 and 6-14 (output 5 is GPIO)
        WHEN: The user opens the servo output setup
        THEN: Outputs 1 to 14 are shown and the message gives the count
        """
        model = model_factory(banner=["RCOut: PWM:1-4 PWM:6-14"])

        outputs, message = model.output_numbers()

        assert outputs == list(range(1, 15))
        assert "14" in message

    def test_user_sees_a_fallback_when_the_banner_has_no_outputs(self, model_factory: ModelFactory) -> None:
        """
        SITL and boards that do not report outputs still get a usable list.

        GIVEN: No RCOut banner line
        WHEN: The user opens the servo output setup
        THEN: The fallback number of outputs is shown with a caution
        """
        outputs, message = model_factory().output_numbers()

        assert outputs == list(range(1, FALLBACK_OUTPUT_COUNT + 1))
        assert "did not report" in message


class TestFunctionChecklist:
    """The user picks the functions their plane needs from grouped lists."""

    def test_plain_plane_is_not_offered_quadplane_motors_or_tilt(self, model_factory: ModelFactory) -> None:
        """
        A fixed-wing plane only gets throttles in the propulsion section.

        GIVEN: Q_ENABLE is 0
        WHEN: The checklist is built
        THEN: Propulsion offers Throttle, Throttle left and Throttle right only
        """
        sections = model_factory(fc_parameters={"Q_ENABLE": 0}).functions_by_category()

        assert [function.code for function in sections[FunctionCategory.PROPULSION]] == [70, 73, 74]
        assert {4, 19, 21, 2, 77, 78, 79, 80} <= {function.code for function in sections[FunctionCategory.PRIMARY]}

    def test_quadplane_is_offered_motors_1_to_8_and_tilt(self, model_factory: ModelFactory) -> None:
        """
        A QuadPlane also gets its lift motors and motor tilt servos.

        GIVEN: Q_ENABLE is 1
        WHEN: The checklist is built
        THEN: Motors 1-8 and the tilt functions are offered
        """
        codes = {
            function.code
            for function in model_factory(fc_parameters={"Q_ENABLE": 1}).functions_by_category()[FunctionCategory.PROPULSION]
        }

        assert set(range(33, 41)) <= codes
        assert {41, 45, 46, 47, 75, 76} <= codes

    def test_vtol_frame_class_marks_a_quadplane_before_q_enable_exists(self, model_factory: ModelFactory) -> None:
        """
        A new QuadPlane is recognised from the component editor.

        GIVEN: Q_ENABLE is not on the flight controller yet and the frame class is Quad
        WHEN: The model checks the vehicle
        THEN: It is a QuadPlane
        """
        assert model_factory(frame_class="Quad").is_quadplane()
        assert not model_factory(frame_class="Undefined").is_quadplane()

    def test_everything_else_comes_from_the_firmware_documentation(self, model_factory: ModelFactory) -> None:
        """
        Other functions use the documented names and skip those already in other sections.

        GIVEN: Parameter docs listing Disabled, Aileron, GroundSteering and LandingGear
        WHEN: The checklist is built
        THEN: Everything else lists GroundSteering and LandingGear only
        """
        doc = {"SERVO1_FUNCTION": {"values": {"0": "Disabled", "4": "Aileron", "26": "GroundSteering", "29": "LandingGear"}}}

        others = model_factory(doc_dict=doc).functions_by_category()[FunctionCategory.OTHER]

        assert [(function.code, function.label) for function in others] == [(26, "GroundSteering"), (29, "LandingGear")]

    def test_functions_already_in_use_start_ticked(self, model_factory: ModelFactory) -> None:
        """
        The checklist starts from the vehicle's current assignments.

        GIVEN: SERVO1 is Aileron on the flight controller and SERVO3 is staged as Rudder
        WHEN: The initial selection is read
        THEN: Aileron and Rudder are ticked
        """
        model = model_factory(fc_parameters={"SERVO1_FUNCTION": 4, "SERVO3_FUNCTION": 19}, staged={"SERVO3_FUNCTION": 21})

        assert model.initially_selected_codes(range(1, 5)) == {4, 21}


class TestDuplicateMotorWarning:
    """The user is warned when one motor drives more than one output."""

    def test_motor_on_two_outputs_is_warned(self, model_factory: ModelFactory) -> None:
        """
        A motor assigned to two outputs is warned about.

        GIVEN: Motor 1 is assigned to SERVO5 and SERVO6
        WHEN: The setup is checked
        THEN: One warning names both outputs
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})

        warnings = model.duplicate_motor_warnings({5: OutputSetup(33), 6: OutputSetup(33), 7: OutputSetup(34)})

        assert len(warnings) == 1
        assert "SERVO5, SERVO6" in warnings[0]

    def test_primary_controls_and_throttle_may_share_outputs(self, model_factory: ModelFactory) -> None:
        """
        Two ailerons, or twin engines on one Throttle, are normal.

        GIVEN: Aileron on two outputs and Throttle on two outputs
        WHEN: The setup is checked
        THEN: There are no warnings
        """
        setup = {1: OutputSetup(4), 2: OutputSetup(4), 3: OutputSetup(70), 4: OutputSetup(70)}

        assert model_factory().duplicate_motor_warnings(setup) == []


class TestTravelLimits:
    """Servos get default or safe travel; motors and throttles get the full ESC range."""

    def test_safe_servo_gets_safe_travel_and_motor_gets_full_range(self, model_factory: ModelFactory) -> None:
        """
        Safe servos get safe travel, others the defaults, and motors the full ESC range.

        GIVEN: SERVO1 Aileron with safe travel, SERVO2 Elevator without, SERVO3 Throttle
        WHEN: The planned parameters are built
        THEN: SERVO1 gets 1400/1500/1600, SERVO2 the defaults and SERVO3 only its function
        """
        planned = model_factory().planned_parameters(
            {1: OutputSetup(4, safe=True), 2: OutputSetup(19), 3: OutputSetup(70, safe=True)}
        )

        assert [planned[f"SERVO1_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")] == [1400, 1500, 1600]
        assert [planned[f"SERVO2_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")] == [1100, 1500, 1900]
        assert planned["SERVO3_FUNCTION"][0] == 70
        assert [planned[f"SERVO3_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")] == [1000, 1000, 2000]

    def test_user_adjusted_safe_values_are_used(self, model_factory: ModelFactory) -> None:
        """
        User adjusted safe values are used.

        GIVEN: The user set safe travel to 1450/1500/1550
        WHEN: The planned parameters are built
        THEN: The safe servo gets those values
        """
        model = model_factory()
        model.safe_travel = TravelLimits(1450, 1500, 1550)

        planned = model.planned_parameters({1: OutputSetup(4, safe=True)})

        assert planned["SERVO1_MIN"][0] == 1450
        assert planned["SERVO1_MAX"][0] == 1550

    def test_documented_defaults_replace_the_built_in_defaults(self, model_factory: ModelFactory) -> None:
        """
        Documented defaults replace the built in defaults.

        GIVEN: Docs give SERVO1_MIN a default of 1000
        WHEN: The model is created
        THEN: Default travel starts at 1000
        """
        model = model_factory(doc_dict={"SERVO1_MIN": {"DefaultValue": "1000"}})

        assert model.default_travel.as_tuple() == (1000, 1500, 1900)

    @pytest.mark.parametrize(
        ("limits", "error_fragment"),
        [((1400, 1500, 1600), ""), ((1600, 1500, 1400), "minimum < trim"), ((700, 1500, 1600), "between")],
    )
    def test_safe_values_are_checked(self, limits: tuple[int, int, int], error_fragment: str) -> None:
        """
        Safe values are checked.

        GIVEN: Safe travel values typed by the user
        WHEN: They are validated
        THEN: Out-of-order or out-of-range values are refused
        """
        error = PlaneServoSetupDataModel.validate_travel(TravelLimits(*limits))

        assert (error_fragment in error) if error_fragment else error == ""

    def test_unused_output_with_nothing_assigned_is_not_written(self, model_factory: ModelFactory) -> None:
        """
        Unused output with nothing assigned is not written.

        GIVEN: SERVO4 is disabled now and stays disabled
        WHEN: The planned parameters are built
        THEN: Nothing is written for SERVO4
        """
        assert model_factory().planned_parameters({4: OutputSetup(0)}) == {}

    def test_clearing_an_assigned_output_writes_disabled(self, model_factory: ModelFactory) -> None:
        """
        Clearing an assigned output writes disabled.

        GIVEN: SERVO4 is Rudder on the flight controller and the user sets it to Disabled
        WHEN: The planned parameters are built
        THEN: SERVO4_FUNCTION is set to 0
        """
        planned = model_factory(fc_parameters={"SERVO4_FUNCTION": 21}).planned_parameters({4: OutputSetup(0)})

        assert planned == {"SERVO4_FUNCTION": (0, planned["SERVO4_FUNCTION"][1])}
        assert planned["SERVO4_FUNCTION"][0] == 0

    @pytest.mark.parametrize("code", [4, 70, 33])
    def test_reversed_output_is_set_back_to_normal(self, model_factory: ModelFactory, code: int) -> None:
        """
        Reversed output is set back to normal.

        GIVEN: SERVO2 is reversed on the flight controller
        WHEN: A servo, throttle or motor is assigned to it
        THEN: SERVO2_REVERSED is set to 0
        """
        model = model_factory(fc_parameters={"SERVO2_REVERSED": 1, "Q_ENABLE": 1})

        planned = model.planned_parameters({2: OutputSetup(code)})

        assert planned["SERVO2_REVERSED"][0] == 0

    def test_unused_output_keeps_its_direction(self, model_factory: ModelFactory) -> None:
        """
        Unused output keeps its direction.

        GIVEN: SERVO4 is reversed but has no function
        WHEN: The planned parameters are built
        THEN: SERVO4_REVERSED is not written
        """
        planned = model_factory(fc_parameters={"SERVO4_REVERSED": 1}).planned_parameters({4: OutputSetup(0)})

        assert "SERVO4_REVERSED" not in planned


class TestTiltRotor:
    """Tilt servos turn on Q_TILT_ENABLE and the user picks which motors tilt."""

    def test_tilt_servo_enables_tilt_and_sets_the_mask(self, model_factory: ModelFactory) -> None:
        """
        Tilt servo enables tilt and sets the mask.

        GIVEN: A QuadPlane with Motors 1-3 and a front tilt servo
        WHEN: Motors 1 and 2 are ticked as tilting
        THEN: Q_TILT_ENABLE is 1 and Q_TILT_MASK is 3
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})
        setup = {1: OutputSetup(33), 2: OutputSetup(34), 3: OutputSetup(35), 4: OutputSetup(41)}

        planned = model.planned_parameters(setup, {1, 2})

        assert planned["Q_TILT_ENABLE"][0] == 1
        assert planned["Q_TILT_MASK"][0] == 3

    def test_no_tilt_servo_disables_tilt(self, model_factory: ModelFactory) -> None:
        """
        No tilt servo disables tilt.

        GIVEN: A QuadPlane with no tilt servo assigned
        WHEN: The planned parameters are built
        THEN: Q_TILT_ENABLE is 0 and Q_TILT_MASK is left alone
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_TILT_ENABLE": 1, "Q_TILT_MASK": 3})

        planned = model.planned_parameters({1: OutputSetup(33)}, {1})

        assert planned["Q_TILT_ENABLE"][0] == 0
        assert "Q_TILT_MASK" not in planned

    def test_plain_plane_writes_no_tilt_parameters(self, model_factory: ModelFactory) -> None:
        """
        Plain plane writes no tilt parameters.

        GIVEN: A plane without QuadPlane enabled
        WHEN: The planned parameters are built
        THEN: No Q_TILT parameter is written
        """
        planned = model_factory(fc_parameters={"Q_ENABLE": 0}).planned_parameters({1: OutputSetup(4)})

        assert not [name for name in planned if name.startswith("Q_TILT")]

    def test_only_motors_with_outputs_go_in_the_mask(self, model_factory: ModelFactory) -> None:
        """
        Only motors with outputs go in the mask.

        GIVEN: Motor 1 and Motor 9 have outputs and Motor 2 does not
        WHEN: Motors 1, 2 and 9 are ticked as tilting
        THEN: Q_TILT_MASK has bits for Motor 1 and Motor 9 only
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})
        setup = {1: OutputSetup(33), 2: OutputSetup(82), 3: OutputSetup(75)}

        planned = model.planned_parameters(setup, {1, 2, 9})

        assert planned["Q_TILT_MASK"][0] == (1 << 0) | (1 << 8)

    def test_tilt_servo_without_tilting_motors_is_refused(self, model_factory: ModelFactory) -> None:
        """
        Tilt servo without tilting motors is refused.

        GIVEN: A tilt servo is assigned
        WHEN: No assigned motor is ticked as tilting
        THEN: The user is told to tick the tilting motors
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})
        setup = {1: OutputSetup(33), 2: OutputSetup(41)}

        assert "Tick the motors that tilt" in model.validate_tilt(setup, set())
        assert model.validate_tilt(setup, {1}) == ""

    def test_current_mask_ticks_the_tilting_motors(self, model_factory: ModelFactory) -> None:
        """
        Current mask ticks the tilting motors.

        GIVEN: Q_TILT_MASK is 5 on the flight controller
        WHEN: The initial tilting motors are read
        THEN: Motors 1 and 3 are ticked
        """
        assert model_factory(fc_parameters={"Q_TILT_MASK": 5}).initial_tilt_motors() == {1, 3}

    @pytest.mark.parametrize(
        ("code", "number"), [(33, 1), (40, 8), (82, 9), (85, 12), (160, 13), (179, 32), (73, None), (41, None), (4, None)]
    )
    def test_motor_functions_map_to_motor_numbers(self, code: int, number: int | None) -> None:
        """
        Motor functions map to motor numbers.

        GIVEN: A servo function code
        WHEN: Its motor number is looked up
        THEN: Motors 1-8 and 9-12 get their number and other functions get none
        """
        assert PlaneServoSetupDataModel.motor_number(code) == number


class TestReviewFollowUps:  # pylint: disable=too-many-public-methods
    """Layouts and edge cases found in review: tailsitters, bicopters, extra motors and hidden outputs."""

    def test_tailsitter_writes_no_tilt_parameters(self, model_factory: ModelFactory) -> None:
        """
        Tailsitter writes no tilt parameters.

        GIVEN: A vectored tailsitter (Q_TAILSIT_ENABLE 1 staged in this step) with tilt servos and Throttle left/right
        WHEN: The setup is checked and planned with no motor ticked
        THEN: It is accepted, Q_TILT_ENABLE is 0 and no Q_TILT_MASK is written
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 10}, staged={"Q_TAILSIT_ENABLE": 1})
        setup = {1: OutputSetup(73), 2: OutputSetup(74), 3: OutputSetup(75), 4: OutputSetup(76)}

        planned = model.planned_parameters(setup)

        assert model.validate_tilt(setup, set()) == ""
        assert planned["Q_TILT_ENABLE"][0] == 0
        assert planned["Q_TAILSIT_ENABLE"][0] == 1
        assert "Q_TILT_MASK" not in planned

    def test_bicopter_throttles_are_motors_1_and_2_for_the_tilt_mask(self, model_factory: ModelFactory) -> None:
        """
        Bicopter throttles are Motors 1 and 2 for the tilt mask.

        GIVEN: A Single/Dual frame chosen as a bicopter, with Throttle left/right and left/right tilt servos
        WHEN: Motors 1 and 2 are ticked as tilting
        THEN: Q_TILT_ENABLE 1, Q_TILT_MASK 3, Q_TILT_TYPE 3 and Q_TAILSIT_ENABLE 0 are written
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 10})
        model.single_dual_type = SingleDualType.BICOPTER
        setup = {1: OutputSetup(73), 2: OutputSetup(74), 3: OutputSetup(75), 4: OutputSetup(76)}

        planned = model.planned_parameters(setup, {1, 2})

        assert model.validate_tilt(setup, {1, 2}) == ""
        assert planned["Q_TILT_ENABLE"][0] == 1
        assert planned["Q_TILT_MASK"][0] == 3
        assert planned["Q_TILT_TYPE"][0] == 3
        assert planned["Q_TAILSIT_ENABLE"][0] == 0

    def test_unknown_single_dual_type_must_be_chosen(self, model_factory: ModelFactory) -> None:
        """
        Unknown Single/Dual type must be chosen.

        GIVEN: A fresh plane with Q_ENABLE 0, Single/Dual in the component editor and tilt servos assigned
        WHEN: The setup is checked, even with Motors 1 and 2 ticked
        THEN: The user is asked to choose tailsitter or bicopter
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 0}, frame_class="Single/Dual")
        setup = {1: OutputSetup(73), 2: OutputSetup(74), 3: OutputSetup(75), 4: OutputSetup(76)}

        assert model.single_dual_type == SingleDualType.UNKNOWN
        assert "Choose tailsitter or bicopter" in model.validate_tilt(setup, {1, 2})

    def test_chosen_tailsitter_resets_a_staged_tilt_enable(self, model_factory: ModelFactory) -> None:
        """
        Chosen tailsitter resets a staged tilt enable.

        GIVEN: Q_TILT_ENABLE 1 was staged earlier on a Single/Dual frame
        WHEN: The user chooses vectored tailsitter and accepts again
        THEN: Q_TILT_ENABLE is set to 0 and Q_TAILSIT_ENABLE to 1
        """
        model = model_factory(staged={"Q_TILT_ENABLE": 1}, frame_class="Single/Dual")
        model.single_dual_type = SingleDualType.TAILSITTER
        setup = {1: OutputSetup(73), 2: OutputSetup(74), 3: OutputSetup(75), 4: OutputSetup(76)}

        model.apply(setup)

        editor: SimpleNamespace = model._parameter_editor  # type: ignore[assignment] # pylint: disable=protected-access
        assert editor.current_step_parameters["Q_TILT_ENABLE"].get_new_value() == 0
        assert editor.current_step_parameters["Q_TAILSIT_ENABLE"].get_new_value() == 1

    def test_firmware_set_tailsit_enable_is_not_trusted(self, model_factory: ModelFactory) -> None:
        """
        Firmware-set tailsitter enable is not trusted.

        GIVEN: A Single/Dual frame where the flight controller turned Q_TAILSIT_ENABLE on by itself at boot
        WHEN: The model opens
        THEN: The type is unknown, so the user still chooses tailsitter or bicopter
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 10, "Q_TAILSIT_ENABLE": 1})

        assert model.single_dual_type == SingleDualType.UNKNOWN

    def test_bicopter_tilt_type_preselects_bicopter(self, model_factory: ModelFactory) -> None:
        """
        Bicopter tilt type preselects bicopter.

        GIVEN: Q_TILT_TYPE is 3 on the flight controller
        WHEN: The model opens
        THEN: The Single/Dual frame starts as a bicopter
        """
        model = model_factory(fc_parameters={"Q_TILT_TYPE": 3}, frame_class="Single/Dual")

        assert model.single_dual_type == SingleDualType.BICOPTER

    def test_staged_tailsitter_beats_an_earlier_bicopter_tilt_type(self, model_factory: ModelFactory) -> None:
        """
        A staged tailsitter choice beats an earlier bicopter tilt type.

        GIVEN: The user accepted bicopter, then vectored tailsitter, so Q_TILT_TYPE 3 is still around
        WHEN: Step 11 is opened again
        THEN: Vectored tailsitter is preselected, and accepting resets Q_TILT_TYPE to 0
        """
        model = model_factory(
            fc_parameters={"Q_ENABLE": 1, "Q_TILT_TYPE": 3, "SERVO1_FUNCTION": 73, "SERVO2_FUNCTION": 74},
            staged={"Q_TAILSIT_ENABLE": 1},
            frame_class="Single/Dual",
        )
        setup = {1: OutputSetup(73), 2: OutputSetup(74), 3: OutputSetup(75)}

        assert model.single_dual_type == SingleDualType.TAILSITTER
        planned = model.planned_parameters(setup)
        assert planned["Q_TAILSIT_ENABLE"][0] == 1
        assert planned["Q_TILT_ENABLE"][0] == 0
        assert planned["Q_TILT_TYPE"][0] == 0

    def test_tailsitter_choice_is_written_without_a_tilt_servo(self, model_factory: ModelFactory) -> None:
        """
        A Single/Dual tailsitter choice is written even with no tilt servo assigned.

        GIVEN: An earlier bicopter accept left Q_TILT_TYPE 3, and the tilt outputs are now disabled
        WHEN: The user chooses vectored tailsitter and the plan is made
        THEN: Q_TAILSIT_ENABLE 1 and Q_TILT_TYPE 0 are written, so reopening keeps the tailsitter
        """
        model = model_factory(
            fc_parameters={"Q_ENABLE": 1, "Q_TILT_TYPE": 3, "SERVO1_FUNCTION": 73, "SERVO2_FUNCTION": 74},
            frame_class="Single/Dual",
        )
        model.single_dual_type = SingleDualType.TAILSITTER

        planned = model.planned_parameters({1: OutputSetup(73), 2: OutputSetup(74)})

        assert planned["Q_TAILSIT_ENABLE"][0] == 1
        assert planned["Q_TILT_TYPE"][0] == 0
        assert planned["Q_TILT_ENABLE"][0] == 0

    def test_single_dual_tailsitter_choice_is_dropped_when_the_frame_becomes_quad(self, model_factory: ModelFactory) -> None:
        """
        A tailsitter staged by the Single/Dual choice does not make a Quad a tailsitter.

        GIVEN: The Single/Dual tailsitter choice was accepted, then the frame class changed to Quad
        WHEN: Only motors are assigned, with no tilt servo
        THEN: It is not a tailsitter, and the staged Q_TAILSIT_ENABLE is reset to 0
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1}, frame_class="Single/Dual")
        model.single_dual_type = SingleDualType.TAILSITTER
        editor = model._parameter_editor  # pylint: disable=protected-access
        model.apply({1: OutputSetup(73), 2: OutputSetup(74)})
        assert editor.current_step_parameters["Q_TAILSIT_ENABLE"].get_new_value() == 1

        quad = model_factory(fc_parameters={"Q_ENABLE": 1}, frame_class="Quad")
        quad._parameter_editor = editor  # pylint: disable=protected-access
        setup = {output: OutputSetup(33 + output - 1) for output in range(1, 5)}

        assert not quad.is_tailsitter(setup)
        planned = quad.planned_parameters(setup)
        assert planned["Q_TAILSIT_ENABLE"][0] == 0
        assert planned["Q_TILT_ENABLE"][0] == 0

    def test_quad_tailsitter_staged_by_the_user_stays_a_tailsitter(self, model_factory: ModelFactory) -> None:
        """
        A Q_TAILSIT_ENABLE staged with another reason is still a quad tailsitter.

        GIVEN: A Quad frame with Q_TAILSIT_ENABLE 1 staged by the user, not by the Single/Dual choice
        WHEN: Only motors are assigned
        THEN: It stays a tailsitter and Q_TAILSIT_ENABLE is not touched
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1}, staged={"Q_TAILSIT_ENABLE": 1}, frame_class="Quad")
        setup = {output: OutputSetup(33 + output - 1) for output in range(1, 5)}

        assert model.is_tailsitter(setup)
        assert "Q_TAILSIT_ENABLE" not in model.planned_parameters(setup)

    def test_bicopter_choice_is_written_without_a_tilt_servo(self, model_factory: ModelFactory) -> None:
        """
        A Single/Dual bicopter choice is written even with no tilt servo assigned.

        GIVEN: An earlier tailsitter accept left Q_TAILSIT_ENABLE 1 staged, and the tilt outputs are now disabled
        WHEN: The user chooses bicopter tiltrotor and the plan is made
        THEN: Q_TAILSIT_ENABLE 0 and Q_TILT_TYPE 3 are written with Q_TILT_ENABLE 0, so reopening keeps the bicopter
        """
        model = model_factory(
            fc_parameters={"Q_ENABLE": 1, "SERVO1_FUNCTION": 73, "SERVO2_FUNCTION": 74},
            staged={"Q_TAILSIT_ENABLE": 1},
            frame_class="Single/Dual",
        )
        model.single_dual_type = SingleDualType.BICOPTER

        model.apply({1: OutputSetup(73), 2: OutputSetup(74)})

        editor = model._parameter_editor  # pylint: disable=protected-access
        assert editor.current_step_parameters["Q_TAILSIT_ENABLE"].get_new_value() == 0
        assert editor.current_step_parameters["Q_TILT_TYPE"].get_new_value() == 3
        assert editor.current_step_parameters["Q_TILT_ENABLE"].get_new_value() == 0
        assert model.initial_single_dual_type() == SingleDualType.BICOPTER

    def test_tri_tail_yaw_servo_gets_servo_travel(self, model_factory: ModelFactory) -> None:
        """
        Motor 7 on a Tri frame is the tail yaw servo and gets servo travel, not the ESC range.

        GIVEN: A Tri QuadPlane with Motors 1, 2 and 4 and Motor 7 on SERVO7
        WHEN: The plan is made, first with default travel and then with Safe ticked
        THEN: SERVO7 gets the default or safe servo travel, can use Safe, and is not a tilting motor
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1}, frame_class="Tri")
        setup = {1: OutputSetup(33), 2: OutputSetup(34), 4: OutputSetup(36), 7: OutputSetup(39), 8: OutputSetup(75)}

        assert model.is_tri_yaw_servo(39)
        assert model.needs_travel_limits(39)
        assert not model.is_motor_output(39)
        assert 7 not in model.assigned_motor_numbers(setup)
        planned = model.planned_parameters(setup)
        assert tuple(planned[f"SERVO7_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")) == model.default_travel.as_tuple()
        assert planned["SERVO1_TRIM"][0] == 1000

        setup[7] = OutputSetup(39, safe=True)
        planned = model.planned_parameters(setup)
        assert tuple(planned[f"SERVO7_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")) == model.safe_travel.as_tuple()

    def test_tri_frame_from_the_flight_controller_frame_class(self, model_factory: ModelFactory) -> None:
        """
        Q_FRAME_CLASS 7 marks a Tri frame when the component editor has no frame class.

        GIVEN: The component editor frame class is Undefined and Q_FRAME_CLASS is 7
        WHEN: Motor 7 is checked
        THEN: It is the tail yaw servo
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 7})

        assert model.is_tri_frame()
        assert model.is_tri_yaw_servo(39)

    def test_motor_7_is_a_motor_on_other_frames(self, model_factory: ModelFactory) -> None:
        """
        Motor 7 keeps the ESC range on frames other than Tri.

        GIVEN: An Octa QuadPlane
        WHEN: Motor 7 is planned
        THEN: It gets 1000/1000/2000 and counts as a motor
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1}, frame_class="Octa")

        assert model.is_motor_output(39)
        assert not model.needs_travel_limits(39)
        planned = model.planned_parameters({7: OutputSetup(39)})
        assert tuple(planned[f"SERVO7_{suffix}"][0] for suffix in ("MIN", "TRIM", "MAX")) == (1000, 1000, 2000)

    def test_staged_tailsitter_is_recognised_in_another_language(self, model_factory: ModelFactory) -> None:
        """
        The Single/Dual tailsitter marker does not depend on the translated reason.

        GIVEN: Q_TAILSIT_ENABLE 1 staged with the reason saved in another language, ending in the marker
        WHEN: The frame class is now Quad with no tilt servo
        THEN: It is recognised as the Single/Dual choice and reset, not taken as a quad tailsitter
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1}, staged={"Q_TAILSIT_ENABLE": 1}, frame_class="Quad")
        editor = model._parameter_editor  # pylint: disable=protected-access
        french_reason = f"Cadre Single/Dual choisi comme tailsitter {SINGLE_DUAL_TAILSITTER_MARKER}"
        editor.set_change_reason("Q_TAILSIT_ENABLE", french_reason)
        setup = {output: OutputSetup(33 + output - 1) for output in range(1, 5)}

        assert not model.is_tailsitter(setup)
        assert model.planned_parameters(setup)["Q_TAILSIT_ENABLE"][0] == 0

    def test_tri_tiltrotor_after_a_single_dual_tailsitter_is_a_tiltrotor(self, model_factory: ModelFactory) -> None:
        """
        A Tri tiltrotor is not taken for a tailsitter because of a leftover Q_TAILSIT_ENABLE.

        GIVEN: An earlier Single/Dual setup left Q_TAILSIT_ENABLE 1 and Q_TILT_TYPE 3, and the frame is now Tri
        WHEN: The user assigns three motors and a tilt servo and ticks Motors 1 and 2
        THEN: It is a tiltrotor: Q_TILT_ENABLE 1, the mask, and both leftovers reset to 0
        """
        model = model_factory(
            fc_parameters={"Q_ENABLE": 1, "Q_TAILSIT_ENABLE": 1, "Q_TILT_TYPE": 3},
            staged={"Q_TAILSIT_ENABLE": 1},
            frame_class="Tri",
        )
        setup = {1: OutputSetup(33), 2: OutputSetup(34), 3: OutputSetup(35), 4: OutputSetup(41)}

        assert not model.is_tailsitter(setup)
        assert model.validate_tilt(setup, {1, 2}) == ""
        planned = model.planned_parameters(setup, {1, 2})
        assert planned["Q_TILT_ENABLE"][0] == 1
        assert planned["Q_TILT_MASK"][0] == 3
        assert planned["Q_TAILSIT_ENABLE"][0] == 0
        assert planned["Q_TILT_TYPE"][0] == 0

    def test_quad_tailsitter_without_tilt_servo_stays_a_tailsitter(self, model_factory: ModelFactory) -> None:
        """
        A quad tailsitter with no tilt servo keeps Q_TAILSIT_ENABLE.

        GIVEN: A Quad frame with Q_TAILSIT_ENABLE 1 and no tilt servo
        WHEN: The plan is made
        THEN: Q_TILT_ENABLE is 0 and Q_TAILSIT_ENABLE is not touched
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_TAILSIT_ENABLE": 1}, frame_class="Quad")
        setup = {1: OutputSetup(33), 2: OutputSetup(34)}

        assert model.is_tailsitter(setup)
        planned = model.planned_parameters(setup)
        assert planned["Q_TILT_ENABLE"][0] == 0
        assert "Q_TAILSIT_ENABLE" not in planned

    def test_tailsitter_leaves_a_non_bicopter_tilt_type_alone(self, model_factory: ModelFactory) -> None:
        """
        A tailsitter only resets Q_TILT_TYPE when it says bicopter.

        GIVEN: A Single/Dual frame chosen as a tailsitter with Q_TILT_TYPE 0
        WHEN: The plan is made
        THEN: Q_TILT_TYPE is not written
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_TILT_TYPE": 0}, frame_class="Single/Dual")
        model.single_dual_type = SingleDualType.TAILSITTER

        assert "Q_TILT_TYPE" not in model.planned_parameters({1: OutputSetup(73), 3: OutputSetup(75)})

    def test_safe_values_edited_back_to_the_preset_replace_narrowed_travel(self, model_factory: ModelFactory) -> None:
        """
        Safe values edited back to the preset replace narrowed travel.

        GIVEN: SERVO1 has 1300/1500/1700 and the user edited the safe values back to the preset
        WHEN: The plan is made with SERVO1 safe
        THEN: SERVO1 gets the preset safe travel
        """
        model = model_factory(
            fc_parameters={"SERVO1_FUNCTION": 4, "SERVO1_MIN": 1300, "SERVO1_TRIM": 1500, "SERVO1_MAX": 1700}
        )
        setup = {1: OutputSetup(4, safe=True)}
        assert "SERVO1_MIN" not in model.planned_parameters(setup)

        model.safe_travel_edited = True

        planned = model.planned_parameters(setup)
        assert planned["SERVO1_MIN"][0] == model.safe_travel.minimum
        assert planned["SERVO1_MAX"][0] == model.safe_travel.maximum

    def test_component_single_dual_beats_the_fc_default_quad(self, model_factory: ModelFactory) -> None:
        """
        Component Single/Dual beats the FC default Quad.

        GIVEN: The FC still has Q_FRAME_CLASS 1 and the component editor says Single/Dual
        WHEN: The frame is checked
        THEN: It is a Single/Dual frame, so Throttle left/right count as Motors 1 and 2
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 1}, frame_class="Single/Dual")

        assert model.is_single_dual_frame()
        assert model.assigned_motor_numbers({1: OutputSetup(73), 2: OutputSetup(74)}) == {1, 2}

    def test_single_dual_from_the_component_editor(self, model_factory: ModelFactory) -> None:
        """
        Single/Dual from the component editor.

        GIVEN: Q_FRAME_CLASS is not on the flight controller yet and the component editor says Single/Dual
        WHEN: The assigned motors are read
        THEN: Throttle left and right count as Motors 1 and 2
        """
        model = model_factory(frame_class="Single/Dual")

        assert model.assigned_motor_numbers({1: OutputSetup(73), 2: OutputSetup(74)}) == {1, 2}

    def test_throttles_are_not_motors_on_other_frames(self, model_factory: ModelFactory) -> None:
        """
        Throttles are not motors on other frames.

        GIVEN: A Quad frame
        WHEN: Throttle left and right are assigned
        THEN: They are not counted as numbered motors
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1, "Q_FRAME_CLASS": 1})

        assert model.assigned_motor_numbers({1: OutputSetup(73), 2: OutputSetup(74)}) == set()

    @pytest.mark.parametrize("code", [81, 160, 179])
    def test_boost_throttle_and_high_motors_are_motors(self, model_factory: ModelFactory, code: int) -> None:
        """
        Boost throttle and Motors 13-32 are motors.

        GIVEN: Boost throttle or Motor 13/32 on two outputs
        WHEN: The setup is planned
        THEN: They get the ESC range, no Safe travel, and a duplicate warning
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})
        setup = {1: OutputSetup(code), 2: OutputSetup(code)}

        planned = model.planned_parameters(setup)

        assert not model.needs_travel_limits(code)
        assert (planned["SERVO1_MIN"][0], planned["SERVO1_MAX"][0]) == (1000, 2000)
        assert model.duplicate_motor_warnings(setup)

    def test_motor_9_without_docs_is_warned_when_duplicated(self, model_factory: ModelFactory) -> None:
        """
        Motor 9 without docs is warned when duplicated.

        GIVEN: No parameter documentation and Motor 9 on two outputs
        WHEN: Duplicates are checked
        THEN: A warning is shown
        """
        model = model_factory(fc_parameters={"Q_ENABLE": 1})

        assert model.duplicate_motor_warnings({1: OutputSetup(82), 2: OutputSetup(82)})

    def test_assigned_output_beyond_the_banner_is_shown(self, model_factory: ModelFactory) -> None:
        """
        Assigned output beyond the banner is shown.

        GIVEN: The banner reports outputs 1-8 and SERVO12 is a tilt servo
        WHEN: The outputs are listed
        THEN: Outputs 1-12 are shown, so accepting does not forget the tilt servo
        """
        model = model_factory(banner=["RCOut: PWM:1-8"], fc_parameters={"SERVO12_FUNCTION": 41})

        outputs, message = model.output_numbers()

        assert outputs == list(range(1, 13))
        assert "SERVO12" in message

    def test_vtol_frame_class_counts_when_q_enable_is_0(self, model_factory: ModelFactory) -> None:
        """
        VTOL frame class counts when Q_ENABLE is 0.

        GIVEN: Plane firmware with the default Q_ENABLE 0 and a Quad frame class in the component editor
        WHEN: QuadPlane is checked
        THEN: It is a QuadPlane, so motors and tilt are offered
        """
        assert model_factory(fc_parameters={"Q_ENABLE": 0}, frame_class="Quad").is_quadplane()
        assert not model_factory(fc_parameters={"Q_ENABLE": 0}).is_quadplane()

    def test_narrowed_travel_starts_safe_and_is_kept(self, model_factory: ModelFactory) -> None:
        """
        Narrowed travel starts safe and is kept.

        GIVEN: SERVO1 is Aileron with 1350/1480/1650 already set
        WHEN: Step 11 is accepted again with Safe still ticked
        THEN: Safe starts ticked and SERVO1 travel is not rewritten
        """
        model = model_factory(
            fc_parameters={"SERVO1_FUNCTION": 4, "SERVO1_MIN": 1350, "SERVO1_TRIM": 1480, "SERVO1_MAX": 1650}
        )

        planned = model.planned_parameters({1: OutputSetup(4, safe=True)})

        assert model.initially_safe(1)
        assert not [name for name in planned if name.endswith(("_MIN", "_TRIM", "_MAX"))]

    def test_default_travel_starts_unticked(self, model_factory: ModelFactory) -> None:
        """
        Default travel starts unticked.

        GIVEN: SERVO1 is Aileron with the default 1100/1500/1900
        WHEN: The initial Safe state is read
        THEN: Safe is not ticked
        """
        model = model_factory(
            fc_parameters={"SERVO1_FUNCTION": 4, "SERVO1_MIN": 1100, "SERVO1_TRIM": 1500, "SERVO1_MAX": 1900}
        )

        assert not model.initially_safe(1)

    def test_changed_function_gets_new_safe_travel(self, model_factory: ModelFactory) -> None:
        """
        Changed function gets new safe travel.

        GIVEN: SERVO1 has narrowed travel but changes from Aileron to Elevator
        WHEN: The setup is planned with Safe ticked
        THEN: SERVO1 gets the safe travel values
        """
        model = model_factory(
            fc_parameters={"SERVO1_FUNCTION": 4, "SERVO1_MIN": 1350, "SERVO1_TRIM": 1480, "SERVO1_MAX": 1650}
        )

        planned = model.planned_parameters({1: OutputSetup(19, safe=True)})

        assert planned["SERVO1_MIN"][0] == 1400

    def test_edited_safe_values_replace_narrowed_travel(self, model_factory: ModelFactory) -> None:
        """
        Edited safe values replace narrowed travel.

        GIVEN: SERVO1 already has narrowed travel and Safe stays ticked
        WHEN: The user edits the safe values to 1300/1500/1700
        THEN: SERVO1 gets the edited values
        """
        model = model_factory(
            fc_parameters={"SERVO1_FUNCTION": 4, "SERVO1_MIN": 1400, "SERVO1_TRIM": 1500, "SERVO1_MAX": 1600}
        )
        model.safe_travel = TravelLimits(1300, 1500, 1700)

        planned = model.planned_parameters({1: OutputSetup(4, safe=True)})

        assert (planned["SERVO1_MIN"][0], planned["SERVO1_MAX"][0]) == (1300, 1700)


@pytest.mark.parametrize(
    "template",
    sorted(
        (Path(__file__).parents[2] / "ardupilot_methodic_configurator" / "vehicle_templates" / "ArduPlane").glob(
            "*/11_servo_outputs.param"
        )
    ),
    ids=lambda path: path.parent.name,
)
def test_plane_templates_start_with_no_reversed_outputs(template: Path) -> None:
    """
    Plane templates start with no reversed outputs.

    GIVEN: A Plane template's step 11 file
    WHEN: Its SERVOn_REVERSED lines are read
    THEN: Every one is 0, so all outputs start in the normal direction
    """
    reversed_lines = [
        line.strip()
        for line in template.read_text(encoding="utf-8").splitlines()
        if re.match(r"SERVO\d+_REVERSED\s*,\s*(?!0\b)", line)
    ]

    assert not reversed_lines


class TestAcceptSetup:
    """Accepting the setup puts the parameters in the normal parameter table."""

    def test_accepted_setup_is_staged_with_reasons(self, model_factory: ModelFactory) -> None:
        """
        Accepted setup is staged with reasons.

        GIVEN: SERVO1 Aileron with safe travel
        WHEN: The user accepts the setup
        THEN: Function and travel are added to the step with change reasons
        """
        model = model_factory()

        result = model.apply({1: OutputSetup(4, safe=True)})

        assert result.applied == ["SERVO1_FUNCTION", "SERVO1_MIN", "SERVO1_TRIM", "SERVO1_MAX", "SERVO1_REVERSED"]
        editor: SimpleNamespace = model._parameter_editor  # type: ignore[assignment] # pylint: disable=protected-access
        assert editor.current_step_parameters["SERVO1_TRIM"].get_new_value() == 1500
        assert editor.set_change_reason.call_count == 5
        assert "Upload" in result.message

    def test_values_already_staged_are_not_set_again(self, model_factory: ModelFactory) -> None:
        """
        Values already staged are not set again.

        GIVEN: SERVO1_FUNCTION is already staged as Aileron
        WHEN: The user accepts the same assignment
        THEN: Nothing is set and the user is told so
        """
        model = model_factory(staged={"SERVO1_FUNCTION": 4})

        result = model.apply({1: OutputSetup(4)})

        assert "SERVO1_FUNCTION" not in result.applied
        assert result.applied == ["SERVO1_MIN", "SERVO1_TRIM", "SERVO1_MAX", "SERVO1_REVERSED"]

    def test_parameters_that_cannot_be_added_are_reported(self, model_factory: ModelFactory) -> None:
        """
        Parameters that cannot be added are reported.

        GIVEN: The parameter editor refuses SERVO1_FUNCTION
        WHEN: The user accepts the setup
        THEN: The parameter is reported as not set
        """
        model = model_factory()
        editor: SimpleNamespace = model._parameter_editor  # type: ignore[assignment] # pylint: disable=protected-access
        editor.add_parameter_to_current_file.side_effect = InvalidParameterNameError("no")

        result = model.apply({1: OutputSetup(21)})

        assert result.failed == ["SERVO1_FUNCTION", "SERVO1_MIN", "SERVO1_TRIM", "SERVO1_MAX", "SERVO1_REVERSED"]
        assert "Could not set" in result.message

    def test_failed_value_update_is_reported(self, model_factory: ModelFactory) -> None:
        """
        Failed value update is reported.

        GIVEN: The parameter editor rejects the new value
        WHEN: The user accepts the setup
        THEN: The parameter is reported as not set
        """
        model = model_factory()
        editor: SimpleNamespace = model._parameter_editor  # type: ignore[assignment] # pylint: disable=protected-access
        editor.update_parameter_value.side_effect = lambda _name, _value: SimpleNamespace(
            status=ParameterValueUpdateStatus.ERROR
        )

        result = model.apply({2: OutputSetup(70)})

        assert result.failed == ["SERVO2_FUNCTION", "SERVO2_MIN", "SERVO2_TRIM", "SERVO2_MAX", "SERVO2_REVERSED"]
        assert not result.applied


@pytest.mark.parametrize("code", [33, 40, 70, 73, 74])
def test_every_motor_and_throttle_gets_1000_to_2000(model_factory: ModelFactory, code: int) -> None:
    """
    Every motor and throttle output gets the full 1000-2000 µs ESC range.

    GIVEN: A QuadPlane with a motor or throttle function on SERVO5, with safe travel ticked
    WHEN: The planned parameters are built
    THEN: SERVO5 gets MIN 1000, TRIM 1000 and MAX 2000, never the safe values
    """
    planned = model_factory(fc_parameters={"Q_ENABLE": 1}).planned_parameters({5: OutputSetup(code, safe=True)})

    assert (planned["SERVO5_MIN"][0], planned["SERVO5_TRIM"][0], planned["SERVO5_MAX"][0]) == (1000, 1000, 2000)
