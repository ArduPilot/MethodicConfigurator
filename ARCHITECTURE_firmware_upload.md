# Firmware Upload Architecture

Firmware upload flashes an ArduPilot APJ image through the board bootloader and
reconnects to the flight controller. It is separate from parameter configuration
because entering the bootloader interrupts the active MAVLink connection.

For startup commands, firmware selection, upload procedures, progress, and recovery
instructions, see the [firmware upload user manual](USERMANUAL_firmware_upload.md).

## Responsibilities

```mermaid
flowchart TD
    WINDOW[Firmware upload window] --> UPLOAD[backend_firmware_upload.py]
    UPLOAD --> CATALOG[Official firmware manifest]
    UPLOAD --> FACADE[backend_flightcontroller.py]
    FACADE --> ATTEMPT[backend_flightcontroller_firmware.py]
    ATTEMPT --> MAV[MAVLink connection]
    ATTEMPT --> BOOT[backend_flightcontroller_bootloader.py]
    BOOT --> MODEL[data_model_firmware_upload.py]
    BOOT --> SERIAL[pyserial]
    BOOT --> FC[ArduPilot bootloader]
```

- `backend_flightcontroller.py` exposes `upload_apj_firmware()` and delegates the
  firmware workflow after checking for a direct serial connection.
- `backend_flightcontroller_firmware.py` owns the upload attempt: trusted digest
  and USB identity checks, bootloader entry, verified application reconnect,
  safe recovery, and parameter cache decisions.
- `backend_flightcontroller_bootloader.py` owns APJ file I/O, serial discovery,
  bootloader protocol traffic, progress, retries, and cleanup.
- `data_model_firmware_upload.py` contains APJ parsing, image normalization,
  compatibility rules, upload stages, and typed errors. It does not access files,
  serial ports, MAVLink, or Tkinter.
- `frontend_tkinter_firmware_upload.py` provides the embedded and standalone
  upload window. It presents the available releases, gathers confirmation and
  displays upload progress without implementing catalog or flashing rules.
  Standalone startup reuses the shared connection bootstrap. Embedded callers pass
  their Tk parent and connected controller.
  Callers may inject the upload service and worker launcher; production defaults
  use `FirmwareUploadService` and daemon threads. Deferred launchers let tests run
  catalog and upload tasks explicitly without threads or network access.
  Queue polling only drains events and reschedules itself. Single-event dispatch,
  final confirmation, and upload-result presentation are separate handlers, so
  presentation tests do not depend on timers. Confirmation always releases its
  waiting worker, including when the dialog fails.
  Board identity and connection controls share a rendering helper that only uses
  loaded board information. Catalog refresh remains an explicit operation;
  finishing an upload preserves its result status and never downloads a catalog.
  A missing or changed board ID clears stale selections before rendering.
  The project opener obtains that shared controller through `VehicleProjectManager`
  and waits for the modal child without destroying or hiding its own window.
  On Windows the owner is also disabled until the child closes. The upload window
  has 30% more height on Windows, before DPI scaling.
  A successful or failed upload, connecting a board with Connect, or removal of a
  previously detected board while idle, sets a sticky restart-required flag; reconnecting or a later safe cancellation cannot
  clear it. Worker errors retain their exception type until rendered on the Tk thread.
  Safe cancellation before erase does not set this flag on its own.
  If no upload result dialog has already asked for a restart, closing the child with
  this flag shows a notice first.
  When the child closes with restart required, the project opener disconnects the
  controller, destroys its window, and exits AMC. The user restarts AMC to load the
  current firmware state. No post-upload parameter/default download, project refresh,
  or persistence is performed. Closing without an upload attempt or after safe
  cancellation returns to project selection when no restart requirement was recorded.
  Closing during an upload is refused.
- `backend_firmware_upload.py` loads the official manifest, filters APJ releases
  by board ID, downloads and validates the selected image, then invokes the upload
  facade. Its progress and confirmation callbacks keep the service independent of Tk.
  It checks serial-port presence without reading MAVLink traffic and disconnects a
  retained connection when its USB port disappears. The frontend schedules this check
  once per second, invalidates pending catalog results on disconnect, and enables
  **Connect**. Monitoring is suspended while connecting or uploading so bootloader
  re-enumeration is not mistaken for an unexpected disconnect.
- `data_model_firmware_catalog.py` validates manifest descriptors and accepts only
  HTTPS APJ URLs on the official firmware host for the connected board ID.
  Pure selection helpers supply firmware types, targets, version labels, preferred
  choices, and exact release resolution. The frontend renders these choices and
  resets version selection after a type or target change.

The connection manager remains the source of truth for MAVLink state. The bootloader
adapter may close and recreate that connection, but does not keep a second long-lived
connection state.

Bootloader-only connections are opt-in. Only the firmware window passes
`allow_bootloader=True` to `connect`. The connection manager then probes serial ports
with the bootloader protocol after MAVLink attempts fail, and records the board ID with
`bootloader_only` set and no MAVLink master. Other callers keep rejecting such ports.
Upload then runs without a bootloader-entry command, since the controller is already in
its bootloader. Bootloader-only connections are not saved as the last successful connection.

## Upload invariants

