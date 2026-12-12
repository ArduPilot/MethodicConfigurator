"""
GUI for the plane servo output setup plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Callable
from functools import partial
from tkinter import ttk
from tkinter.messagebox import askyesno, showerror, showinfo

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_collapsible_label_frame import CollapsibleLabelFrame
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip
from ardupilot_methodic_configurator.plugins.data_model_plane_servo_setup import (
    DISABLED_FUNCTION,
    MOTOR_TRAVEL,
    TILT_MASK_MOTOR_COUNT,
    FunctionCategory,
    OutputSetup,
    PlaneServoSetupDataModel,
    ServoFunction,
    SingleDualType,
    TravelLimits,
)
from ardupilot_methodic_configurator.plugins.frontend_tkinter_helpers import refresh_parameter_editor_table
from ardupilot_methodic_configurator.plugins.plugin_constants import PLUGIN_PLANE_SERVO_SETUP
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext, plugin_factory
from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginPauseReason

_SECTION_TITLES = {
    FunctionCategory.PRIMARY: _("Primary controls"),
    FunctionCategory.PROPULSION: _("Propulsion"),
    FunctionCategory.OTHER: _("Everything else"),
}
_SECTION_COLUMNS = {FunctionCategory.PRIMARY: 2, FunctionCategory.PROPULSION: 2, FunctionCategory.OTHER: 2}
_WRAP = 560


class PlaneServoSetupView(ttk.Frame):  # pylint: disable=too-many-ancestors, too-many-instance-attributes
    """Pick plane output functions, assign them to outputs and choose their travel limits."""

    def __init__(self, parent: tk.Frame | ttk.Frame, model: PlaneServoSetupDataModel, base_window: BaseWindow) -> None:
        super().__init__(parent)
        self.model = model
        self.base_window = base_window
        self.safe_travel_vars = [tk.StringVar(value=str(value)) for value in model.safe_travel.as_tuple()]
        # Tcl keeps each trace callback, and so this view, alive until the trace is removed in destroy().
        self._safe_travel_traces = [
            (variable, variable.trace_add("write", self._on_safe_travel_edited)) for variable in self.safe_travel_vars
        ]
        self.warning_text = tk.StringVar(value="")
        initial_tilt = model.initial_tilt_motors()
        self.tilt_motor_selected = {
            motor: tk.BooleanVar(value=motor in initial_tilt) for motor in range(1, TILT_MASK_MOTOR_COUNT + 1)
        }
        self.tilt_status = tk.StringVar(value="")
        self.single_dual_choice = tk.StringVar(value=model.single_dual_type.value)
        self._build()
        # The inline component editor can change the frame class without reloading this view,
        # so check it again whenever the pointer comes back to the view.
        self.bind("<Enter>", lambda _event: self.sync_with_frame(), add="+")

    def _frame_signature(self) -> tuple[bool, bool, bool]:
        quadplane = self.model.is_quadplane()
        return quadplane, quadplane and self.model.is_single_dual_frame(), quadplane and self.model.is_tri_frame()

    def _build(self) -> None:
        """Build every section for the current frame. Called again when the frame class changes."""
        model = self.model
        self._built_for_frame = self._frame_signature()
        self.outputs, self.outputs_message = model.output_numbers()
        self.functions_by_category = model.functions_by_category()
        self.function_selected: dict[int, tk.BooleanVar] = {}
        self.output_function: dict[int, tk.StringVar] = {}
        self.output_safe: dict[int, tk.BooleanVar] = {}
        self.output_combobox: dict[int, ttk.Combobox] = {}
        self.output_safe_check: dict[int, ttk.Checkbutton] = {}
        self._display_to_code: dict[str, int] = {}
        self.tilt_motor_check: dict[int, ttk.Checkbutton] = {}

        self.scroll: ScrollFrame = ScrollFrame(self)
        self.scroll.pack(fill="both", expand=True)
        body = self.scroll.view_port

        self._build_function_checklist(body)
        self._build_output_table(body)
        self._build_travel_section(body)
        if model.is_quadplane():
            self._build_tilt_section(body)
        accept = ttk.Button(body, text=_("Accept servo setup"), command=self._on_accept)
        accept.pack(pady=(4, 10))
        show_tooltip(
            accept,
            _(
                "Put these functions, travel limits and tilt settings in the parameter table. "
                "Upload them to write them to the flight controller."
            ),
        )

        self._refresh_choices()

    def sync_with_frame(self) -> bool:
        """
        Rebuild the view when the frame class changed since it was built, keeping the user's choices.

        Returns True when the view was rebuilt.
        """
        if self._frame_signature() == self._built_for_frame:
            return False
        offered_before = set(self.function_selected)
        ticked = {code for code, variable in self.function_selected.items() if variable.get()}
        setup = self.current_setup()
        if self.model.is_single_dual_frame() and self.model.single_dual_type == SingleDualType.UNKNOWN:
            self.model.single_dual_type = self.model.initial_single_dual_type()
        self.single_dual_choice.set(self.model.single_dual_type.value)
        self.scroll.destroy()
        self._build()
        for code, variable in self.function_selected.items():
            if code in offered_before:
                variable.set(code in ticked)
        self._refresh_choices()
        offered = set(self.function_selected) | {DISABLED_FUNCTION}
        for output, choice in setup.items():
            if output not in self.output_function:
                continue
            current = self.model.current_function(output)
            # A function this frame no longer offers (e.g. a motor after leaving QuadPlane) goes back
            # to the output's current value, so the dropdown never shows something Accept won't write.
            code = choice.function if choice.function in offered or choice.function == current else current
            self.output_function[output].set(self.model.function_for_code(code).display)
            self.output_safe[output].set(choice.safe and self.model.needs_travel_limits(code))
        self._refresh_choices()
        return True

    def _on_safe_travel_edited(self, *_args: object) -> None:
        self.model.safe_travel_edited = True

    def destroy(self) -> None:
        """Remove the Safe-travel traces so a closed view and its model can be freed."""
        for variable, trace_id in self._safe_travel_traces:
            variable.trace_remove("write", trace_id)
        self._safe_travel_traces = []
        super().destroy()

    # ------------------------------------------------------------------ layout

    def _build_function_checklist(self, body: ttk.Frame) -> None:
        frame = ttk.LabelFrame(body, text=_("1. Tick the functions this plane needs"))
        frame.pack(fill="x", padx=6, pady=(6, 4))
        initially_selected = self.model.initially_selected_codes(self.outputs)
        for category, functions in self.functions_by_category.items():
            section = CollapsibleLabelFrame(frame, text=_SECTION_TITLES[category], expanded=category != FunctionCategory.OTHER)
            section.pack(fill="x", padx=4, pady=2)
            columns = _SECTION_COLUMNS[category]
            for index, function in enumerate(functions):
                variable = tk.BooleanVar(value=function.code in initially_selected)
                self.function_selected[function.code] = variable
                ttk.Checkbutton(
                    section.content_frame,
                    text=function.display,
                    variable=variable,
                    command=partial(self._on_function_toggled, function.code),
                ).grid(row=index // columns, column=index % columns, sticky="w", padx=4)

    def _build_output_table(self, body: ttk.Frame) -> None:
        frame = ttk.LabelFrame(body, text=_("2. Assign a function to each servo output"))
        frame.pack(fill="x", padx=6, pady=4)
        ttk.Label(frame, text=self.outputs_message, wraplength=_WRAP, justify="left").grid(
            row=0, column=0, columnspan=3, sticky="w", padx=4, pady=(2, 4)
        )
        ttk.Label(frame, text=_("Output")).grid(row=1, column=0, sticky="w", padx=4)
        ttk.Label(frame, text=_("Function")).grid(row=1, column=1, sticky="w", padx=4)
        ttk.Label(frame, text=_("Safe travel")).grid(row=1, column=2, sticky="w", padx=4)
        for row, output in enumerate(self.outputs, start=2):
            current = self.model.function_for_code(self.model.current_function(output))
            self.output_function[output] = tk.StringVar(value=current.display)
            self.output_safe[output] = tk.BooleanVar(value=self.model.initially_safe(output))
            ttk.Label(frame, text=f"SERVO{output}").grid(row=row, column=0, sticky="w", padx=4)
            combobox = ttk.Combobox(frame, textvariable=self.output_function[output], state="readonly", width=32)
            combobox.grid(row=row, column=1, sticky="w", padx=4, pady=1)
            combobox.configure(postcommand=self._marker_for(combobox))
            combobox.bind("<<ComboboxSelected>>", lambda _event: self._on_assignment_changed())
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                combobox.bind(sequence, self._scroll_page_instead)
            show_tooltip(
                combobox, _("Function for output %(output)d. Only ticked functions are offered.") % {"output": output}
            )
            self.output_combobox[output] = combobox
            check = ttk.Checkbutton(frame, variable=self.output_safe[output])
            check.grid(row=row, column=2, padx=4)
            show_tooltip(
                check,
                _(
                    "Use the safe travel limits on this servo. Not available for motors and throttles. "
                    "Starts ticked when the servo's travel is already narrower than the default. "
                    "That travel is kept while the box stays ticked and the function is unchanged, "
                    "unless you edit the safe travel values: then every ticked servo gets them."
                ),
            )
            self.output_safe_check[output] = check
        ttk.Label(frame, textvariable=self.warning_text, foreground="red", wraplength=_WRAP, justify="left").grid(
            row=len(self.outputs) + 2, column=0, columnspan=3, sticky="w", padx=4, pady=(4, 2)
        )

    def _build_travel_section(self, body: ttk.Frame) -> None:
        frame = ttk.LabelFrame(body, text=_("3. Servo travel limits"))
        frame.pack(fill="x", padx=6, pady=4)
        default = self.model.default_travel
        ttk.Label(
            frame,
            text=_(
                "Safe travel stops servos and control surfaces from being over-driven when they are first set up "
                "and powered. Unticked servos get the ArduPilot defaults (%(min)d/%(trim)d/%(max)d µs). "
                "Motors and throttles always get %(motor_min)d/%(motor_max)d µs. "
                "Every used output is set to normal direction (not reversed). "
                "Servo trims, travel and directions are adjusted in a later step."
            )
            % {
                "min": default.minimum,
                "trim": default.trim,
                "max": default.maximum,
                "motor_min": MOTOR_TRAVEL[0],
                "motor_max": MOTOR_TRAVEL[2],
            },
            wraplength=_WRAP,
            justify="left",
        ).grid(row=0, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 4))
        for column, label in enumerate((_("Safe minimum"), _("Safe trim"), _("Safe maximum"))):
            ttk.Label(frame, text=label).grid(row=1, column=column * 2, sticky="e", padx=(4, 2))
            entry = ttk.Entry(frame, textvariable=self.safe_travel_vars[column], width=6)
            entry.grid(row=1, column=column * 2 + 1, sticky="w", padx=(0, 8))
            show_tooltip(entry, _("Safe travel limit in microseconds"))
        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=6, sticky="w", padx=4, pady=4)
        safe_all = ttk.Button(buttons, text=_("Use safe travel on all servos"), command=lambda: self._set_all_safe(safe=True))
        safe_all.pack(side="left", padx=(0, 6))
        show_tooltip(safe_all, _("Tick safe travel on every servo output. Motors and throttles are skipped."))
        default_all = ttk.Button(
            buttons, text=_("Use default travel on all servos"), command=lambda: self._set_all_safe(safe=False)
        )
        default_all.pack(side="left")
        show_tooltip(default_all, _("Untick safe travel on every output so servos get the ArduPilot defaults."))

    def _build_tilt_section(self, body: ttk.Frame) -> None:
        frame = ttk.LabelFrame(body, text=_("4. Tilt rotors and tailsitters"))
        frame.pack(fill="x", padx=6, pady=4)
        ttk.Label(
            frame,
            text=_(
                "On a tiltrotor, assigning a tilt servo sets Q_TILT_ENABLE to 1 and Q_TILT_MASK lists the motors "
                "ticked here. Only motors that have an output can be ticked. Without a tilt servo, and on a "
                "tailsitter (whose tilt servos vector the thrust), Q_TILT_ENABLE is set to 0."
            ),
            wraplength=_WRAP,
            justify="left",
        ).grid(row=0, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 4))
        if self.model.is_single_dual_frame():
            self._build_single_dual_choice(frame)
        for motor, variable in self.tilt_motor_selected.items():
            check = ttk.Checkbutton(frame, text=_("Motor %(number)d") % {"number": motor}, variable=variable)
            check.grid(row=2 + (motor - 1) // 6, column=(motor - 1) % 6, sticky="w", padx=4)
            show_tooltip(check, _("Tick if this motor tilts with the tilt servos"))
            self.tilt_motor_check[motor] = check
        ttk.Label(frame, textvariable=self.tilt_status, wraplength=_WRAP, justify="left").grid(
            row=4, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 4)
        )

    def _build_single_dual_choice(self, frame: ttk.LabelFrame) -> None:
        """A Single/Dual frame with tilt servos is either a vectored tailsitter or a bicopter tiltrotor."""
        row = ttk.Frame(frame)
        row.grid(row=1, column=0, columnspan=6, sticky="w", padx=4, pady=(0, 4))
        ttk.Label(row, text=_("This Single/Dual frame is a:")).pack(side="left", padx=(0, 6))
        choices = (
            (
                SingleDualType.TAILSITTER,
                _("Vectored tailsitter"),
                _("Tilt servos vector the thrust. Sets Q_TAILSIT_ENABLE 1 and Q_TILT_ENABLE 0."),
            ),
            (
                SingleDualType.BICOPTER,
                _("Bicopter tiltrotor"),
                _(
                    "Tilt servos tilt the motors. Sets Q_TILT_ENABLE 1, Q_TILT_TYPE 3 (Bicopter) and Q_TAILSIT_ENABLE 0. "
                    "Throttle left and right are Motors 1 and 2."
                ),
            ),
        )
        for value, text, tip in choices:
            radio = ttk.Radiobutton(
                row, text=text, value=value.value, variable=self.single_dual_choice, command=self._on_single_dual_changed
            )
            radio.pack(side="left", padx=(0, 8))
            show_tooltip(radio, tip)

    def _on_single_dual_changed(self) -> None:
        self.model.single_dual_type = SingleDualType(self.single_dual_choice.get())
        self._update_tilt_section(self.current_setup())

    # ----------------------------------------------------------------- updates

    def _selected_functions(self) -> list[ServoFunction]:
        return [
            function
            for functions in self.functions_by_category.values()
            for function in functions
            if self.function_selected[function.code].get()
        ]

    def _on_function_toggled(self, code: int) -> None:
        """Unticking a function clears it from every output that uses it."""
        if not self.function_selected[code].get():
            disabled = self.model.function_for_code(DISABLED_FUNCTION).display
            for output in self.outputs:
                if self._code_for_output(output) == code:
                    self.output_function[output].set(disabled)
        self._refresh_choices()

    def assigned_codes(self) -> set[int]:
        """Functions currently chosen on at least one output."""
        return {self._code_for_output(output) for output in self.outputs} - {DISABLED_FUNCTION}

    def _marker_for(self, combobox: ttk.Combobox) -> Callable[[], None]:
        """Colour the dropdown list once Tk has filled it, just after it opens."""

        def mark() -> None:
            self.after_idle(self._mark_assigned_items, combobox)

        return mark

    def _mark_assigned_items(self, combobox: ttk.Combobox) -> None:
        """Show functions already used on an output in red in the open dropdown list."""
        # On macOS (aqua) the dropdown is a native menu without the Tk listbox, so it can't be coloured.
        if self.tk.call("tk", "windowingsystem") == "aqua":
            return
        listbox = f"{self.tk.call('ttk::combobox::PopdownWindow', combobox)}.f.l"
        assigned = self.assigned_codes()
        try:
            for index, display in enumerate(combobox.cget("values")):
                colour = "red" if self._display_to_code.get(str(display)) in assigned else ""
                self.tk.call(listbox, "itemconfigure", index, "-foreground", colour)
        except tk.TclError:
            return  # The colouring is only a hint; a Tk build without this listbox simply shows no colours.

    def _scroll_page_instead(self, event: tk.Event) -> str:
        """The mouse wheel scrolls the page and never changes a dropdown's function."""
        self.scroll.on_mouse_wheel(event)
        return "break"

    def _refresh_choices(self) -> None:
        """Offer Disabled, every ticked function, and anything an output already uses."""
        choices = [self.model.function_for_code(DISABLED_FUNCTION), *self._selected_functions()]
        offered = {function.code for function in choices}
        for output in self.outputs:
            code = self._code_for_output(output)
            if code not in offered:
                choices.append(self.model.function_for_code(code))
                offered.add(code)
        self._display_to_code = {function.display: function.code for function in choices}
        values = [function.display for function in choices]
        for combobox in self.output_combobox.values():
            combobox.configure(values=values)
        self._on_assignment_changed()

    def _code_for_output(self, output: int) -> int:
        display = self.output_function[output].get()
        if display in self._display_to_code:
            return self._display_to_code[display]
        return self.model.current_function(output)

    def _on_assignment_changed(self) -> None:
        for output, check in self.output_safe_check.items():
            if self.model.needs_travel_limits(self._code_for_output(output)):
                check.state(["!disabled"])
            else:
                self.output_safe[output].set(False)
                check.state(["disabled"])
        setup = self.current_setup()
        self.warning_text.set("\n".join(self.model.duplicate_motor_warnings(setup)))
        self._update_tilt_section(setup)

    def _update_tilt_section(self, setup: dict[int, OutputSetup]) -> None:
        """Tilt motors can be ticked only with a tilt servo assigned, and only for motors that have an output."""
        if not self.tilt_motor_check:
            return
        has_tilt = self.model.has_tilt_servo(setup)
        if self.model.is_tailsitter(setup):
            for check in self.tilt_motor_check.values():
                check.state(["disabled"])
            self.tilt_status.set(_("Tailsitter: its tilt servos vector the thrust, so Q_TILT_ENABLE will be set to 0."))
            return
        if has_tilt and self.model.is_single_dual_frame() and self.model.single_dual_type == SingleDualType.UNKNOWN:
            for check in self.tilt_motor_check.values():
                check.state(["disabled"])
            self.tilt_status.set(_("Choose whether this Single/Dual frame is a vectored tailsitter or a bicopter tiltrotor."))
            return
        assigned = self.model.assigned_motor_numbers(setup)
        for motor, check in self.tilt_motor_check.items():
            check.state(["!disabled"] if has_tilt and motor in assigned else ["disabled"])
        if has_tilt:
            self.tilt_status.set(_("A tilt servo is assigned: Q_TILT_ENABLE will be set to 1."))
        else:
            self.tilt_status.set(_("No tilt servo is assigned: Q_TILT_ENABLE will be set to 0."))

    def selected_tilt_motors(self) -> set[int]:
        """Ticked tilt motors."""
        return {motor for motor, variable in self.tilt_motor_selected.items() if variable.get()}

    def _set_all_safe(self, *, safe: bool) -> None:
        for output in self.outputs:
            if self.model.needs_travel_limits(self._code_for_output(output)):
                self.output_safe[output].set(safe)

    def current_setup(self) -> dict[int, OutputSetup]:
        """The user's choices for every output."""
        return {
            output: OutputSetup(function=self._code_for_output(output), safe=self.output_safe[output].get())
            for output in self.outputs
        }

    # ------------------------------------------------------------------ accept

    def _read_safe_travel(self) -> TravelLimits | None:
        try:
            limits = TravelLimits(*(int(variable.get()) for variable in self.safe_travel_vars))
        except ValueError:
            showerror(_("Servo output setup"), _("Safe travel limits must be whole numbers."))
            return None
        error = self.model.validate_travel(limits)
        if error:
            showerror(_("Servo output setup"), error)
            return None
        return limits

    def _on_accept(self) -> None:
        if self.sync_with_frame():
            showinfo(
                _("Servo output setup"),
                _("The frame class changed, so the servo output setup was updated. Check it, then accept again."),
            )
            return
        setup = self.current_setup()
        if any(choice.safe for choice in setup.values()):
            limits = self._read_safe_travel()
            if limits is None:
                return
            self.model.safe_travel = limits
        tilt_motors = self.selected_tilt_motors() if self.tilt_motor_check else set()
        tilt_error = self.model.validate_tilt(setup, tilt_motors) if self.tilt_motor_check else ""
        if tilt_error:
            showerror(_("Servo output setup"), tilt_error)
            return
        warnings = self.model.duplicate_motor_warnings(setup)
        if warnings and not askyesno(
            _("Servo output setup"),
            "\n".join(warnings) + "\n\n" + _("A motor on more than one output is usually a mistake. Continue anyway?"),
        ):
            return
        result = self.model.apply(setup, tilt_motors)
        if result.failed and not result.applied:
            showerror(_("Servo output setup"), result.message)
        else:
            showinfo(_("Servo output setup"), result.message)
        if result.applied:
            refresh_parameter_editor_table(self.base_window)

    # --------------------------------------------------------------- lifecycle

    def on_activate(self) -> None:
        """Re-check the frame and duplicates when the user returns after editing the parameter table."""
        if not self.sync_with_frame():
            self._on_assignment_changed()

    def on_deactivate(self) -> None:
        """Nothing runs in the background."""

    def on_suspend(self, reason: PluginPauseReason = PluginPauseReason.EXCLUSIVE_OPERATION) -> None:
        """Nothing runs in the background."""

    def on_resume(self) -> None:
        """Nothing runs in the background."""


def _create_plane_servo_setup_view(parent: tk.Frame | ttk.Frame, model: object, base_window: object) -> PlaneServoSetupView:
    """Create the plane servo output setup view for the plugin factory."""
    return PlaneServoSetupView(parent, model, base_window)  # type: ignore[arg-type]


def _create_plane_servo_setup_model(context: PluginModelContext) -> PlaneServoSetupDataModel:
    """Create the plane servo output setup data model from application dependencies."""
    return PlaneServoSetupDataModel(context.flight_controller, context.local_filesystem, context.parameter_editor)


def register_plane_servo_setup_plugin() -> None:
    """Register the plane servo output setup plugin with the factory."""
    plugin_factory.register(
        PLUGIN_PLANE_SERVO_SETUP,
        _create_plane_servo_setup_view,
        _create_plane_servo_setup_model,
        requires_flight_controller=False,
    )
