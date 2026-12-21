"""
GUI for the plane and tilt-rotor control surface setup plugin.

The view is a notebook with one tab per setup stage:

1. Servo direction  - FBWA, move the airframe, fix SERVOx_REVERSED
2. Stick direction  - FBWA or MANUAL, move the RC sticks, fix RCx_REVERSED
3. Trim and travel  - MANUAL, live SERVOx_TRIM/MIN/MAX
4. Tilt rotors      - only when Q_TILT_ENABLE=1: tilt settings, forward (MANUAL) and hover (QSTABILIZE) end points

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from logging import warning as logging_warning
from tkinter import ttk
from tkinter.messagebox import askyesno, showerror, showinfo, showwarning

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_progress_window import (
    ProgressWindow,
    TkThreadCallbacks,
    update_flight_controller_restart_progress,
)
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import Tooltip, show_tooltip
from ardupilot_methodic_configurator.macos_utilities import is_macos_sequoia_or_older
from ardupilot_methodic_configurator.plugins.data_model_control_surface_setup import (
    AIRFRAME_MOVEMENT_CHECKS,
    Q_OPTIONS,
    STICK_MOVEMENT_CHECKS,
    TILT_SETTING_PARAMETERS,
    ControlSurfaceSetupDataModel,
    ControlSurfaceSetupError,
    EndpointKind,
    PlaneMode,
    SaveResult,
    ServoChannel,
    StickAxis,
)
from ardupilot_methodic_configurator.plugins.frontend_tkinter_helpers import (
    cancel_plugin_timer,
    refresh_parameter_editor_table,
)
from ardupilot_methodic_configurator.plugins.plugin_constants import PLUGIN_CONTROL_SURFACE_SETUP
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext, plugin_factory
from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginPauseReason

# pylint: disable=too-many-instance-attributes,too-many-ancestors

TELEMETRY_PERIOD_MS = 100
BATTERY_PERIOD_MS = 1000
LIVE_WRITE_DELAY_MS = 150
SPINBOX_INCREMENT_PWM = 5
# Tilt servos often need end points beyond the documented 800-2200 µs; typed values are not limited.
TILT_SPINBOX_MIN_PWM = 400
TILT_SPINBOX_MAX_PWM = 2600
WRAP_LENGTH = 520
Q_OPTIONS_COLUMNS = 2


class _LiveSpinbox(ttk.Spinbox):
    """Integer spinbox that calls ``on_change`` shortly after the user stops editing."""

    def __init__(self, parent: tk.Misc, value: float, on_change: Callable[[float], None], **kwargs: float) -> None:
        self._var = tk.StringVar(value=f"{value:g}")
        super().__init__(parent, textvariable=self._var, width=7, command=self._schedule, **kwargs)  # type: ignore[arg-type]
        self._on_change = on_change
        self._committed = float(value)
        self._pending: str | None = None
        self.bind("<Return>", lambda _event: self.commit())
        self.bind("<FocusOut>", lambda _event: self.commit())

    def _schedule(self) -> None:
        cancel_plugin_timer(self, self._pending)
        self._pending = self.after(LIVE_WRITE_DELAY_MS, self.commit)

    def has_uncommitted_text(self) -> bool:
        """Check whether losing focus would write a value or reject invalid text."""
        try:
            return float(self._var.get()) != self._committed
        except ValueError:
            return True

    def commit(self) -> None:
        """Write the displayed value, but only when it differs from the last value written or shown."""
        cancel_plugin_timer(self, self._pending)
        self._pending = None
        try:
            value = float(self._var.get())
        except ValueError:
            showerror(_("Invalid value"), _("Please enter a number."))
            self.set_value(self._committed)
            return
        if value == self._committed:
            return
        self._committed = value
        self._on_change(value)

    def cancel_pending(self) -> None:
        """Drop a scheduled write without sending it."""
        cancel_plugin_timer(self, self._pending)
        self._pending = None

    def set_value(self, value: float) -> None:
        """Display ``value`` without triggering a write."""
        self._committed = float(value)
        self._var.set(f"{value:g}")

    def destroy(self) -> None:
        """Cancel the pending write before the widget is destroyed."""
        cancel_plugin_timer(self, self._pending)
        self._pending = None
        super().destroy()


class ControlSurfaceSetupView(ttk.Frame):
    """Guided, live setup of plane control surfaces and tilt-rotor servos."""

    def __init__(
        self,
        parent: tk.Frame | ttk.Frame,
        model: ControlSurfaceSetupDataModel,
        base_window: BaseWindow,
    ) -> None:
        super().__init__(parent)
        self.model = model
        self.base_window = base_window
        self._telemetry_timer: str | None = None
        self._battery_timer: str | None = None
        self._active = False
        # True while suspended or deactivated: another owner may hold the link, so nothing is written.
        self._link_released = False
        self._tilt_controls: list[ttk.Widget] = []
        self._tilt_mode_buttons: list[ttk.Button] = []
        self._tilt_reboot_label: ttk.Label | None = None
        self._reboot_button: ttk.Button | None = None
        # Name of the current Q_TILT_TYPE, and the vectored-yaw hint shown only for that type.
        self._tilt_type_label: ttk.Label | None = None
        self._vectored_yaw_hint: ttk.Label | None = None
        self._pwm_labels: list[tuple[ServoChannel, ttk.Label]] = []
        self._trim_warnings: dict[int, ttk.Label] = {}
        self._q_option_vars: dict[int, tk.BooleanVar] = {}
        self._endpoint_spinboxes: dict[str, _LiveSpinbox] = {}
        self._servo_reversed_vars: dict[int, tk.BooleanVar] = {}
        self._rc_reversed_vars: dict[StickAxis, tk.BooleanVar] = {}
        # Label and checkbox tooltip of each stick axis, which name its RCMAP channel.
        self._rc_axis_texts: dict[StickAxis, tuple[ttk.Label, Tooltip]] = {}
        self._battery_var = tk.StringVar(value=_("Checking battery voltage..."))
        self._mode_var = tk.StringVar(value="")
        self._mode_buttons: list[ttk.Button] = []
        self._battery_ok = False

        self._create_widgets()
        self.on_activate()

    # ------------------------------------------------------------------ layout

    def _create_widgets(self) -> None:
        status = ttk.Frame(self)
        status.pack(fill="x", pady=(0, 4))
        self._battery_label = ttk.Label(status, textvariable=self._battery_var, wraplength=WRAP_LENGTH, justify="left")
        self._battery_label.pack(anchor="w")
        ttk.Label(status, textvariable=self._mode_var).pack(anchor="w")
        ttk.Label(
            status,
            text=_("Remove the propellers before you start. The plugin switches flight modes and moves the servos."),
            foreground="red",
            wraplength=WRAP_LENGTH,
            justify="left",
        ).pack(anchor="w")

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True)
        self._create_servo_direction_tab()
        self._create_stick_direction_tab()
        self._create_trim_travel_tab()
        if self.model.is_tilt_rotor():
            self._create_tilt_rotor_tab()

    def _new_tab(self, title: str) -> ttk.Frame:
        scroll = ScrollFrame(self.notebook)
        self.notebook.add(scroll, text=title)
        return scroll.view_port

    def _mode_button(self, parent: tk.Misc, mode: PlaneMode, *, tilt: bool = False) -> ttk.Button:
        button = ttk.Button(
            parent,
            text=_("Switch to %(mode)s") % {"mode": mode.name},
            command=lambda: self._switch_mode(mode, tilt=tilt),
        )
        show_tooltip(
            button,
            _(
                "Command the flight controller into %(mode)s, even if it is not one of your FLTMODEx settings. "
                "Available only while a recent heartbeat shows the vehicle disarmed."
            )
            % {"mode": mode.name},
        )
        self._mode_buttons.append(button)
        return button

    def _instructions(self, parent: tk.Misc, text: str) -> None:
        ttk.Label(parent, text=text, wraplength=WRAP_LENGTH, justify="left").pack(anchor="w", pady=(4, 4))

    def _check_table(self, parent: tk.Misc, checks: tuple[tuple[str, str], ...], heading: str) -> None:
        table = ttk.LabelFrame(parent, text=heading)
        table.pack(fill="x", pady=4)
        for row, (motion, expected) in enumerate(checks):
            ttk.Label(table, text=_(motion)).grid(row=row, column=0, sticky="w", padx=4)
            ttk.Label(table, text="→").grid(row=row, column=1)
            ttk.Label(table, text=_(expected)).grid(row=row, column=2, sticky="w", padx=4)

    def _pwm_label(self, parent: tk.Misc, channel: ServoChannel) -> ttk.Label:
        label = ttk.Label(parent, text="---- µs", width=9)
        show_tooltip(label, _("Live output PWM of %(name)s") % {"name": channel.display_name})
        self._pwm_labels.append((channel, label))
        return label

    def _save_button(self, parent: tk.Misc, names: Callable[[], list[str]], reason: str) -> None:
        button = ttk.Button(parent, text=_("Read from flight controller"), command=lambda: self._save(names(), reason))
        button.pack(anchor="e", pady=8)
        show_tooltip(
            button,
            _(
                "Your edits are already written to the flight controller. This reads every value on this tab back "
                "from the flight controller and records them in the current configuration step."
            ),
        )

    def _no_channels(self, parent: tk.Misc, text: str) -> None:
        ttk.Label(parent, text=text, foreground="red", wraplength=WRAP_LENGTH).pack(anchor="w", pady=8)

    def _create_servo_direction_tab(self) -> None:
        tab = self._new_tab(_("1. Servo direction"))
        self._mode_button(tab, PlaneMode.FBWA).pack(anchor="w", pady=4)
        self._instructions(
            tab,
            _(
                "With the plane in FBWA and the sticks untouched, hold it level then move it by hand. "
                "The autopilot moves the surfaces to oppose the motion. Tick Reversed on any surface "
                "that moves the wrong way; the change is applied immediately."
            ),
        )
        self._check_table(tab, AIRFRAME_MOVEMENT_CHECKS, _("Move the plane"))
        warning = self.model.rudder_mix_warning()
        if warning:
            ttk.Label(tab, text=warning, foreground="orange", wraplength=WRAP_LENGTH).pack(anchor="w")
        channels = self.model.control_surface_channels()
        if not channels:
            self._no_channels(tab, _("No servo output is assigned to a primary flight control function."))
            return
        grid = ttk.LabelFrame(tab, text=_("SERVOx_REVERSED"))
        grid.pack(fill="x", pady=4)
        for row, channel in enumerate(channels):
            ttk.Label(grid, text=channel.display_name).grid(row=row, column=0, sticky="w", padx=4)
            self._pwm_label(grid, channel).grid(row=row, column=1, padx=4)
            var = tk.BooleanVar(value=self.model.is_servo_reversed(channel))
            self._servo_reversed_vars[channel.number] = var
            check = ttk.Checkbutton(
                grid,
                text=_("Reversed"),
                variable=var,
                command=lambda ch=channel, v=var: self._live(lambda: self.model.set_servo_reversed(ch, reversed_=v.get())),  # type: ignore[misc]
            )
            check.grid(row=row, column=2, sticky="w")
            show_tooltip(check, _("Live-write %(param)s") % {"param": channel.param("REVERSED")})
        self._save_button(tab, self.model.servo_reversed_parameters, _("Control surface direction checked in FBWA"))

    def _create_stick_direction_tab(self) -> None:
        tab = self._new_tab(_("2. Stick direction"))
        modes = ttk.Frame(tab)
        modes.pack(anchor="w", pady=4)
        self._mode_button(modes, PlaneMode.FBWA).pack(side="left")
        self._mode_button(modes, PlaneMode.MANUAL).pack(side="left", padx=(4, 0))
        self._instructions(
            tab,
            _(
                "Choose FBWA or MANUAL, keep the plane level and move the transmitter sticks. "
                "If a surface moves the wrong way, tick Reversed on that stick's input channel. "
                "Do NOT reverse channels on the transmitter."
            ),
        )
        self._check_table(tab, STICK_MOVEMENT_CHECKS, _("Move the sticks"))
        grid = ttk.LabelFrame(tab, text=_("RCx_REVERSED"))
        grid.pack(fill="x", pady=4)
        for row, axis in enumerate(StickAxis):
            label = ttk.Label(grid)
            label.grid(row=row, column=0, sticky="w", padx=4)
            var = tk.BooleanVar(value=self.model.is_rc_reversed(axis))
            self._rc_reversed_vars[axis] = var
            check = ttk.Checkbutton(
                grid,
                text=_("Reversed"),
                variable=var,
                command=lambda a=axis, v=var: self._live(lambda: self.model.set_rc_reversed(a, reversed_=v.get())),  # type: ignore[misc]
            )
            check.grid(row=row, column=1, sticky="w")
            self._rc_axis_texts[axis] = (label, show_tooltip(check, ""))
        self._refresh_rc_axis_texts()
        outputs = ttk.LabelFrame(tab, text=_("Surface outputs"))
        outputs.pack(fill="x", pady=4)
        for row, channel in enumerate(self.model.control_surface_channels()):
            ttk.Label(outputs, text=channel.display_name).grid(row=row, column=0, sticky="w", padx=4)
            self._pwm_label(outputs, channel).grid(row=row, column=1, padx=4)
        self._save_button(tab, self.model.rc_reversed_parameters, _("RC stick direction checked"))

    def _create_trim_travel_tab(self) -> None:
        tab = self._new_tab(_("3. Trim and travel"))
        self._mode_button(tab, PlaneMode.MANUAL).pack(anchor="w", pady=4)
        self._instructions(
            tab,
            _(
                "In MANUAL with the sticks centred, adjust each SERVOx_TRIM until the surface is neutral. "
                "Then move the transmitter sticks to their limits and adjust SERVOx_MIN and SERVOx_MAX "
                "so they move fully without binding, or keep the defaults. Values apply immediately."
            ),
        )
        channels = self.model.control_surface_channels()
        if not channels:
            self._no_channels(tab, _("No servo output is assigned to a primary flight control function."))
            return
        grid = ttk.LabelFrame(tab, text=_("SERVOx_MIN / TRIM / MAX (µs)"))
        grid.pack(fill="x", pady=4)
        for column, heading in enumerate(("", _("Output"), "MIN", "TRIM", "MAX")):
            ttk.Label(grid, text=heading).grid(row=0, column=column, padx=4)
        for row, channel in enumerate(channels, start=1):
            ttk.Label(grid, text=channel.display_name).grid(row=row, column=0, sticky="w", padx=4)
            self._pwm_label(grid, channel).grid(row=row, column=1, padx=4)
            for column, kind in enumerate((EndpointKind.MIN, EndpointKind.TRIM, EndpointKind.MAX), start=2):
                self._endpoint_spinbox(grid, channel, kind).grid(row=row, column=column, padx=2)
            warning = ttk.Label(grid, text="", foreground="orange")
            warning.grid(row=row, column=5, sticky="w")
            self._trim_warnings[channel.number] = warning
            self._update_trim_warning(channel)

        self._save_button(
            tab,
            lambda: self.model.endpoint_parameters(
                self.model.control_surface_channels(), (EndpointKind.MIN, EndpointKind.TRIM, EndpointKind.MAX)
            ),
            _("Servo trim and travel adjusted in MANUAL"),
        )

    def _create_tilt_rotor_tab(self) -> None:
        tab = self._new_tab(_("4. Tilt rotors"))
        problem = self.model.tilt_setup_problem()
        if problem:
            self._no_channels(tab, problem)
            return
        self._create_tilt_settings(tab)
        self._tilt_reboot_label = ttk.Label(tab, text="", foreground="red", wraplength=WRAP_LENGTH, justify="left")
        self._tilt_reboot_label.pack(anchor="w")
        self._instructions(
            tab,
            _(
                "Set the tilt settings above first: Q_TILT_YAW_ANGLE and Q_TILT_FIX_ANGLE change where ArduPilot "
                "places the motors. Then adjust the forward position in MANUAL and the vertical position in "
                "QSTABILIZE. Switch between the two modes and repeat both adjustments until both positions are "
                "right, because each end point can also move the other position."
            ),
        )
        # Packed without padding, so it takes no space while the hint is hidden.
        hint_frame = ttk.Frame(tab)
        hint_frame.pack(fill="x")
        self._vectored_yaw_hint = ttk.Label(
            hint_frame,
            text=_(
                "Vectored yaw: set Q_OPTIONS bit 10 (Disarmed Yaw Tilt) to check in QSTABILIZE that the "
                "rudder stick drives the motors to their yaw limits without binding."
            ),
            wraplength=WRAP_LENGTH,
            justify="left",
        )
        self._refresh_tilt_type_texts()

        channels = self.model.tilt_servo_channels()
        forward = ttk.LabelFrame(tab, text=_("Forward flight (MANUAL)"))
        forward.pack(fill="x", pady=4)
        self._tilt_mode_button(forward, PlaneMode.MANUAL)
        ttk.Label(
            forward,
            text=_(
                "Tick Reversed until every motor tilts forward in MANUAL and up in QSTABILIZE, then adjust "
                "the highlighted end point until each motor is exactly horizontal."
            ),
            wraplength=WRAP_LENGTH,
            justify="left",
        ).grid(row=1, column=0, columnspan=4, sticky="w")
        for row, channel in enumerate(channels, start=2):
            ttk.Label(forward, text=channel.display_name).grid(row=row, column=0, sticky="w", padx=4)
            self._pwm_label(forward, channel).grid(row=row, column=1, padx=4)
            var = tk.BooleanVar(value=self.model.is_servo_reversed(channel))
            self._servo_reversed_vars[channel.number] = var
            check = ttk.Checkbutton(
                forward,
                text=_("Reversed"),
                variable=var,
                command=lambda ch=channel, v=var: self._on_tilt_reversed(ch, reversed_=v.get()),  # type: ignore[misc]
            )
            check.grid(row=row, column=2, sticky="w")
            show_tooltip(check, _("Live-write %(param)s") % {"param": channel.param("REVERSED")})
            self._tilt_controls.append(check)
            self._tilt_endpoint_cell(forward, channel, row, hover=False)

        hover = ttk.LabelFrame(tab, text=_("Hover (QSTABILIZE)"))
        hover.pack(fill="x", pady=4)
        self._tilt_mode_button(hover, PlaneMode.QSTABILIZE)
        ttk.Label(
            hover,
            text=_(
                "Adjust the highlighted end point until each motor points exactly vertical, or vertical when "
                "the AHRS horizon is level."
            ),
            wraplength=WRAP_LENGTH,
            justify="left",
        ).grid(row=1, column=0, columnspan=4, sticky="w")
        for row, channel in enumerate(channels, start=2):
            ttk.Label(hover, text=channel.display_name).grid(row=row, column=0, sticky="w", padx=4)
            self._pwm_label(hover, channel).grid(row=row, column=1, padx=4)
            self._tilt_endpoint_cell(hover, channel, row, hover=True)

        self._save_button(
            tab,
            self.model.tilt_parameters,
            _("Tilt servo end points adjusted for forward flight and hover"),
        )

    def _create_tilt_settings(self, tab: ttk.Frame) -> None:
        """Q_TILT_* fields with the type name, Q_OPTIONS bits, and the read-back and reboot buttons."""
        settings = ttk.LabelFrame(tab, text=_("Tilt settings (verify or change)"))
        settings.pack(fill="x", pady=4)
        tooltips = {
            "Q_TILT_TYPE": _("0 Continuous, 1 Binary, 2 Vectored yaw, 3 Bicopter"),
            "Q_TILT_YAW_ANGLE": _("Vectored yaw: degrees the tilt mechanism can travel past vertical"),
            "Q_TILT_FIX_ANGLE": _("Maximum tilt angle used for fixed-wing roll and pitch assistance"),
        }
        for row, name in enumerate(TILT_SETTING_PARAMETERS):
            ttk.Label(settings, text=name).grid(row=row, column=0, sticky="w", padx=4)
            spinbox = _LiveSpinbox(
                settings,
                self.model.tilt_setting_value(name) or 0,
                lambda value, n=name: self._on_tilt_setting(n, value),  # type: ignore[misc]
                from_=0,
                to=90,
                increment=1,
            )
            spinbox.grid(row=row, column=1, padx=4)
            self._endpoint_spinboxes[name] = spinbox
            show_tooltip(spinbox, tooltips[name])
        self._tilt_type_label = ttk.Label(settings, text="")
        self._tilt_type_label.grid(row=0, column=2, sticky="w")
        self._q_options_frame(settings).grid(row=len(TILT_SETTING_PARAMETERS), column=0, columnspan=3, sticky="we", pady=4)
        read_settings = ttk.Button(
            settings,
            text=_("Read from flight controller"),
            command=lambda: self._save([*TILT_SETTING_PARAMETERS, Q_OPTIONS], _("Tilt-rotor settings verified")),
        )
        read_settings.grid(row=len(TILT_SETTING_PARAMETERS) + 1, column=0, columnspan=2, sticky="w", pady=4)
        show_tooltip(
            read_settings,
            _(
                "Read the tilt settings and Q_OPTIONS from the flight controller and record them in the current "
                "configuration step."
            ),
        )
        self._reboot_button = ttk.Button(settings, text=_("Reboot flight controller"), command=self._reboot_flight_controller)
        self._reboot_button.grid(row=len(TILT_SETTING_PARAMETERS) + 1, column=2, sticky="w", pady=4)
        show_tooltip(
            self._reboot_button,
            _(
                "Reboot the flight controller so a changed Q_TILT_TYPE takes effect, then download its "
                "parameters again. The vehicle must be disarmed."
            ),
        )

    def _q_options_frame(self, parent: tk.Misc) -> ttk.LabelFrame:
        frame = ttk.LabelFrame(parent, text=Q_OPTIONS)
        bits = self.model.q_options_bits()
        if not bits:
            ttk.Label(
                frame,
                text=_("Q_OPTIONS bit descriptions are not available; set it in the parameter table instead."),
                wraplength=WRAP_LENGTH,
                justify="left",
            ).grid(row=0, column=0, sticky="w", padx=4)
            return frame
        rows = (len(bits) + Q_OPTIONS_COLUMNS - 1) // Q_OPTIONS_COLUMNS
        for index, (bit, (name, description)) in enumerate(bits.items()):
            var = tk.BooleanVar(value=self.model.is_q_option_set(bit))
            self._q_option_vars[bit] = var
            check = ttk.Checkbutton(
                frame,
                text=f"{bit} {name}",
                variable=var,
                command=lambda b=bit, v=var: self._on_q_option(b, enabled=v.get()),  # type: ignore[misc]
            )
            check.grid(row=index % rows, column=index // rows, sticky="w", padx=4)
            show_tooltip(check, _("Live-write Q_OPTIONS bit %(bit)d: %(text)s") % {"bit": bit, "text": description})
        return frame

    def _tilt_mode_button(self, parent: tk.Misc, mode: PlaneMode) -> None:
        button = self._mode_button(parent, mode, tilt=True)
        button.grid(row=0, column=0, columnspan=4, sticky="w")
        self._tilt_mode_buttons.append(button)

    def _update_tilt_reboot_state(self) -> str:
        """Show a pending Q_TILT_TYPE reboot and lock the tilt calibration controls until it is done."""
        if self._tilt_reboot_label is None:
            return ""
        problem = self.model.tilt_lock_problem()
        if self._tilt_reboot_label.cget("text") != problem:
            self._tilt_reboot_label.configure(text=problem)
        for widget in self._tilt_controls:
            widget.state(["disabled"] if problem else ["!disabled"])
        return problem

    def _tilt_endpoint_cell(self, parent: tk.Misc, channel: ServoChannel, row: int, *, hover: bool) -> None:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=3, sticky="w")
        label_var = tk.StringVar()
        ttk.Label(frame, textvariable=label_var, width=5).pack(side="left")
        cell_key = f"tilt_{'hover' if hover else 'forward'}_{channel.number}"

        def kind() -> EndpointKind:
            forward_kind, hover_kind = self.model.tilt_endpoints(channel)
            return hover_kind if hover else forward_kind

        def on_change(value: float) -> None:
            self._on_endpoint(channel, kind(), value)

        spinbox = _LiveSpinbox(
            frame,
            self.model.servo_endpoint(channel, kind()),
            on_change,
            from_=TILT_SPINBOX_MIN_PWM,
            to=TILT_SPINBOX_MAX_PWM,
            increment=5,
        )
        spinbox.pack(side="left")
        show_tooltip(
            spinbox,
            _(
                "Live-write the SERVOx_MIN, SERVOx_TRIM or SERVOx_MAX end point shown on the left. "
                "Tilt servos may need values outside the usual range; a warning is shown but the value is written."
            ),
        )
        self._endpoint_spinboxes[cell_key] = spinbox
        self._tilt_controls.append(spinbox)
        warning = ttk.Label(frame, text="", foreground="orange", wraplength=WRAP_LENGTH // 2, justify="left")
        warning.pack(side="left", padx=4)

        def refresh() -> None:
            label_var.set(kind().value)
            value = self.model.servo_endpoint(channel, kind())
            spinbox.set_value(value)
            warning.configure(text=self.model.servo_endpoint_range_warning(channel, kind(), value))

        refresh()
        setattr(spinbox, "refresh_endpoint", refresh)  # noqa: B010

    def _endpoint_spinbox(self, parent: tk.Misc, channel: ServoChannel, kind: EndpointKind) -> _LiveSpinbox:
        spinbox = _LiveSpinbox(
            parent,
            self.model.servo_endpoint(channel, kind),
            lambda value: self._on_endpoint(channel, kind, value),
            from_=500,
            to=2200,
            increment=SPINBOX_INCREMENT_PWM,
        )
        show_tooltip(spinbox, _("Live-write %(param)s") % {"param": channel.param(kind.value)})
        self._endpoint_spinboxes[channel.param(kind.value)] = spinbox
        return spinbox

    # ------------------------------------------------------------------ actions

    def _live(self, action: Callable[[], None]) -> bool:
        if self._link_released:
            # Another owner holds the link (upload, recovery) or the step was left: send nothing.
            logging_warning(_("Control surface setup is paused; the change was not sent."))
            self._sync_controls()
            return False
        try:
            action()
        except ControlSurfaceSetupError as error:
            showerror(_("Control surface setup"), str(error))
            self._sync_controls()
            return False
        return True

    def has_uncommitted_text(self) -> bool:
        """Check for pending input in any of the live numeric fields."""
        return any(spinbox.has_uncommitted_text() for spinbox in self._endpoint_spinboxes.values())

    def _commit_pending_edits(self) -> None:
        """
        Write values typed into numeric fields but not yet confirmed with Enter or by leaving the field.

        Clicking a Tk button does not take the keyboard focus, so without this a button
        would act on the old value while the field already shows the new one.
        """
        for spinbox in list(self._endpoint_spinboxes.values()):
            spinbox.commit()

    def _switch_mode(self, mode: PlaneMode, *, tilt: bool = False) -> None:
        self._commit_pending_edits()
        if tilt:
            # Committing a typed Q_TILT_TYPE can lock the tilt calibration after this button was enabled.
            problem = self._update_tilt_reboot_state()
            if problem:
                self._update_mode()
                showerror(_("Tilt servos locked"), problem)
                return
        ok, message = self.model.battery_voltage_status()
        if not ok:
            showerror(_("Servo power"), message + "\n" + _("The servos need battery power for this check."))
            return
        if self._live(lambda: self.model.set_flight_mode(mode)):
            self._update_mode()

    def _on_endpoint(self, channel: ServoChannel, kind: EndpointKind, value: float) -> None:
        if not float(value).is_integer():
            showerror(_("Invalid value"), _("Please enter a whole number of microseconds."))
            self._sync_controls()
            return
        if self._live(lambda: self.model.set_servo_endpoint(channel, kind, int(value))):
            self._update_trim_warning(channel)
            self._refresh_tilt_endpoints()

    def _on_tilt_setting(self, name: str, value: float) -> None:
        self._live(lambda: self.model.set_tilt_setting(name, value))
        self._refresh_tilt_endpoints()
        self._update_mode()

    def _on_q_option(self, bit: int, *, enabled: bool) -> None:
        self._live(lambda: self.model.set_q_option(bit, enabled=enabled))

    def _on_tilt_reversed(self, channel: ServoChannel, *, reversed_: bool) -> None:
        self._live(lambda: self.model.set_servo_reversed(channel, reversed_=reversed_))
        self._refresh_tilt_endpoints()

    def _refresh_tilt_type_texts(self) -> None:
        """Name the current Q_TILT_TYPE and show the vectored-yaw hint only for that type."""
        if self._tilt_type_label is not None:
            self._tilt_type_label.configure(text=self.model.tilt_type_options().get(self.model.tilt_type(), ""))
        if self._vectored_yaw_hint is not None:
            if self.model.is_vectored_yaw():
                self._vectored_yaw_hint.pack(anchor="w", pady=(4, 4))
            else:
                self._vectored_yaw_hint.pack_forget()

    def _refresh_tilt_endpoints(self) -> None:
        """Follow a Q_TILT_TYPE change: it selects the edited tilt end points and the type texts."""
        self._refresh_tilt_type_texts()
        for key, spinbox in self._endpoint_spinboxes.items():
            if key.startswith("tilt_"):
                refresh = getattr(spinbox, "refresh_endpoint", None)
                if callable(refresh):
                    refresh()

    def _update_trim_warning(self, channel: ServoChannel) -> None:
        label = self._trim_warnings.get(channel.number)
        if label is None:
            return
        trim = self.model.servo_endpoint(channel, EndpointKind.TRIM)
        if self.model.trim_needs_mechanical_adjustment(trim):
            label.configure(text=_("Trim is more than 50 µs from 1500; adjust the linkage mechanically."))
        else:
            label.configure(text="")

    def _reboot_flight_controller(self) -> None:
        """Reboot the FC after confirmation, so a Q_TILT_TYPE change takes effect without a power cycle."""
        if self._link_released:
            return
        self._commit_pending_edits()
        problem = self.model.bench_command_problem()
        if problem:
            showerror(_("Reboot flight controller"), problem)
            return
        if not askyesno(
            _("Reboot flight controller"),
            _(
                "Reboot the flight controller now? The servos lose power and telemetry stops until it has "
                "reconnected, and its parameters are then downloaded again."
            ),
        ):
            return
        owner = object()
        # The progress window pumps Tk's event loop while the FC is disconnected; keep the
        # step navigation and connection recovery from using the link meanwhile.
        self.base_window.navigation_lock.acquire(owner)
        try:
            # Closes the progress window, then releases the lock even if closing it fails.
            with ExitStack() as cleanup:
                cleanup.callback(self.base_window.navigation_lock.release, owner)
                # Telemetry and live writes stop until the FC has reconnected.
                self._release_link()
                window = ProgressWindow(
                    self.base_window.root,
                    _("Restarting Flight Controller"),
                    _("Reset command sent"),
                    auto_close_on_complete=False,
                )
                cleanup.callback(window.destroy)
                self._run_reboot(window)
        except ControlSurfaceSetupError as error:
            showerror(_("Reboot flight controller"), str(error))
        finally:
            # Also after an unexpected error, so the step is never left paused.
            if self.winfo_exists():
                # The cache was downloaded again: take its values, then restart telemetry.
                self.on_resume()
                refresh_parameter_editor_table(self.base_window)

    def _run_reboot(self, window: ProgressWindow) -> None:
        """Reboot the FC and download its parameters, showing the progress of both in ``window``."""
        callbacks = TkThreadCallbacks()

        def on_restart(current: int, total: int) -> None:
            update_flight_controller_restart_progress(window, current, total)

        def on_download(current: int, total: int) -> None:
            window.update_progress_bar_with_message(current, total, _("Downloaded {} of {} parameters").format(current, total))

        # On the FC's worker thread these queue the progress for Tk to draw.
        restart_progress = callbacks.progress(on_restart)
        download_progress = callbacks.progress(on_download)

        def reboot() -> None:
            self.model.reboot_flight_controller(restart_progress, download_progress)

        recovery = getattr(self.base_window, "_connection_recovery", None)
        with recovery.operation() if recovery is not None else nullcontext():
            if is_macos_sequoia_or_older():
                window.run_task(lambda _report: reboot(), poll_callbacks=callbacks.poll)
            else:
                reboot()

    def _save(self, names: list[str], reason: str) -> None:
        if self._link_released:
            return
        self._commit_pending_edits()
        result: SaveResult = self.model.read_and_stage_parameters(names, reason)
        # The read can change what the fields map to, e.g. Q_TILT_TYPE selects which tilt end point is edited.
        self._sync_controls()
        if result.success:
            showinfo(_("Control surface setup"), result.message())
        else:
            showwarning(_("Control surface setup"), result.message())
        reboot = self.model.pending_reboot_parameters()
        if reboot:
            showwarning(
                _("Reboot required"),
                _("Reboot the flight controller for these changes to take effect: %(names)s") % {"names": ", ".join(reboot)},
            )
        refresh_parameter_editor_table(self.base_window)

    # ------------------------------------------------------------------ periodic updates

    def _sync_controls(self) -> None:
        """Reload every control from the model after a failed write."""
        for channel in [*self.model.control_surface_channels(), *self.model.tilt_servo_channels()]:
            var = self._servo_reversed_vars.get(channel.number)
            if var is not None:
                var.set(self.model.is_servo_reversed(channel))
            for kind in EndpointKind:
                spinbox = self._endpoint_spinboxes.get(channel.param(kind.value))
                if spinbox is not None:
                    spinbox.set_value(self.model.servo_endpoint(channel, kind))
        for axis, var in self._rc_reversed_vars.items():
            var.set(self.model.is_rc_reversed(axis))
        self._refresh_rc_axis_texts()
        for bit, var in self._q_option_vars.items():
            var.set(self.model.is_q_option_set(bit))
        for name in TILT_SETTING_PARAMETERS:
            spinbox = self._endpoint_spinboxes.get(name)
            value = self.model.tilt_setting_value(name)
            if spinbox is not None and value is not None:
                spinbox.set_value(value)
        self._refresh_tilt_endpoints()

    def _refresh_rc_axis_texts(self) -> None:
        """Name the RC channel each stick axis is mapped to now; RCMAP_* can change while the plugin is paused."""
        axis_names = {StickAxis.ROLL: _("Roll"), StickAxis.PITCH: _("Pitch"), StickAxis.YAW: _("Yaw")}
        for axis, (label, tooltip) in self._rc_axis_texts.items():
            rc_channel = self.model.rc_channel(axis)
            label.configure(text=f"{axis_names[axis]} (RC{rc_channel})")
            tooltip.text = _("Live-write RC%(channel)d_REVERSED") % {"channel": rc_channel}

    def _update_mode(self) -> None:
        problem = self.model.bench_command_problem()
        text = _("Flight mode: %(mode)s") % {"mode": self.model.current_mode_name()}
        self._mode_var.set(f"{text}  {problem}" if problem else text)
        tilt_reboot = self._update_tilt_reboot_state()
        for button in self._mode_buttons:
            locked = problem or (tilt_reboot and button in self._tilt_mode_buttons)
            button.state(["disabled"] if locked else ["!disabled"])
        if self._reboot_button is not None:
            self._reboot_button.state(["disabled"] if problem else ["!disabled"])

    def _on_telemetry_timer(self) -> None:
        self._telemetry_timer = None
        if not self._active:
            return
        try:
            self.model.poll_telemetry()
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(_("Servo telemetry error: %(error)s"), {"error": error})
        for channel, label in self._pwm_labels:
            pwm = self.model.servo_pwm(channel.number)
            label.configure(text=f"{pwm} µs" if pwm is not None else "---- µs")
        self._update_mode()
        self._telemetry_timer = self.after(TELEMETRY_PERIOD_MS, self._on_telemetry_timer)

    def _on_battery_timer(self) -> None:
        self._battery_timer = None
        if not self._active:
            return
        self._battery_ok, message = self.model.battery_voltage_status()
        self._battery_var.set(message)
        self._battery_label.configure(foreground="green" if self._battery_ok else "red")
        self._battery_timer = self.after(BATTERY_PERIOD_MS, self._on_battery_timer)

    def _stop_timers(self) -> None:
        for name in ("_telemetry_timer", "_battery_timer"):
            cancel_plugin_timer(self, getattr(self, name))
            setattr(self, name, None)

    # ------------------------------------------------------------------ lifecycle

    def on_activate(self) -> None:
        """Start telemetry polling and the battery check."""
        if self._active:
            return
        self._active = True
        self._link_released = False
        self.model.discard_stale_telemetry()
        # After a failed Q_TILT_TYPE read the link is probably down; the RCMAP_* reads would each
        # wait for their own timeout. The check before each RCx_REVERSED write still catches a remap.
        if self.model.refresh_tilt_type():
            self.model.refresh_rc_map()
        self._sync_controls()
        self._on_telemetry_timer()
        self._on_battery_timer()

    def on_deactivate(self) -> None:
        """Stop polling and restore the original flight mode."""
        self._release_link()
        try:
            self.model.shutdown()
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(_("Control surface setup cleanup failed: %(error)s"), {"error": error})

    def on_suspend(self, reason: PluginPauseReason = PluginPauseReason.EXCLUSIVE_OPERATION) -> None:
        """Yield the link: stop polling and drop unsent edits; no commands are sent while suspended."""
        del reason  # Both pause reasons stop polling and drop unsent edits.
        self._release_link()

    def on_resume(self) -> None:
        """Take values changed on the FC while paused, then resume telemetry polling."""
        self.model.reconcile_after_pause()
        self.on_activate()

    def _release_link(self) -> None:
        """Stop polling and drop scheduled field writes so nothing is sent while another owner has the link."""
        self._active = False
        self._link_released = True
        self._stop_timers()
        self.model.release_link()
        for spinbox in self._endpoint_spinboxes.values():
            spinbox.cancel_pending()

    def destroy(self) -> None:
        """Clean up timers and flight-mode changes before destruction."""
        if self._active:
            self.on_deactivate()
        self._stop_timers()
        super().destroy()


def _create_control_surface_setup_view(
    parent: tk.Frame | ttk.Frame, model: object, base_window: object
) -> ControlSurfaceSetupView:
    """Create the control surface setup view for the plugin factory."""
    return ControlSurfaceSetupView(parent, model, base_window)  # type: ignore[arg-type]


def _create_control_surface_setup_model(context: PluginModelContext) -> ControlSurfaceSetupDataModel:
    """Create the control surface setup data model from application dependencies."""
    return ControlSurfaceSetupDataModel(context.flight_controller, context.local_filesystem, context.parameter_editor)


def register_control_surface_setup_plugin() -> None:
    """Register the control surface setup plugin with the factory."""
    plugin_factory.register(
        PLUGIN_CONTROL_SURFACE_SETUP,
        _create_control_surface_setup_view,
        _create_control_surface_setup_model,
        requires_flight_controller=True,
    )
