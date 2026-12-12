"""
Data model for the plane servo output setup plugin.

Lets the user pick the output functions a plane needs, assign them to the
servo outputs the flight controller actually has, and choose either the
ArduPilot default or a narrow "safe" travel range for every servo output.
The result is staged in the current configuration step so the normal
parameter editor writes it to the flight controller.

The number of outputs comes from the "RCOut:" line of the flight controller
banner, for example ``RCOut: PWM:1-8 DS600:9-12 NeoP:13``.

References:
    https://ardupilot.org/plane/docs/guide-servo-function.html
    https://ardupilot.org/copter/docs/parameters.html#servo1-function-servo-output-function

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later

"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterValueUpdateStatus,
)

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

FALLBACK_OUTPUT_COUNT = 16
MAX_OUTPUT_COUNT = 32
PWM_LOWEST = 800
PWM_HIGHEST = 2200
DISABLED_FUNCTION = 0
GPIO_FUNCTION = -1

DEFAULT_TRAVEL = (1100, 1500, 1900)
SAFE_TRAVEL = (1400, 1500, 1600)
# Motors and throttles use the full ESC range; trim sits at the minimum (motor off).
MOTOR_TRAVEL = (1000, 1000, 2000)

_RCOUT_RANGE = re.compile(r"[A-Za-z0-9]+:(\d+)(?:-(\d+))?")


class FunctionCategory(StrEnum):
    """Sections of the function checklist."""

    PRIMARY = "primary"
    PROPULSION = "propulsion"
    OTHER = "other"


@dataclass(frozen=True)
class ServoFunction:
    """One SERVOn_FUNCTION choice."""

    code: int
    label: str
    category: FunctionCategory
    is_motor: bool = False
    warn_if_duplicated: bool = False

    @property
    def display(self) -> str:
        """Dropdown text, with the parameter value so it matches the parameter table."""
        return f"{self.label} ({self.code})"


PRIMARY_FUNCTIONS: tuple[ServoFunction, ...] = (
    ServoFunction(4, _("Aileron"), FunctionCategory.PRIMARY),
    ServoFunction(19, _("Elevator"), FunctionCategory.PRIMARY),
    ServoFunction(21, _("Rudder"), FunctionCategory.PRIMARY),
    ServoFunction(2, _("Flap"), FunctionCategory.PRIMARY),
    ServoFunction(3, _("Flap auto"), FunctionCategory.PRIMARY),
    ServoFunction(24, _("Flaperon left"), FunctionCategory.PRIMARY),
    ServoFunction(25, _("Flaperon right"), FunctionCategory.PRIMARY),
    ServoFunction(77, _("Elevon left"), FunctionCategory.PRIMARY),
    ServoFunction(78, _("Elevon right"), FunctionCategory.PRIMARY),
    ServoFunction(79, _("V-tail left"), FunctionCategory.PRIMARY),
    ServoFunction(80, _("V-tail right"), FunctionCategory.PRIMARY),
)

# Twin-engine planes drive both engines from the same Throttle function, so only
# the left/right throttles are expected to be unique.
THROTTLE_FUNCTIONS: tuple[ServoFunction, ...] = (
    ServoFunction(70, _("Throttle"), FunctionCategory.PROPULSION, is_motor=True),
    ServoFunction(73, _("Throttle left"), FunctionCategory.PROPULSION, is_motor=True, warn_if_duplicated=True),
    ServoFunction(74, _("Throttle right"), FunctionCategory.PROPULSION, is_motor=True, warn_if_duplicated=True),
)

QUADPLANE_MOTOR_FUNCTIONS: tuple[ServoFunction, ...] = tuple(
    ServoFunction(
        33 + index,
        _("Motor %(number)d") % {"number": index + 1},
        FunctionCategory.PROPULSION,
        is_motor=True,
        warn_if_duplicated=True,
    )
    for index in range(8)
)

TILT_FUNCTIONS: tuple[ServoFunction, ...] = (
    ServoFunction(41, _("Tilt motors front"), FunctionCategory.PROPULSION),
    ServoFunction(75, _("Tilt motor front left"), FunctionCategory.PROPULSION),
    ServoFunction(76, _("Tilt motor front right"), FunctionCategory.PROPULSION),
    ServoFunction(45, _("Tilt motor rear"), FunctionCategory.PROPULSION),
    ServoFunction(46, _("Tilt motor rear left"), FunctionCategory.PROPULSION),
    ServoFunction(47, _("Tilt motor rear right"), FunctionCategory.PROPULSION),
)

TILT_CODES = frozenset(function.code for function in TILT_FUNCTIONS)

# Motors 9-12 (82-85) and 13-32 (160-179) live outside the 33-40 block; they are listed
# under "Everything else" on QuadPlanes. Boost throttle (81) is offered on every plane.
# All of them must never share an output or get servo travel limits.
_HIGH_MOTOR_CODES = frozenset(range(82, 86)) | frozenset(range(160, 180))
_OTHER_MOTOR_CODES = _HIGH_MOTOR_CODES | {81}

# Q_FRAME_CLASS 10 is the Single/Dual (tailsitter or bicopter) motor class. Its two
# motors are Throttle left (73) and Throttle right (74), so they are Motors 1 and 2.
SINGLE_DUAL_FRAME_CLASS = 10
# Ends the change reason of a Q_TAILSIT_ENABLE staged by the Single/Dual tailsitter choice. It is
# not translated, so the plugin still recognises its own value when the project is reopened in
# another language.
SINGLE_DUAL_TAILSITTER_MARKER = f"(Q_FRAME_CLASS {SINGLE_DUAL_FRAME_CLASS})"
# On a Tri frame (Q_FRAME_CLASS 7) Motor 7 drives the tail yaw servo, not an ESC. ArduPilot centres
# it on SERVO7_TRIM, so it needs servo travel; the 1000/1000/2000 ESC range would park it at an end stop.
TRI_FRAME_CLASS = 7
TRI_YAW_SERVO_FUNCTION = 39  # Motor 7
_SINGLE_DUAL_MOTOR_NUMBERS = {73: 1, 74: 2}

# Q_TILT_TYPE 3 makes a Single/Dual frame a bicopter tiltrotor. Without it the firmware
# turns an unconfigured Q_TAILSIT_ENABLE on for that frame, and a tailsitter must not
# also have Q_TILT_ENABLE set, or the flight controller refuses to boot.
TILT_TYPE_BICOPTER = 3


class SingleDualType(StrEnum):
    """What a Single/Dual frame with tilt servos is."""

    UNKNOWN = ""
    TAILSITTER = "tailsitter"
    BICOPTER = "bicopter"


# Q_TILT_MASK bit n is Motor n+1, for Motors 1-12.
TILT_MASK_MOTOR_COUNT = 12

# Used only when no parameter documentation is loaded.
_FALLBACK_OTHER_FUNCTIONS: Mapping[int, str] = {
    GPIO_FUNCTION: "GPIO",
    1: "RCPassThru",
    6: "Mount1Yaw",
    7: "Mount1Pitch",
    8: "Mount1Roll",
    10: "CameraTrigger",
    16: "DifferentialSpoilerLeft1",
    17: "DifferentialSpoilerRight1",
    26: "GroundSteering",
    27: "Parachute",
    29: "LandingGear",
    86: "DifferentialSpoilerLeft2",
    87: "DifferentialSpoilerRight2",
    110: "Airbrakes",
}


def parse_rcout_banner(banner_lines: Iterable[str]) -> list[int]:
    """
    Return the output numbers listed by the flight controller's "RCOut:" banner line.

    Outputs configured as GPIO are not listed by the firmware, so the result can have gaps.
    An empty list means no usable line was found ("RCOut: None", "RCOut: Initialising", or no line).
    """
    for line in banner_lines:
        text = line.strip()
        if not text.startswith("RCOut:"):
            continue
        outputs: set[int] = set()
        for match in _RCOUT_RANGE.finditer(text.removeprefix("RCOut:")):
            low = int(match.group(1))
            high = int(match.group(2) or low)
            if 1 <= low <= high <= MAX_OUTPUT_COUNT:
                outputs.update(range(low, high + 1))
        if outputs:
            return sorted(outputs)
    return []


@dataclass
class OutputSetup:
    """What the user chose for one servo output."""

    function: int = DISABLED_FUNCTION
    safe: bool = False


@dataclass
class TravelLimits:
    """MIN/TRIM/MAX for a servo output, in microseconds."""

    minimum: int
    trim: int
    maximum: int

    def as_tuple(self) -> tuple[int, int, int]:
        return (self.minimum, self.trim, self.maximum)


@dataclass
class ApplyResult:
    """Outcome of staging the setup in the current configuration step."""

    applied: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def message(self) -> str:
        if not self.applied and not self.failed:
            return _("Nothing to change: the outputs already match this setup.")
        if not self.applied:
            message = _("No servo output parameters could be set.")
        else:
            message = _(
                "Set %(count)d servo output parameter(s) in the parameter table. "
                "Upload them to the flight controller to apply the setup."
            ) % {"count": len(self.applied)}
        if self.failed:
            message += " " + _("Could not set: %(parameters)s.") % {"parameters": ", ".join(self.failed)}
        return message


class PlaneServoSetupDataModel:  # pylint: disable=too-many-public-methods, too-many-instance-attributes
    """Choose, assign and stage plane servo output functions and travel limits."""

    def __init__(
        self,
        flight_controller: "FlightController | None",
        local_filesystem: "LocalFilesystem",
        parameter_editor: "ParameterEditor",
    ) -> None:
        self._flight_controller = flight_controller
        self._local_filesystem = local_filesystem
        self._parameter_editor = parameter_editor
        self.safe_travel = TravelLimits(*SAFE_TRAVEL)
        self._initial_safe_travel = self.safe_travel
        self.safe_travel_edited = False
        self.default_travel = TravelLimits(*self._documented_default_travel())
        self.single_dual_type = self.initial_single_dual_type()

    # ------------------------------------------------------------------ outputs

    def output_numbers(self) -> tuple[list[int], str]:
        """Return the outputs to show and a sentence saying where the list came from."""
        banner: list[str] = list(getattr(self._flight_controller, "banner_text_buffer", []) or [])
        listed = parse_rcout_banner(banner)
        shown = max(listed) if listed else FALLBACK_OUTPUT_COUNT
        if listed:
            message = _("The flight controller reports %(count)d servo outputs.") % {"count": shown}
        else:
            message = _(
                "The flight controller did not report its servo outputs, so %(count)d are shown. "
                "Only assign outputs your flight controller has."
            ) % {"count": shown}
        # Never hide an output that already has a function, or accepting would forget it.
        assigned = [
            output for output in range(shown + 1, MAX_OUTPUT_COUNT + 1) if self.current_function(output) != DISABLED_FUNCTION
        ]
        if assigned:
            shown = max(assigned)
            message += " " + _("Outputs up to SERVO%(last)d are shown because they already have a function.") % {"last": shown}
        return list(range(1, shown + 1)), message

    # ---------------------------------------------------------------- functions

    def is_quadplane(self) -> bool:
        """
        QuadPlane when Q_ENABLE is set, or when the component editor has a VTOL frame class.

        Plane firmware defaults to Q_ENABLE 0, so a VTOL frame class picked in the component
        editor still counts before Q_ENABLE has been uploaded.
        """
        q_enable = self._current_value("Q_ENABLE")
        if q_enable is not None and q_enable >= 1:
            return True
        frame_class = self._component_frame_class()
        return bool(frame_class) and frame_class != "Undefined"

    def _component_frame_class(self) -> str:
        components = getattr(getattr(self._local_filesystem, "vehicle_components_fs", None), "data", None) or {}
        return str(components.get("Components", {}).get("Frame", {}).get("Specifications", {}).get("Frame class", ""))

    def is_single_dual_frame(self) -> bool:
        """
        Single/Dual motor class (tailsitters and bicopters).

        The component editor is the user's choice and comes first: Q_FRAME_CLASS on the flight
        controller is only synced from it in a later step, and defaults to Quad until then.
        """
        component = self._component_frame_class()
        if component and component != "Undefined":
            return component == "Single/Dual"
        frame_class = self._current_value("Q_FRAME_CLASS")
        return frame_class is not None and int(frame_class) == SINGLE_DUAL_FRAME_CLASS

    def is_tri_frame(self) -> bool:
        """Tri motor class; the component editor comes first, as for Single/Dual."""
        component = self._component_frame_class()
        if component and component != "Undefined":
            return component == "Tri"
        frame_class = self._current_value("Q_FRAME_CLASS")
        return frame_class is not None and int(frame_class) == TRI_FRAME_CLASS

    def is_tri_yaw_servo(self, code: int) -> bool:
        """Motor 7 on a Tri frame is the tail yaw servo."""
        return code == TRI_YAW_SERVO_FUNCTION and self.is_tri_frame()

    def initial_single_dual_type(self) -> SingleDualType:
        """
        Tailsitter or bicopter as far as the parameters can tell, otherwise unknown so the user chooses.

        A Q_TAILSIT_ENABLE staged in this step is the user's earlier choice and comes first. One on
        the flight controller proves nothing: the firmware turns it on by itself at boot on a
        Single/Dual frame (step 8 sets the frame class and reboots). Q_TILT_TYPE 3 means bicopter.
        """
        staged = getattr(self._parameter_editor, "current_step_parameters", {}).get("Q_TAILSIT_ENABLE")
        if staged is not None and (self._current_value("Q_TAILSIT_ENABLE") or 0) > 0:
            return SingleDualType.TAILSITTER
        if self._current_value("Q_TILT_TYPE") == TILT_TYPE_BICOPTER:
            return SingleDualType.BICOPTER
        return SingleDualType.UNKNOWN

    @staticmethod
    def _single_dual_tailsitter_reason() -> str:
        return f"{_('Single/Dual frame chosen as a tailsitter')} {SINGLE_DUAL_TAILSITTER_MARKER}"

    def _tailsitter_staged_by_single_dual_choice(self) -> bool:
        """True when Q_TAILSIT_ENABLE 1 is staged here by the Single/Dual tailsitter choice."""
        staged = getattr(self._parameter_editor, "current_step_parameters", {}).get("Q_TAILSIT_ENABLE")
        return (
            staged is not None
            and (self._current_value("Q_TAILSIT_ENABLE") or 0) > 0
            and str(getattr(staged, "change_reason", "") or "").rstrip().endswith(SINGLE_DUAL_TAILSITTER_MARKER)
        )

    def is_tailsitter(self, setup: Mapping[int, OutputSetup]) -> bool:
        """
        Tailsitters vector thrust with the tilt servos and must not have Q_TILT_ENABLE set.

        On a Single/Dual frame the user's choice decides. On any other frame a tilt servo means a
        tiltrotor, even when Q_TAILSIT_ENABLE is still on from an earlier frame: ArduPlane will not
        boot with both enabled, so the tiltrotor plan turns Q_TAILSIT_ENABLE off. A Q_TAILSIT_ENABLE
        staged here by the Single/Dual tailsitter choice no longer applies once the frame class
        changes, so it does not make another frame a tailsitter; one on the flight controller still
        can (a quad tailsitter).
        """
        if self.is_single_dual_frame():
            return self.single_dual_type == SingleDualType.TAILSITTER
        if self.has_tilt_servo(setup) or self._tailsitter_staged_by_single_dual_choice():
            return False
        return (self._current_value("Q_TAILSIT_ENABLE") or 0) > 0

    def functions_by_category(self) -> dict[FunctionCategory, list[ServoFunction]]:
        """Return the checklist sections. Motors and tilt are only offered on QuadPlanes."""
        propulsion = list(THROTTLE_FUNCTIONS)
        if self.is_quadplane():
            propulsion = list(QUADPLANE_MOTOR_FUNCTIONS) + propulsion + list(TILT_FUNCTIONS)
        return {
            FunctionCategory.PRIMARY: list(PRIMARY_FUNCTIONS),
            FunctionCategory.PROPULSION: propulsion,
            FunctionCategory.OTHER: self._other_functions(),
        }

    def all_functions(self) -> dict[int, ServoFunction]:
        """Every function that can be offered, by code."""
        known = {function.code: function for function in (*QUADPLANE_MOTOR_FUNCTIONS, *TILT_FUNCTIONS)}
        for functions in self.functions_by_category().values():
            known.update({function.code: function for function in functions})
        return known

    def function_for_code(self, code: int) -> ServoFunction:
        """Return the function for a code, inventing a label for codes not in any list."""
        function = self.all_functions().get(code)
        if function is not None:
            return function
        if code == DISABLED_FUNCTION:
            return ServoFunction(DISABLED_FUNCTION, _("Disabled"), FunctionCategory.OTHER)
        return ServoFunction(
            code,
            _("Function"),
            FunctionCategory.OTHER,
            is_motor=code in _OTHER_MOTOR_CODES,
            warn_if_duplicated=code in _OTHER_MOTOR_CODES,
        )

    def _other_functions(self) -> list[ServoFunction]:
        documented = self._documented_function_names()
        source = documented or dict(_FALLBACK_OTHER_FUNCTIONS)
        listed = {function.code for function in (*PRIMARY_FUNCTIONS, *THROTTLE_FUNCTIONS)}
        listed |= {function.code for function in (*QUADPLANE_MOTOR_FUNCTIONS, *TILT_FUNCTIONS)}
        listed.add(DISABLED_FUNCTION)
        quadplane = self.is_quadplane()
        others = [
            ServoFunction(
                code,
                label,
                FunctionCategory.OTHER,
                is_motor=code in _OTHER_MOTOR_CODES,
                warn_if_duplicated=code in _OTHER_MOTOR_CODES,
            )
            for code, label in source.items()
            if code not in listed and (quadplane or code not in _HIGH_MOTOR_CODES)
        ]
        return sorted(others, key=lambda function: function.label.lower())

    def _documented_function_names(self) -> dict[int, str]:
        doc = getattr(self._local_filesystem, "doc_dict", {}) or {}
        values = doc.get("SERVO1_FUNCTION", {}).get("values", {}) or {}
        names: dict[int, str] = {}
        for code, label in values.items():
            try:
                names[int(float(code))] = str(label)
            except (TypeError, ValueError):
                continue
        return names

    def _documented_default_travel(self) -> tuple[int, int, int]:
        doc = getattr(self._local_filesystem, "doc_dict", {}) or {}
        result = []
        for suffix, fallback in zip(("MIN", "TRIM", "MAX"), DEFAULT_TRAVEL, strict=True):
            try:
                result.append(int(float(doc.get(f"SERVO1_{suffix}", {}).get("DefaultValue", fallback))))
            except (TypeError, ValueError):
                result.append(fallback)
        return result[0], result[1], result[2]

    # -------------------------------------------------------- current settings

    def current_function(self, output: int) -> int:
        """The function the output has now, from the step being edited or the flight controller."""
        value = self._current_value(f"SERVO{output}_FUNCTION")
        return DISABLED_FUNCTION if value is None else int(value)

    def initially_selected_codes(self, outputs: Iterable[int]) -> set[int]:
        """Functions already in use, so the checklist starts with them ticked."""
        return {code for code in (self.current_function(output) for output in outputs) if code != DISABLED_FUNCTION}

    def _current_value(self, name: str) -> float | None:
        staged = getattr(self._parameter_editor, "current_step_parameters", {}).get(name)
        if staged is not None:
            try:
                return float(staged.get_new_value())
            except (TypeError, ValueError):
                return None
        value = (getattr(self._parameter_editor, "fc_parameters", {}) or {}).get(name)
        if isinstance(value, (int, float)):
            return float(value)
        return None

    # --------------------------------------------------------------- checks

    def needs_travel_limits(self, code: int) -> bool:
        """Servos can use default or safe travel; motors, throttles, GPIO and unused outputs cannot."""
        if code in (DISABLED_FUNCTION, GPIO_FUNCTION):
            return False
        return self.is_tri_yaw_servo(code) or not self.function_for_code(code).is_motor

    def initially_safe(self, output: int) -> bool:
        """A servo output whose current travel is narrower than the ArduPilot default starts with Safe ticked."""
        if not self.needs_travel_limits(self.current_function(output)):
            return False
        minimum = self._current_value(f"SERVO{output}_MIN")
        maximum = self._current_value(f"SERVO{output}_MAX")
        if minimum is None or maximum is None:
            return False
        return minimum > self.default_travel.minimum or maximum < self.default_travel.maximum

    def keeps_current_travel(self, output: int, choice: OutputSetup) -> bool:
        """
        Leave an output's travel alone when it already has narrowed travel and nothing changed.

        Accepting step 11 again must not replace a safe or already-adjusted range on an output whose
        function stays the same and whose Safe box is still ticked. Once the user edits the safe
        travel values, even back to the preset, every ticked servo gets the edited values.
        """
        return (
            choice.safe
            and not self.safe_travel_edited
            and self.safe_travel == self._initial_safe_travel
            and choice.function == self.current_function(output)
            and self.initially_safe(output)
        )

    def is_motor_output(self, code: int) -> bool:
        """Motors and throttles always get the full 1000-2000 µs ESC range, except the Tri tail yaw servo."""
        return (
            code not in (DISABLED_FUNCTION, GPIO_FUNCTION)
            and self.function_for_code(code).is_motor
            and not self.is_tri_yaw_servo(code)
        )

    @staticmethod
    def motor_number(code: int) -> int | None:
        """Motors 1-8 are functions 33-40, 9-12 are 82-85 and 13-32 are 160-179; anything else is not numbered."""
        if 33 <= code <= 40:
            return code - 32
        if 82 <= code <= 85:
            return code - 73
        if 160 <= code <= 179:
            return code - 147
        return None

    def assigned_motor_numbers(self, setup: Mapping[int, OutputSetup]) -> set[int]:
        """Motor numbers that have an output. On a Single/Dual frame Throttle left and right are Motors 1 and 2."""
        single_dual = self.is_single_dual_frame()
        numbers = set()
        for choice in setup.values():
            if self.is_tri_yaw_servo(choice.function):
                continue  # The Tri tail yaw servo has no motor to tilt
            number = self.motor_number(choice.function)
            if number is None and single_dual:
                number = _SINGLE_DUAL_MOTOR_NUMBERS.get(choice.function)
            if number is not None:
                numbers.add(number)
        return numbers

    @staticmethod
    def has_tilt_servo(setup: Mapping[int, OutputSetup]) -> bool:
        """True when any output drives a tilt servo."""
        return any(choice.function in TILT_CODES for choice in setup.values())

    def initial_tilt_motors(self) -> set[int]:
        """Motors marked as tilting in the current Q_TILT_MASK."""
        mask = int(self._current_value("Q_TILT_MASK") or 0)
        return {bit + 1 for bit in range(TILT_MASK_MOTOR_COUNT) if mask & (1 << bit)}

    @staticmethod
    def tilt_mask(motors: Iterable[int]) -> int:
        """Q_TILT_MASK value for these motor numbers."""
        return sum(1 << (motor - 1) for motor in set(motors) if 1 <= motor <= TILT_MASK_MOTOR_COUNT)

    def validate_tilt(self, setup: Mapping[int, OutputSetup], tilt_motors: Iterable[int]) -> str:
        """Return an error sentence, or an empty string when the tilt choice is usable."""
        if self.has_tilt_servo(setup) and self.is_single_dual_frame() and self.single_dual_type == SingleDualType.UNKNOWN:
            return _("A tilt servo is assigned on a Single/Dual frame. Choose tailsitter or bicopter in section 4.")
        if self.is_tailsitter(setup):
            return ""
        if self.has_tilt_servo(setup) and not set(tilt_motors) & self.assigned_motor_numbers(setup):
            return _("A tilt servo is assigned. Tick the motors that tilt in section 4.")
        return ""

    def duplicate_motor_warnings(self, setup: Mapping[int, OutputSetup]) -> list[str]:
        """One sentence for each motor function that is assigned to more than one output."""
        outputs_by_code: dict[int, list[int]] = {}
        for output, choice in setup.items():
            outputs_by_code.setdefault(choice.function, []).append(output)
        warnings = []
        for code, outputs in sorted(outputs_by_code.items()):
            if len(outputs) < 2 or not self.function_for_code(code).warn_if_duplicated:
                continue
            warnings.append(
                _("%(function)s is assigned to more than one output: %(outputs)s.")
                % {
                    "function": self.function_for_code(code).display,
                    "outputs": ", ".join(f"SERVO{output}" for output in sorted(outputs)),
                }
            )
        return warnings

    @staticmethod
    def validate_travel(limits: TravelLimits) -> str:
        """Return an error sentence, or an empty string when the limits are usable."""
        if not all(PWM_LOWEST <= value <= PWM_HIGHEST for value in limits.as_tuple()):
            return _("Travel limits must be between %(low)d and %(high)d µs.") % {"low": PWM_LOWEST, "high": PWM_HIGHEST}
        if not limits.minimum < limits.trim < limits.maximum:
            return _("Travel limits need minimum < trim < maximum.")
        return ""

    # ------------------------------------------------------------- staging

    def planned_parameters(
        self, setup: Mapping[int, OutputSetup], tilt_motors: Iterable[int] = ()
    ) -> dict[str, tuple[int, str]]:
        """Parameter values and change reasons the setup will write."""
        planned: dict[str, tuple[int, str]] = {}
        for output, choice in sorted(setup.items()):
            name = f"SERVO{output}_FUNCTION"
            if choice.function != DISABLED_FUNCTION or self.current_function(output) != DISABLED_FUNCTION:
                planned[name] = (choice.function, _("Assigned in the servo output setup"))
            if self.is_motor_output(choice.function):
                limits = TravelLimits(*MOTOR_TRAVEL)
                reason = _("Full ESC range for motors and throttles")
            elif self.needs_travel_limits(choice.function):
                limits = self.safe_travel if choice.safe else self.default_travel
                reason = (
                    _("Tri tail yaw servo (Motor 7): servo travel, centred on trim. Trims and travel are set later")
                    if self.is_tri_yaw_servo(choice.function)
                    else _("Safe travel so servos are not over-driven when first powered. Trims and travel are set later")
                    if choice.safe
                    else _("ArduPilot default travel. Trims and travel are set later")
                )
            else:
                continue
            if not self.keeps_current_travel(output, choice):
                for suffix, value in zip(("MIN", "TRIM", "MAX"), limits.as_tuple(), strict=True):
                    planned[f"SERVO{output}_{suffix}"] = (value, reason)
            planned[f"SERVO{output}_REVERSED"] = (
                0,
                _("Normal direction for the first power-up. Servo directions are set later"),
            )
        if self.is_quadplane():
            planned.update(self._planned_tilt(setup, tilt_motors))
        return planned

    def _planned_tilt(self, setup: Mapping[int, OutputSetup], tilt_motors: Iterable[int]) -> dict[str, tuple[int, str]]:
        """
        Q_TILT_ENABLE follows the tilt servos; Q_TILT_MASK lists the tilting motors that have outputs.

        A tailsitter always gets Q_TILT_ENABLE 0. On a Single/Dual frame the user's tailsitter or
        bicopter choice also sets Q_TAILSIT_ENABLE, and a bicopter gets Q_TILT_TYPE 3.
        """
        single_dual = self.is_single_dual_frame() and self.has_tilt_servo(setup)
        if self.is_tailsitter(setup):
            planned = {"Q_TILT_ENABLE": (0, _("Tailsitters vector thrust with the tilt servos, not tiltrotor"))}
            # The user's tailsitter choice is written even before any tilt servo is assigned, so it
            # is kept when step 11 is opened again and cannot fall back to an earlier bicopter.
            if self.is_single_dual_frame():
                planned["Q_TAILSIT_ENABLE"] = (1, self._single_dual_tailsitter_reason())
                if self._current_value("Q_TILT_TYPE") == TILT_TYPE_BICOPTER:
                    planned["Q_TILT_TYPE"] = (0, _("A vectored tailsitter is not a bicopter tiltrotor"))
            return planned
        if not self.has_tilt_servo(setup):
            planned = {"Q_TILT_ENABLE": (0, _("No tilt servo is assigned to an output"))}
            # The bicopter choice is written before any tilt servo is assigned too, so it is kept
            # when step 11 is opened again and cannot fall back to an earlier tailsitter.
            if self.is_single_dual_frame() and self.single_dual_type == SingleDualType.BICOPTER:
                planned["Q_TILT_TYPE"] = (TILT_TYPE_BICOPTER, _("Single/Dual frame chosen as a bicopter tiltrotor"))
                planned["Q_TAILSIT_ENABLE"] = (0, _("A bicopter tiltrotor is not a tailsitter"))
            elif not self.is_single_dual_frame() and self._tailsitter_staged_by_single_dual_choice():
                planned["Q_TAILSIT_ENABLE"] = (0, _("The Single/Dual tailsitter choice does not apply to this frame class"))
            return planned
        motors = sorted(set(tilt_motors) & self.assigned_motor_numbers(setup))
        planned = {
            "Q_TILT_ENABLE": (1, _("A tilt servo is assigned to an output")),
            "Q_TILT_MASK": (
                self.tilt_mask(motors),
                _("Tilting motors: %(motors)s") % {"motors": ", ".join(str(motor) for motor in motors) or _("none")},
            ),
        }
        if single_dual and self.single_dual_type == SingleDualType.BICOPTER:
            planned["Q_TILT_TYPE"] = (TILT_TYPE_BICOPTER, _("Single/Dual frame chosen as a bicopter tiltrotor"))
            planned["Q_TAILSIT_ENABLE"] = (0, _("A bicopter tiltrotor is not a tailsitter"))
        elif not self.is_single_dual_frame():
            # Left over from an earlier Single/Dual tailsitter or bicopter setup.
            if (self._current_value("Q_TAILSIT_ENABLE") or 0) > 0:
                planned["Q_TAILSIT_ENABLE"] = (0, _("A tiltrotor is not a tailsitter; ArduPlane will not boot with both"))
            if self._current_value("Q_TILT_TYPE") == TILT_TYPE_BICOPTER:
                planned["Q_TILT_TYPE"] = (0, _("Bicopter tilt is only for Single/Dual frames"))
        return planned

    def apply(self, setup: Mapping[int, OutputSetup], tilt_motors: Iterable[int] = ()) -> ApplyResult:
        """Add every planned parameter to the current step and set its value and reason."""
        result = ApplyResult()
        editor = self._parameter_editor
        for name, (value, reason) in self.planned_parameters(setup, tilt_motors).items():
            current = self._current_value(name)
            if current is not None and current == value and name in editor.current_step_parameters:
                continue
            if name not in editor.current_step_parameters:
                try:
                    if not editor.add_parameter_to_current_file(name):
                        result.failed.append(name)
                        continue
                except (InvalidParameterNameError, OperationNotPossibleError):
                    result.failed.append(name)
                    continue
            update = editor.update_parameter_value(name, str(value))
            if update.status in (ParameterValueUpdateStatus.UPDATED, ParameterValueUpdateStatus.UNCHANGED):
                editor.set_change_reason(name, reason)
                result.applied.append(name)
            else:
                result.failed.append(name)
        return result