The user-facing workflows for
[official releases](USERMANUAL_firmware_upload.md#installing-an-official-release) and
[local APJ files](USERMANUAL_firmware_upload.md#uploading-a-local-apj-file) share the
following implementation constraints:

- The upload service binds the SHA-256 of the downloaded or local APJ descriptor
  to the exact file passed to the upload facade.
- APJ parsing and validation precede the MAVLink bootloader-entry command.
- If the serial connection drops after the bootloader reboot command is sent but before
  its acknowledgement, the uploader checks for the captured controller's bootloader.
  A failed command write or an explicit rejection still stops bootloader entry. Identity,
  board compatibility, trusted digest, and final confirmation remain required before erase.
- Never erase or program before APJ validation, board matching, capacity checks,
  trusted-digest verification, and final confirmation pass.
- Reconnection is bound to the captured USB serial number and/or physical location.
  Interface metadata is only a disambiguation hint and may differ because the
  application and bootloader can expose different CDC interfaces; interface suffixes
  such as Linux `1-2.3:1.2` are ignored for physical matching. Ambiguous matches fail
  closed.
- When entering the bootloader from MAVLink, eight board IDs can use a legacy
  bootloader USB ID at the captured physical location if the USB serial changes.
  The map covers FMUv2/FMUv3 (9, `26ac:0011`), FMUv4 (11, `26ac:0012`), FMUv4 Pro
  (13, `26ac:0013`), FMUv5 (50, `26ac:0032`), Pixhawk6X (53, `3185:0035`),
  Pixhawk6C (56, `3185:0038`), MindPX v2 (88, `26ac:0030`), and CUAV-7-Nano
  (7000, `3163:004c`). The location must have exactly one serial-port candidate,
  and bootloader board-ID checks and final confirmation still apply.
- Uploads that start in the bootloader use strict USB identity to find the upload
  port. The identity comes from Connect and stays fixed across upload retries.
  After reboot, those same eight board IDs can fall back to the captured USB
  location only if no candidate there has the original serial. The resolver can
  use the original interface suffix to distinguish two CDC ports at that location.
  Uploads that start in MAVLink use strict USB identity for the application reconnect.
- Cancellation is checked at safe boundaries and never interrupts a bootloader
  packet. Before erase, the held bootloader is rebooted only after an explicit
  successful reboot acknowledgement, except for protocol revision 2 which does
  not send one; otherwise bootloader recovery fails.
- Bootloader discovery has a 15-second wall-clock budget. Serial response timeouts
  and retry delays are capped by the remaining budget, so a port that opens but
  does not answer cannot extend discovery indefinitely.
- After erase begins, any erase, programming, verification, or reboot failure
  prevents a normal MAVLink reconnect unless a safe bootloader abort has confirmed
  a reboot. User recovery instructions are documented in
  [Troubleshooting](USERMANUAL_firmware_upload.md#troubleshooting).
- Serial transports are closed on successful uploads and handled protocol/error
  paths, and cleanup cannot mask the original upload failure.
- Full-chip erase is refused because the client cannot yet determine target MCU
  capability safely; normal erase remains supported.

## Implemented modules

### `backend_flightcontroller_bootloader.py`

`FlightControllerBootloaderBackend` is an internal transport adapter. It loads the
APJ, enters and discovers the held bootloader, and passes the image to
`BootloaderClient`. The upload attempt performs trusted-digest and stable-USB-identity
policy checks before invoking it. The client handles protocol synchronization, board
and capacity checks, erase/program/verify, reboot, and transport cleanup; the backend
owns serial-open retries and their wall-clock budget. Discovery resolves the captured
USB identity before each open, fails closed on zero or multiple matches, and shares
injected clock and sleep functions with the client for bounded, testable timing.
The client notifies the upload attempt only when a pre-erase reboot succeeds,
including when discovery ends without identifying the bootloader.

### `backend_flightcontroller_firmware.py`

`FirmwareUploadAttempt` validates the trusted digest and pre-reboot board
identity, enters the bootloader as needed, and verifies the returned
`AUTOPILOT_VERSION` board ID before saving the connection for startup. A missing
or mismatched board ID closes the connection and preserves the previous startup port.
After cancellation before erase, a successful identity-bound reconnect and board-ID
check restore the unchanged parameter cache in place, preserving shared references.
Cancellation before bootloader entry leaves the existing connection and cache alone.
Failed cancellation recovery is reported as an upload failure, requiring an AMC
restart rather than returning to an invalid configuration session.
After an abort, a confirmed safe reboot releases a bootloader-only connection.
If the attempt entered the bootloader from MAVLink, the same notification permits
reconnect to the original board. Verified flash and abort both use the same
reconnect and port persistence logic, but only safe cancellation restores parameters.

## Domain and error model

`data_model_firmware_upload.py` provides the immutable `FirmwareImage` and
`BootloaderInfo` objects, the `UploadStage` state machine, image padding, CRC helpers,
and typed errors. Its functions are usable without serial or GUI dependencies.

Errors identify the failed stage and are translated by the caller into user-facing
messages. They cover invalid APJ, digest or identity mismatch, unsupported protocol,
serial discovery, erase/program/verify, cancellation/recovery, and reconnect failure.

## Testing boundary

Use pure tests for APJ parsing, image normalization, compatibility, CRCs, state
transitions, and error classification. Use fake serial transports and fake MAVLink
connections for protocol framing, retries, erase/program/verify ordering, USB
re-enumeration, cancellation, cleanup, reconnect, and post-flash identity checks.

Hardware tests should be separately marked and require an explicitly selected serial
device.

## References

- [ArduPilot uploader](https://github.com/ArduPilot/ardupilot/blob/master/Tools/scripts/uploader.py)
- [ArduPilot bootloader documentation](https://ardupilot.org/dev/docs/bootloader.html)
- [pymavlink](https://github.com/ArduPilot/pymavlink)
- [`ARCHITECTURE.md`](ARCHITECTURE.md)
