# Plane Servo Output Setup Sub-application Architecture

## Overview

The Plane Servo Output Setup plugin replaces the multicopter-only
[Servo Output Functions](ARCHITECTURE_servo_out.md) plugin in the ArduPlane
`11_servo_outputs.param` step. The user:

1. ticks the output functions the plane needs, in three collapsible sections;
2. assigns one of those functions to each servo output the flight controller has;
3. chooses ArduPilot default or "safe" travel limits for every servo output;
4. on a QuadPlane, ticks the motors that tilt (`Q_TILT_ENABLE` and `Q_TILT_MASK`);
5. accepts the setup, which stages the parameters in the current step so the
   normal parameter editor uploads them.

Nothing is written to the flight controller by the plugin itself.

## Components

```text
User
  │
  ▼
frontend_tkinter_plane_servo_setup.py
  │  checklist, output table, travel limits, accept button and dialogs
  ▼
data_model_plane_servo_setup.py
  │  function lists, output count, duplicate checks, planned parameters
  ├── flight controller banner (RCOut: line, collected at connection)
  ├── parameter documentation (SERVO1_FUNCTION values, SERVO1_MIN/TRIM/MAX defaults)
  ├── vehicle components (Frame class, to recognise a new QuadPlane)
  └── parameter editor (FC and staged values, staging the result)
```

## Number of servo outputs

