# Control Surface Setup Plugin Architecture

## Overview

The control surface setup plugin guides the user through setting up the physical
flight controls of a plane, and the tilt servos of a tilt-rotor QuadPlane. It is
shown in the ArduPlane step `23_general_configuration.param`, placed on the left.

It assumes that the RC inputs, the flight controller orientation and the servo
output functions are already set up in earlier steps. It needs a connected flight
controller and battery power for the servos.

Every adjustment is written to the flight controller immediately, so the surfaces
move while the user edits them. **Read from flight controller** reads every
parameter of the tab back from the FC. Values the plugin wrote must read back
unchanged; other values are taken fresh from the FC, so a stale download is
never recorded. Only when every read succeeds and every live edit is confirmed
are the values staged, with a change reason, in the current configuration step.
Otherwise nothing is staged and the dialog lists the parameters that could not
be read or were not confirmed.

References:

- [Four channel plane setup](https://ardupilot.org/plane/docs/guide-four-channel-plane.html)
- [QuadPlane tips: tilt-rotor setup](https://ardupilot.org/plane/docs/quadplane-tips.html#tilt-rotor-setup)
- [Tilt-rotor guide](https://ardupilot.org/plane/docs/guide-tilt-rotor.html)
- [Tilt-rotor setup tips](https://ardupilot.org/plane/docs/tilt-rotor-tips.html): the bench procedure this tab follows
- Tilt output scaling: [ArduPlane tiltrotor.cpp (Plane-4.7.3)](https://github.com/ArduPilot/ardupilot/blob/Plane-4.7.3/ArduPlane/tiltrotor.cpp)

## Components

```text
User
  │
  ▼
plugins/frontend_tkinter_control_surface_setup.py   notebook view, timers, dialogs
  │
  ▼
plugins/data_model_control_surface_setup.py         validation, live writes, read-back/staging
  ├── plugins/backend_servo_telemetry.py            SERVO_OUTPUT_RAW + HEARTBEAT + BATTERY_STATUS reader
  ├── backend_flightcontroller.py                   set_param, fetch_param, set_flight_mode,
  │                                                 request_servo_output_messages
  └── data_model_parameter_editor.py                stage read-back values in the current step
```

## Workflow (one notebook tab per stage)

| Tab | Mode | Adjusts | User action |
| --- | --- | --- | --- |
| 1. Servo direction | FBWA | `SERVOx_REVERSED` | Move the airframe by hand. Surfaces must oppose the motion |
| 2. Stick direction | FBWA or MANUAL (user's choice) | `RCx_REVERSED` for the `RCMAP_ROLL/PITCH/YAW` channels | Move the transmitter sticks |
| 3. Trim and travel | MANUAL | `SERVOx_TRIM`, `SERVOx_MIN`, `SERVOx_MAX` | Trim with sticks centred. Move the transmitter sticks to drive the surfaces to their limits |
| 4. Tilt rotors (`Q_TILT_ENABLE=1` only) | MANUAL / QSTABILIZE | `Q_TILT_TYPE`, `Q_TILT_YAW_ANGLE`, `Q_TILT_FIX_ANGLE`, `Q_OPTIONS`, tilt `SERVOx_REVERSED/MIN/MAX` (and `TRIM` for bicopters) | Point the motors forward (MANUAL) and vertical (QSTABILIZE), repeating both |

Primary flight-control functions: 4 Aileron, 19 Elevator, 21 Rudder,
77/78 Elevon left/right, 79/80 V-tail left/right. Tilt functions: 41, 45, 46,
47, 75 and 76. Several outputs can share a function, for example one per
aileron.

### Safety and preconditions

- Mode switches and live parameter writes need a `HEARTBEAT` from the selected
  flight controller received within the last 3 s, with the
  `MAV_MODE_FLAG_SAFETY_ARMED` flag clear. The mode buttons are disabled, and
  the status line says why, until that holds. The heartbeat also provides the
  flight mode that is restored when the plugin closes. The restore uses the same
  check: if the vehicle is armed or silent when the step is left, the mode is
  not changed and a warning is logged. A reconnect forgets the previous
  heartbeat. Parameter reads and command acknowledgements wait with a typed
  `recv_match` that discards other messages, so while the plugin is active a
  pymavlink message hook passes every HEARTBEAT from the selected FC to the
  model, whichever reader parsed it. An FC that arms during such a read is
  therefore seen before the write that follows it.
- `Tiltrotor::setup()` reads `Q_TILT_TYPE` only at boot, but its metadata has no
  `RebootRequired` flag. The plugin treats it as reboot-required: after a change,
  the tilt tab shows a reboot request and disables the tilt end points, the
  Reversed boxes and its mode buttons until the flight controller has rebooted.
  The tilt mode buttons check again after writing a value typed into a field.
  Setting the type back to its boot value clears the request, and Q_TILT_TYPE
  is listed with the other reboot-required parameters while the request stands.
  The boot type is kept per flight controller, so leaving and reopening the
  step, or a reconnect, does not clear it. Only a reboot does: the plugin reads
  the FC uptime (`SERVO_OUTPUT_RAW.time_usec`, a 32-bit microsecond count) and
  takes the FC as rebooted when that uptime goes backwards, or is shorter than
  the time since the previous reading. Where the uptime may have wrapped
  (about every 71.6 minutes), no reboot is assumed and the request stays.
  When a reboot is seen, the saved `Q_TILT_TYPE` is read from the FC as the new
  boot type.
- Tilt calibration also stays locked while `Q_TILT_TYPE` could not be read from
  the FC, on activation or after a reboot. The tilt settings' **Read from flight
  controller** tries again; after an unread reboot, the first successful read
  becomes the boot type. Until then, `Q_TILT_TYPE` cannot be changed, and it is
  not listed as needing a reboot.
- The tilt settings' **Reboot flight controller** button reboots the FC from
  the plugin, so the user does not have to power-cycle it. It needs the same
  fresh, disarmed heartbeat as bench commands, and asks for confirmation. It
  writes any typed value first, then stops polling and holds the navigation lock
  and the connection-recovery lease while AMC's restart progress window shows
  the reset, the `BRD_BOOT_DELAY` wait, the reconnect and then the parameter
  download. The step resumes afterwards even if the reboot fails with an
  unexpected error, so it is never left paused. The reboot and the
  download that follows use the parameter editor's own
  `reset_and_reconnect_workflow()` and `download_flight_controller_parameters()`,
  as an upload of a parameter that needs a reboot does, so the current step's
  rows get the FC's new values. The reconnect clears the parameter cache, which
  is why the parameters are downloaded again. Without a parameter editor
  (standalone use) the plugin calls `FlightController.reset_and_reconnect()` and
  downloads to a temporary directory instead. A reboot done here is certain, so the saved `Q_TILT_TYPE` is read as the boot
  type without waiting for the uptime check. The step then resumes as after a
  pause: live writes superseded by the download are dropped, telemetry restarts
  on the new connection, and the parameter table is refreshed. The flight mode
  to restore on exit is kept, so leaving the step still returns the FC from its
  `INITIAL_MODE` to the mode it had before the plugin changed it.
- Each servo row keeps the output function it was built with. Before each
  write to a row, `SERVOx_FUNCTION` is read from the FC, because the parameter
  cache does not follow uploads or other ground stations. If it has changed,
  the write is refused and the user is asked to reopen the step; if it cannot
  be read, the write is refused and the user is asked to try again.
- Likewise, before each `RCx_REVERSED` write the stick's `RCMAP_*` is read from
  the FC. If it now maps the stick to another channel, the write is refused and
  the row is updated to the new channel, so the user checks the direction again.
- A mode switch is refused unless the battery voltage is above the arm voltage
  of the lowest-numbered battery the FC reports (`BATT_ARM_VOLT` for id 0,
  `BATT2_ARM_VOLT` for id 1, and so on). The battery is chosen from
  `BATTERY_STATUS` telemetry, not from `BATTx_MONITOR`: the parameter cache does
  not follow other ground stations, and a changed monitor only takes effect
  after a reboot. ArduPilot only reports batteries with a running monitor. For
  the same reason the chosen battery's `*_ARM_VOLT` is read from the FC, once
  per activation, so a battery enabled after the cache was downloaded is not
  checked against a missing (0 V) value. Until that read succeeds the check
  fails; a failed read is retried 5 s after it gave up, and only while
  heartbeats arrive. The read discards the `BATTERY_STATUS` packets that arrive
  while it waits, so the reading's age is checked again after it.
  The voltage is read by the plugin's own telemetry reader, requested with the servo stream, and must be
  less than 3 s old. A separate typed read for it would discard the HEARTBEATs
  queued with it. If no reading arrives for 5 s while the FC is otherwise
  talking (for example after a reboot, which loses the requested interval), the
  stream is requested again, at most every 5 s, also for batteries the cache
  shows as disabled once the FC has reported them. "Battery monitoring is
  disabled" is only shown when the cache shows no monitor and no battery has
  been reported since the step opened.
- The same reboot also drops the `SERVO_OUTPUT_RAW` interval, so outputs then
  arrive only at the `SRx_RC_CHAN` rate (1 Hz by default on Plane) or not at
  all. When no `SERVO_OUTPUT_RAW` has arrived for 0.5 s while a fresh, disarmed
  heartbeat shows the FC is talking, the stream is requested again, at most
  every 5 s.
- Numeric fields write only when the user changed the value, so moving through
  fields sends nothing.
- The tilt tab requires `Q_TILT_MASK > 0` and at least one tilt servo output.
- A warning is shown when `KFF_RDDRMIX = 0`. With that setting the rudder does
  not respond when the plane is rolled in FBWA.
- A warning is shown when a trim is more than 50 µs from 1500 µs. The fix is a
  mechanical adjustment.
- Control-surface end points are range-checked against the firmware metadata,
  defaulting to 500–2200 µs. Tilt servos often need end points beyond that range
  to reach the forward and vertical angles, so for them the range only produces
  a warning beside the value; the value is still written. For control surfaces
  and bicopter tilt servos, `MIN <= TRIM <= MAX` must hold. For other tilt
  servos, `MIN < MAX` must hold.

### Tilt end points

The tab follows the bench procedure in the ArduPilot tilt-rotor setup tips: set
`Q_TILT_YAW_ANGLE` and `Q_TILT_FIX_ANGLE` first, set `SERVOx_REVERSED` so the
motors tilt forward in MANUAL and up in QSTABILIZE, then adjust the forward end
point in MANUAL and the other end point in QSTABILIZE, repeating both.

For continuous, binary and vectored-yaw tilt (`Q_TILT_TYPE` 0–2), ArduPlane
scales the tilt output 0..1 across `SERVOx_MIN..MAX`. A servo that is not
reversed is adjusted at MAX for forward flight and at MIN for hover;
`SERVOx_REVERSED` swaps them. With vectored yaw the full travel spans
90° + `Q_TILT_YAW_ANGLE` + `Q_TILT_FIX_ANGLE` (`Tiltrotor::vectoring`), so the
vertical position QSTABILIZE commands is `YAW/(90+YAW+FIX)` of the way from MIN
to MAX and the level position MANUAL commands is `1 - FIX/(90+YAW+FIX)`. The
firmware drives the servo to those interior positions itself, so adjusting the
end points until the motors are vertical and level in those modes sets the
travel correctly. Each end point also moves the other position, which is why
the user repeats both adjustments. For vectored yaw the view also points to
`Q_OPTIONS` bit 10 (Disarmed Yaw Tilt) to check the yaw limits on the bench.

Bicopter tilt servos (`Q_TILT_TYPE = 3`) are angle outputs
(`Tiltrotor::bicopter_output`): hover is at `SERVOx_TRIM` and full forward at
MIN, or MAX when reversed. The tab adjusts TRIM for hover and records TRIM with
the end points.

`Q_OPTIONS` is shown in the tilt settings as one checkbox per bit, named from
the firmware metadata (`Bitmask`) with the full description as a tooltip. Each
tick live-writes the whole bitmask with only that bit changed, and the tilt
settings' **Read from flight controller** also records `Q_OPTIONS`. Without the
metadata the view points the user to the parameter table instead.

The view highlights the end point that sets each position. The user still sees
which parameter it is and can adjust it directly.

## Lifecycle

- `on_activate`: discards telemetry queued while the plugin was not reading and
  forgets the last heartbeat, so a disarmed heartbeat from before a pause never
  enables bench commands and an old servo packet never looks like a reboot. If
  the queue cannot be emptied at once, the FC uptime baseline is dropped and
  later polls keep discarding, without reading any heartbeat, until a poll finds
  the queue empty. The HEARTBEAT hook ignores what is discarded. On a
  tilt-rotor it reads `Q_TILT_TYPE` from the FC, because the parameter cache does
  not follow live writes. It reads `RCMAP_ROLL/PITCH/YAW` from the FC too, so
  the stick rows name the channels mapped on the FC. These reads stop at the
  first failure, and the `RCMAP_*` reads are skipped when the `Q_TILT_TYPE`
  read failed, so a dead link blocks the window for one 5 s timeout. It then starts a 100 ms telemetry poll (servo PWM and
  flight mode) and a 1 s battery check.
- `on_deactivate` / `destroy`: cancels the timers, restores the flight mode that
  was active before the plugin changed it, and restores the default
  `SERVO_OUTPUT_RAW` stream interval.
- `on_suspend` (either reason) and `on_deactivate`: stop the timers, detach the
  HEARTBEAT hook and drop scheduled field writes. Until the next activation, every write and read-back
  is refused, so nothing is sent while an upload or connection recovery owns
  the link.
- `on_resume`: forgets the plugin's own writes that the FC parameter cache has
  since superseded (a new download, or a changed cached value), then restarts
  polling. `Q_OPTIONS` is also read fresh from the FC before each bit change,
  so ticking one bit never drops bits set elsewhere.

Parameters marked `RebootRequired` in the metadata are listed after reading back,
with a request to reboot the flight controller. The controls are refreshed after
reading back, because the read can change what a field maps to (`Q_TILT_TYPE`
selects which tilt end point is edited).

## Source and tests

- Model: `ardupilot_methodic_configurator/plugins/data_model_control_surface_setup.py`
- View: `ardupilot_methodic_configurator/plugins/frontend_tkinter_control_surface_setup.py`
- Telemetry: `ardupilot_methodic_configurator/plugins/backend_servo_telemetry.py`
- Tests: `tests/plugins/test_data_model_control_surface_setup.py`,
  `tests/plugins/test_frontend_tkinter_control_surface_setup.py` and
  `TestControlSurfaceSetupCommands` in `tests/test_backend_flightcontroller_commands.py`
