"""
Data model for assigning multicopter motor functions to servo outputs.

This file is part of ArduPilot Methodic Configurator.
https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem_json_with_schema import FilesystemJSONWithSchema
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_vehicle_components_validation import FRAME_CLASS_DICT, PWM_OUT_PORTS

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor


_OUTPUT_NUMBERS_BY_FIRST_CONNECTION_TYPE = {
    PWM_OUT_PORTS[0]: tuple(range(1, 15)),
    PWM_OUT_PORTS[1]: (*range(9, 15), *range(1, 9)),
}

_NO_CHANGES_MESSAGE = _("All motor output functions are already assigned; no changes are needed.")
_MOTOR_OUTPUT_CHANGE_REASON = _("These are the vehicle's main engines. Their sequence may change later")
_TRICOPTER_FRAME_CLASS = 7
_TRICOPTER_YAW_MOTOR_NUMBER = 7
_TRICOPTER_YAW_OUTPUT_NUMBER = 7


def _as_mapping(value: object) -> Mapping[str, object]:
    """Return mapping-shaped JSON data, or an empty mapping for malformed values."""
    return value if isinstance(value, Mapping) else {}


class ServoOutRecommendationStatus(StrEnum):
    """Semantic outcome of a servo-output recommendation or apply operation."""

    RECOMMENDATIONS_AVAILABLE = "recommendations_available"
    NO_CHANGES = "no_changes"
    UNASSIGNED_MOTORS = "unassigned_motors"
    ERROR = "error"
    APPLIED = "applied"


class ServoOutDataModel:
    """Propose motor-output assignments from vehicle component and frame data."""

    def __init__(self, local_filesystem: "LocalFilesystem", parameter_editor: "ParameterEditor") -> None:
        self._local_filesystem = local_filesystem
        self._parameter_editor = parameter_editor
        self._motor_data_loader = FilesystemJSONWithSchema(
            json_filename="AP_Motors_test.json",
            schema_filename=str(Path("plugins", "AP_Motors_test_schema.json")),
        )

    def get_recommendations(self) -> tuple[dict[str, int], str, ServoOutRecommendationStatus]:
        """Return motor assignments, a user message, and its semantic status."""
        output_numbers = _OUTPUT_NUMBERS_BY_FIRST_CONNECTION_TYPE.get(self._get_connection_type())
        if output_numbers is None:
            return (
                {},
                _("Select either Main Out or AIO as the FC-to-ESC connection type before assigning outputs."),
                ServoOutRecommendationStatus.ERROR,
            )

        frame_class = self._get_frame_class()
        motor_data = self._motor_data_loader.load_json_data(str(Path(__file__).parent))
        motor_numbers = self._motor_numbers_for_frame_class(frame_class, motor_data or {})
        if motor_numbers is None:
            return (
                {},
                _("FRAME_CLASS %(frame_class)s does not have a supported motor-output mapping.")
                % {"frame_class": frame_class},
                ServoOutRecommendationStatus.ERROR,
            )
        if len(motor_numbers) > len(output_numbers):
            return (
                {},
                _("FRAME_CLASS %(frame_class)s requires more outputs than this plugin can assign.")
                % {"frame_class": frame_class},
                ServoOutRecommendationStatus.ERROR,
            )

        return self._recommend_motor_functions(output_numbers, motor_numbers, frame_class)

    def _recommend_motor_functions(
        self, output_numbers: tuple[int, ...], motor_numbers: tuple[int, ...], frame_class: int
    ) -> tuple[dict[str, int], str, ServoOutRecommendationStatus]:
        """Pair existing assignments with free outputs and describe any conflicts."""
        existing = self._existing_function_values()
        future_step_files = self._future_step_function_files()
        blocked_outputs = {
            name
            for name in future_step_files
            if name in {f"SERVO{number}_FUNCTION" for number in output_numbers} and self._is_unset(existing.get(name))
        }
        pinned_outputs = (
            {self._motor_function(_TRICOPTER_YAW_MOTOR_NUMBER): _TRICOPTER_YAW_OUTPUT_NUMBER}
            if frame_class == _TRICOPTER_FRAME_CLASS and _TRICOPTER_YAW_OUTPUT_NUMBER in output_numbers
            else {}
        )
        recommendations = self._recommend_assignments(output_numbers, motor_numbers, existing, pinned_outputs, blocked_outputs)
        assigned_functions = {self._function_number(value) for value in existing.values()} | set(recommendations.values())

        unassigned_motor_numbers = [
            motor_number for motor_number in motor_numbers if self._motor_function(motor_number) not in assigned_functions
        ]
        unassigned_message = self._unassigned_motors_message(unassigned_motor_numbers) if unassigned_motor_numbers else ""
        if recommendations:
            message = self._recommended_message(
                len(recommendations),
                tricopter_yaw_servo=(
                    frame_class == _TRICOPTER_FRAME_CLASS
                    and self._motor_function(_TRICOPTER_YAW_MOTOR_NUMBER) in recommendations.values()
                ),
            )
            if unassigned_message:
                message += f" {unassigned_message}"
            status = ServoOutRecommendationStatus.RECOMMENDATIONS_AVAILABLE
        elif unassigned_motor_numbers:
            message = unassigned_message
            status = ServoOutRecommendationStatus.UNASSIGNED_MOTORS
        else:
            message = _NO_CHANGES_MESSAGE
            status = ServoOutRecommendationStatus.NO_CHANGES
        if blocked_outputs:
            conflicts = ", ".join(
                f"{parameter_name} ({future_step_files[parameter_name]})" for parameter_name in sorted(blocked_outputs)
            )
            message += " " + _(
                "Skipped outputs with later saved changes because those steps would overwrite assignments: %(details)s."
            ) % {"details": conflicts}
        return recommendations, message, status

    def _recommend_assignments(
        self,
        output_numbers: tuple[int, ...],
        motor_numbers: tuple[int, ...],
        existing: Mapping[str, object],
        pinned: Mapping[int, int] | None = None,
        blocked_outputs: set[str] | None = None,
    ) -> dict[str, int]:
        """Pair missing motor functions with free outputs, honoring pinned functions."""
        pinned = pinned or {}
        blocked_outputs = blocked_outputs or set()
        assigned_functions = {self._function_number(value) for value in existing.values()}
        free_output_numbers = [
            output_number
            for output_number in output_numbers
            if output_number not in pinned.values()
            and self._is_unset(existing.get(f"SERVO{output_number}_FUNCTION"))
            and f"SERVO{output_number}_FUNCTION" not in blocked_outputs
        ]
        recommendations: dict[str, int] = {}
        for motor_number in motor_numbers:
            motor_function = self._motor_function(motor_number)
            if motor_function in assigned_functions:
                continue
            pinned_output = pinned.get(motor_function)
            if pinned_output is not None:
                pinned_name = f"SERVO{pinned_output}_FUNCTION"
                if pinned_name not in blocked_outputs and self._is_unset(existing.get(pinned_name)):
                    recommendations[pinned_name] = motor_function
                    assigned_functions.add(motor_function)
                continue
            if not free_output_numbers:
                break
            output_number = free_output_numbers.pop(0)
            recommendations[f"SERVO{output_number}_FUNCTION"] = motor_function
            assigned_functions.add(motor_function)
        return recommendations

    def apply_recommendations(self) -> tuple[list[str], str, ServoOutRecommendationStatus]:
        """Add and set every currently-unset recommended assignment in the open step."""
        recommendations, recommendation_message, recommendation_status = self.get_recommendations()
        if not recommendations:
            return [], recommendation_message, recommendation_status

        recommendation_prefix = self._recommended_message(
            len(recommendations),
            tricopter_yaw_servo=self._get_frame_class() == _TRICOPTER_FRAME_CLASS
            and self._motor_function(_TRICOPTER_YAW_MOTOR_NUMBER) in recommendations.values(),
        )
        unassigned_message = recommendation_message.removeprefix(recommendation_prefix).strip()

        applied: list[str] = []
        failed: list[str] = []
        for parameter_name, value in recommendations.items():
            if parameter_name not in self._parameter_editor.current_step_parameters:
                try:
                    if not self._parameter_editor.add_parameter_to_current_file(parameter_name):
                        failed.append(parameter_name)
                        continue
                except (InvalidParameterNameError, OperationNotPossibleError):
                    failed.append(parameter_name)
                    continue
            result = self._parameter_editor.update_parameter_value(parameter_name, str(value))
            if result.status in (ParameterValueUpdateStatus.UPDATED, ParameterValueUpdateStatus.UNCHANGED):
                if not self._is_tricopter_yaw_output(parameter_name):
                    self._parameter_editor.set_change_reason(parameter_name, _MOTOR_OUTPUT_CHANGE_REASON)
                applied.append(parameter_name)
            else:
                failed.append(parameter_name)

        if not applied:
            message = _("No servo output assignments could be applied.")
        else:
            message = _("Applied %(count)d motor output assignment(s).") % {"count": len(applied)}
        if failed:
            message += " " + _("Could not apply: %(parameters)s.") % {"parameters": ", ".join(failed)}
        if unassigned_message:
            message += " " + unassigned_message
        return applied, message, ServoOutRecommendationStatus.APPLIED if applied else ServoOutRecommendationStatus.ERROR

    def _is_tricopter_yaw_output(self, parameter_name: str) -> bool:
        return (
            self._get_frame_class() == _TRICOPTER_FRAME_CLASS
            and parameter_name == f"SERVO{_TRICOPTER_YAW_OUTPUT_NUMBER}_FUNCTION"
        )

    def _get_connection_type(self) -> str:
        data = _as_mapping(self._local_filesystem.vehicle_components_fs.data)
        components = _as_mapping(data.get("Components"))
        esc = _as_mapping(components.get("ESC"))
        connection = _as_mapping(esc.get("FC->ESC Connection"))
        return str(connection.get("Type", ""))

    def _get_frame_class(self) -> int:
        raw_value: object = self._parameter_editor.fc_parameters.get("FRAME_CLASS")
        if raw_value is None:
            raw_value = self._parameter_editor.fc_parameters.get("Q_FRAME_CLASS")
        if raw_value is None:
            data = _as_mapping(self._local_filesystem.vehicle_components_fs.data)
            components = _as_mapping(data.get("Components"))
            frame = _as_mapping(components.get("Frame"))
            specifications = _as_mapping(frame.get("Specifications"))
            frame_label = specifications.get("Frame class")
            frame_classes = FRAME_CLASS_DICT.get(self._local_filesystem.vehicle_type, FRAME_CLASS_DICT["ArduCopter"])
            raw_value = next((number for number, label in frame_classes.items() if label == frame_label), 0)
        staged_parameter = self._parameter_editor.current_step_parameters.get("FRAME_CLASS")
        if staged_parameter is not None and self._function_number(staged_parameter.get_new_value()):
            raw_value = staged_parameter.get_new_value()
        if not isinstance(raw_value, (int, float, str)):
            return 0
        try:
            return int(raw_value)
        except (ValueError, OverflowError):
            return 0

    def _existing_function_values(self) -> Mapping[str, object]:
        existing: dict[str, object] = {
            name: par.value
            for params in getattr(self._local_filesystem, "file_parameters", {}).values()
            for name, par in params.items()
            if name.startswith("SERVO") and name.endswith("_FUNCTION")
        }
        existing.update(
            {
                name: value
                for name, value in self._parameter_editor.fc_parameters.items()
                if name.startswith("SERVO") and name.endswith("_FUNCTION")
            }
        )
        existing.update(
            {
                name: parameter.get_new_value()
                for name, parameter in self._parameter_editor.current_step_parameters.items()
                if name.startswith("SERVO") and name.endswith("_FUNCTION")
            }
        )
        return existing

    def _future_step_function_files(self) -> dict[str, str]:
        """Map servo-function parameters saved after the active step to their first later file."""
        file_parameters = getattr(self._local_filesystem, "file_parameters", {})
        current_file = getattr(self._parameter_editor, "current_file", None)
        filenames = list(file_parameters) if isinstance(file_parameters, Mapping) else []
        if not isinstance(current_file, str) or current_file not in filenames:
            return {}

        future_files: dict[str, str] = {}
        for filename in filenames[filenames.index(current_file) + 1 :]:
            parameters = file_parameters[filename]
            if not isinstance(parameters, Mapping):
                continue
            for parameter_name in parameters:
                if parameter_name.startswith("SERVO") and parameter_name.endswith("_FUNCTION"):
                    future_files.setdefault(parameter_name, filename)
        return future_files

    @staticmethod
    def _motor_numbers_for_frame_class(frame_class: int, motor_data: Mapping[str, object]) -> tuple[int, ...] | None:
        """
        Return motor numbers from the first valid layout for ``frame_class``.

        Layouts sharing a frame class vary by frame type and geometry, but use the
        same motor-number set. This plugin only needs those numbers to derive
        ``SERVOx_FUNCTION`` values, so the first valid layout is sufficient.
        """
        layouts = motor_data.get("layouts", [])
        if not isinstance(layouts, list):
            return None
        for layout in layouts:
            if not isinstance(layout, Mapping) or layout.get("Class") != frame_class:
                continue
            motors = layout.get("motors")
            if not isinstance(motors, list):
                continue
            if not motors:
                continue
            motor_numbers: list[int] = []
            for motor in motors:
                if not isinstance(motor, Mapping):
                    break
                number = motor.get("Number")
                if not isinstance(number, int):
                    break
                motor_numbers.append(number)
            else:
                return tuple(motor_numbers)
        return None

    @staticmethod
    def _motor_function(motor_number: int) -> int:
        """Translate an ArduPilot motor number to its SERVOx_FUNCTION value."""
        if motor_number <= 8:
            return 32 + motor_number
        if motor_number <= 12:
            return 73 + motor_number
        return 147 + motor_number

    @staticmethod
    def _unassigned_motors_message(motor_numbers: list[int]) -> str:
        """Build a localized message for motors that are not routed to an output."""
        if len(motor_numbers) == 1:
            return _("Motor%(number)d is not assigned to any output.") % {"number": motor_numbers[0]}
        names = ", ".join(f"Motor{number}" for number in motor_numbers)
        return _("%(motors)s are not assigned to any output.") % {"motors": names}

    @staticmethod
    def _recommended_message(count: int, tricopter_yaw_servo: bool = False) -> str:
        """Build the localized message prefix used for proposed assignments."""
        message = _("Recommended %(count)d motor output assignment(s).") % {"count": count}
        if tricopter_yaw_servo:
            message += " " + _("SERVO7 is the tricopter yaw servo; connect it to a servo, not an ESC.")
        return message

    @staticmethod
    def _function_number(value: object) -> int | None:
        """Convert a configured function value to an integer when possible."""
        if not isinstance(value, (int, float, str)):
            return None
        try:
            numeric_value = float(value)
        except (ValueError, OverflowError):
            return None
        return int(numeric_value) if numeric_value.is_integer() else None

    @staticmethod
    def _is_unset(value: object) -> bool:
        if value is None or value == "":
            return True
        if not isinstance(value, (int, float, str)):
            return False
        try:
            return float(value) == 0
        except (ValueError, OverflowError):
            return False