At connection AMC sends `MAV_CMD_DO_SEND_BANNER` and keeps the banner text.
ArduPilot's ChibiOS `RCOutput::get_output_mode_banner()` adds a line such as
`RCOut: PWM:1-8 DS600:9-12 NeoP:13`, listing every output and its mode, and
including IOMCU outputs on boards that have one. See
[RCOutput.cpp](https://github.com/ArduPilot/ardupilot/blob/Plane-4.6/libraries/AP_HAL_ChibiOS/RCOutput.cpp).

`parse_rcout_banner()` collects every listed output number. Outputs set to GPIO
are left out of the banner, so the plugin shows every output up to the highest
one listed. When there is no usable line (SITL, "RCOut: None",
"RCOut: Initialising", or no flight controller) it shows 16 outputs and tells
the user to assign only outputs their flight controller has. Outputs beyond
that range (up to 32) that already have a function are shown too, so accepting
never forgets them.

## Function lists

- **Primary controls**: Aileron, Elevator, Rudder, Flap, Flap auto,
  Flaperon left/right, Elevon left/right, V-tail left/right.
- **Propulsion**: Throttle, Throttle left/right. QuadPlanes also get Motor 1–8
  and the motor tilt functions.
- **Everything else**: every other `SERVO1_FUNCTION` value from the loaded
  parameter documentation, or a short built-in list when no documentation is loaded.
  QuadPlanes also get Motor 9–12 (82–85) and Motor 13–32 (160–179) here.
  Boost throttle (81) is treated as a motor too.

A vehicle is a QuadPlane when `Q_ENABLE` is 1, or when the component editor's
Frame class is not "Undefined". Plane firmware defaults to `Q_ENABLE` 0, so the
frame class counts even when `Q_ENABLE` is 0.

Functions already used by an output start ticked. Each output dropdown offers
Disabled, the ticked functions, and any function an output already uses.
Unticking a function sets every output that uses it back to Disabled. When a
dropdown opens, functions already assigned to an output are shown in red.
On macOS (Tk "aqua") the dropdown is a native menu, so no colours are shown there.
The mouse wheel over a dropdown scrolls the page and never changes the
selected function, to avoid accidental changes.

## Checks

- A motor function (Motor 1–32, Boost throttle, Throttle left/right) on more than one
  output shows a warning and asks for confirmation on accept. Primary controls
  and Throttle may be on several outputs (for example twin engines).
- Safe travel values are whole numbers between 800 and 2200 µs with
  minimum < trim < maximum. Conversion errors and range errors are reported separately.

## Staged parameters

For each output:

- `SERVOn_FUNCTION` is staged when a function is assigned, or when an assigned
  output is set back to Disabled.
- Servo outputs (not motors, throttles, GPIO or Disabled) also get
  `SERVOn_MIN`, `SERVOn_TRIM` and `SERVOn_MAX`: the safe values (default
  1400/1500/1600 µs, editable) when "Safe travel" is ticked, otherwise the
  documented ArduPilot defaults (1100/1500/1900 µs).
- A servo's Safe box starts ticked when its current travel is narrower than the
  default. While it stays ticked and the function is unchanged, that output's
  travel is not rewritten, so accepting step 11 again keeps a safe or adjusted range.
  Once the safe values are edited, even back to the preset, every ticked servo
  gets the edited values.
- Motor and throttle outputs always get the full ESC range: MIN 1000,
  TRIM 1000 and MAX 2000 µs.
- On a Tri frame (component editor "Tri", or else `Q_FRAME_CLASS` 7) Motor 7 is
  the tail yaw servo. ArduPilot centres it on `SERVO7_TRIM`, so it gets servo
  travel (default or safe) instead of the ESC range, can use the Safe box, and
  is not offered as a tilting motor.
- Every used output (servo, motor or throttle) gets `SERVOn_REVERSED` 0, so
  all outputs start in the normal direction. Directions are set later with
  the control surface setup.

On a QuadPlane a fourth section, "Tilt rotors and tailsitters", has a tick box
for Motors 1-12 (the `Q_TILT_MASK` bits):

- When any output is a tilt servo (functions 41, 45, 46, 47, 75 or 76) the
  boxes for motors that have an output can be ticked. Accepting writes
  `Q_TILT_ENABLE` 1 and `Q_TILT_MASK` with the ticked motors that have outputs.
  Accepting with a tilt servo but no ticked motor is refused with an error.
- With no tilt servo the boxes are greyed out and accepting writes
  `Q_TILT_ENABLE` 0, leaving `Q_TILT_MASK` as it was.
- The boxes start ticked from the current `Q_TILT_MASK`.
- A frame is Single/Dual when the component editor says "Single/Dual", or, when
  the component editor has no frame class, when `Q_FRAME_CLASS` is 10. The
  component editor comes first because `Q_FRAME_CLASS` on the flight controller
  defaults to Quad until a later step syncs it.
- A Single/Dual frame with tilt servos is either a vectored tailsitter or a
  bicopter tiltrotor, and the firmware can't tell: it turns an unconfigured
  `Q_TAILSIT_ENABLE` on for that frame unless `Q_TILT_TYPE` is 3 (Bicopter), and
  refuses to boot with both `Q_TAILSIT_ENABLE` and `Q_TILT_ENABLE` on. So the
  section asks which it is. The choice starts as tailsitter when
  `Q_TAILSIT_ENABLE` 1 is already staged in this step (an earlier choice), or
  else as bicopter when `Q_TILT_TYPE` is 3. `Q_TAILSIT_ENABLE` on the flight controller alone is not
  trusted, because the firmware turns it on at boot once step 8 has set the
  Single/Dual frame class. Otherwise Accept is refused until the user picks one.
  - **Vectored tailsitter:** `Q_TAILSIT_ENABLE` 1 and `Q_TILT_ENABLE` 0; the
    motor boxes are greyed out and no `Q_TILT_MASK` is written. A `Q_TILT_TYPE`
    of 3 left from an earlier bicopter choice is reset to 0. These are written
    even before a tilt servo is assigned, so the choice is kept.
  - **Bicopter tiltrotor:** Throttle left and right count as Motors 1 and 2.
    `Q_TILT_ENABLE` 1, `Q_TILT_TYPE` 3, `Q_TAILSIT_ENABLE` 0 and `Q_TILT_MASK`
    from the ticked motors (normally 3). With no tilt servo assigned yet,
    `Q_TILT_TYPE` 3 and `Q_TAILSIT_ENABLE` 0 are still written (with
    `Q_TILT_ENABLE` 0), so the choice is kept.
- On any other frame a tilt servo means a tiltrotor. A `Q_TAILSIT_ENABLE` 1 or
  `Q_TILT_TYPE` 3 left from an earlier Single/Dual setup is reset to 0, because
  ArduPlane will not boot with both `Q_TAILSIT_ENABLE` and `Q_TILT_ENABLE` on.
- Any other frame with `Q_TAILSIT_ENABLE` on and no tilt servo is a tailsitter
  (for example a quad tailsitter): it gets `Q_TILT_ENABLE` 0. A
  `Q_TAILSIT_ENABLE` 1 staged by the Single/Dual tailsitter choice (recognised by
  its change reason ending in the untranslated `(Q_FRAME_CLASS 10)`, so it is
  still found after reopening in another language) does not count once the frame class changes: it is reset
  to 0 instead.
- `Q_TILT_ENABLE` needs a reboot, and `Q_TILT_MASK` only exists after it. The
  normal upload writes reboot-required parameters first, reboots, then writes
  the rest.
- Plain planes don't get this section and no `Q_TILT_*` parameter is written.

The frame class can change in step 11's inline component editor without the
plugin view being reloaded. The view checks the frame again when the pointer
comes back to it, when it is activated, and before Accept. If the QuadPlane or
Single/Dual state changed, it rebuilds its sections, keeping the user's ticked
functions, output assignments and Safe boxes. An output set to a function the
new frame no longer offers (a motor after the frame stops being a QuadPlane)
goes back to its current function. Accept then stops with a note so
the user can check the updated view before accepting again.

Step 14 (`14_esc.param`) removes `SERVO1`–`SERVO32` `_TRIM` entries from the
ESC step file. It keeps saved `_MIN` and `_MAX` values for known propulsion
outputs and imports missing values from the controller. It removes those
endpoints for known nonpropulsion outputs so they cannot override the travel
set in step 11. When the controller does not report an output's function,
step 14 leaves its endpoints alone. On a Tri frame, function 39 (Motor 7) is
the tail yaw servo. Step 14 uses the frame selected in the component editor
first and falls back to the controller's `Q_FRAME_CLASS` when no frame is selected.

Values already staged with the same value are skipped, so accepting twice does
not change anything. Each staged parameter gets a change reason. Trims and
travel are adjusted later by the [Control surface setup](ARCHITECTURE_control_surface_setup.md).

## Lifecycle

The view runs no timers or background reads, so its lifecycle hooks do nothing
except re-checking duplicates on activation. The plugin works without a
flight controller (`requires_flight_controller=False`).

## Source and tests

- Model: `ardupilot_methodic_configurator/plugins/data_model_plane_servo_setup.py`
- View: `ardupilot_methodic_configurator/plugins/frontend_tkinter_plane_servo_setup.py`
- Tests: `tests/plugins/test_data_model_plane_servo_setup.py` and
  `tests/plugins/test_frontend_tkinter_plane_servo_setup.py`
