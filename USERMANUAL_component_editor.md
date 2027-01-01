# Vehicle Component Editor User Manual

The **Vehicle Component Editor** window is where you describe the hardware of your vehicle:
its components, their properties, and how they are connected to the flight controller.
The parameter values that the [parameter editor](USERMANUAL.md#step-4-parameter-file-editor-and-uploader-interface)
later applies depend on this information, so enter it carefully.

![Vehicle Component Editor Window - simple](images/App_screenshot_Component_Editor.png) ![Vehicle Component Editor Window - normal](images/App_screenshot_Component_Editor_normal.png)

On the left: the window in *simple* GUI complexity, for beginners. On the right: the same window in *normal* GUI complexity.

For the implementation details see the [component editor architecture](ARCHITECTURE_4_component_editor.md).

## When you see this window

The component editor is shown during the vehicle directory setup described in
[Step 2: Vehicle Configuration Directory Selection](USERMANUAL.md#step-2-vehicle-configuration-directory-selection).
It is also shown when you create a project from a `.bin` log, with the firmware fields already filled in
(see [Create a New Vehicle Configuration Directory from a .bin Log File](USERMANUAL.md#create-a-new-vehicle-configuration-directory-from-a-bin-log-file)).
For an existing project, the window opens from the parameter editor's **Edit vehicle components** button
(see [Step 4: Parameter File Editor and uploader interface](USERMANUAL.md#step-4-parameter-file-editor-and-uploader-interface)).

The data you enter is saved to the `vehicle_components.json` file in your vehicle directory.

💡 **TIP**: Have your vehicle's component documentation ready (motor specifications, ESC type, etc.).

## Quick start

1. Change every field to match your vehicle. Start with the components marked as required (see [Components](#components)).
2. Choose the GUI complexity. Use **simple** if you are a beginner, **normal** for everybody else (see [GUI complexity](#gui-complexity)).
3. Check the validation of your input. Fields with invalid values are highlighted in red (see [Validation](#validation)).
4. Press the `Save data and start configuration` button.
5. Confirm the confirmation dialog if it is shown. The window closes and the parameter editor opens.

## Window layout

- **Header**: the window title shows the software version. Under it, the **GUI Complexity** selector and a short explanation.
  Labels of optional properties are displayed in gray text.
  Scroll down to make sure you do not overlook any property.
- **Vehicle image**: the picture of the vehicle. To change it, replace the `vehicle.jpg` file in the vehicle directory.
  If there is no `vehicle.jpg` file, the window asks you to add one.
- **Component sections**: one section per component. Switch to **normal** GUI complexity to access the **Template** controls
  (see [Templates](#templates)).
- **Help button**: at the bottom left of the window. Opens this user manual in your web browser.
- **Save button**: `Save data and start configuration`, at the bottom right of the window.

## GUI complexity

The **GUI Complexity** selector changes how much of the window is shown:

- **simple**: for beginners. Only the minimal mandatory fields are displayed. Optional properties are hidden,
  and so are components that have no mandatory property.
- **normal**: shows all properties, including the optional ones (gray labels).

Your choice is remembered for the next time you open the software.

## Components

These are the components the window can describe.
Components marked as required must be filled in for every vehicle.

| Component | Required | Information to enter |
| --- | --- | --- |
| Flight Controller | Yes | Board, connections to the components |
| Frame | Yes | Frame type and physical properties |
| Battery Monitor | Yes | Voltage and current sensing configuration |
| Battery | Yes | Chemistry, number of cells, capacity, voltage limits |
| ESC | Yes | ESC type, protocol and telemetry |
| Motors | Yes | Motor specifications and mounting |
| RC Controller | No | Transmitter type and configuration |
| RC Transmitter | No | Transmitter part of the remote control system |
| RC Receiver | No | Protocol, channel count and failsafe settings |
| Telemetry | No | Radio type, frequency and range |
| Propellers | No | Size, pitch, material and balance |
| GNSS Receiver | No | Type, antenna configuration and precision |
| Rangefinder | No | Connection and sensor type |

Components whose properties are all optional are hidden in *simple* GUI complexity.
Components with non-optional properties remain visible even when the component itself is optional.
Switch to *normal* to see all components and properties.

## Component details

Most optional information fields are only visible in `normal` GUI complexity mode.

### Product and firmware

The ArduPilot wiki contains more
[information on connecting and configuring flight controller firmware](https://ardupilot.org/copter/docs/common-autopilots.html) for copter vehicles.

All components have **optional** information about the product itself:

![product](images/blog/component_editor_product.png)

The URL can be used to store a link to a datasheet or a link to a shop product page.

Some components have **optional** information about their firmware:

![firmware](images/blog/component_editor_firmware.png)

All components have an **optional** notes field.

### Flight Controller

The ArduPilot wiki contains more [information on connecting and configuring flight controllers](https://ardupilot.org/copter/docs/common-autopilots.html) for copter vehicles.

![flight controller](images/blog/component_editor_flight_controller.png)

Some information, if available, is automatically filed in by the software as seen in the example above.

The **MAVLink System ID** (`MAV_SYSID`, called `SYSID_THISMAV` before ArduPilot 4.7, 1 to 255, default 1) identifies
this vehicle on the MAVLink network.
While the project has no ID of its own, it is taken from the connected flight controller.
Once saved, the project ID wins, so you can change it, also back to 1.
Do not use 255: ground control stations, including this software, normally use it themselves,
so this software refuses to set it on a vehicle.
It is only written to the parameter files when an [ExpressLRS MAVLink receiver](#expresslrs-mavlink-receiver) is selected,
because it must match the *Target SysID* of the ExpressLRS receiver.

### Frame

The ArduPilot wiki contains more [information on connecting and configuring frames](https://ardupilot.org/copter/docs/choosing-a-frame.html) for copter vehicles.

![frame](images/blog/component_editor_frame.png)

The minimum take off weight and the maximum take off weight in Kilo are entered here.
If you have variable payload configure the vehicle at the minimum take off weight.
Only after completely tuned can you add the additional payload.

### Battery Monitor

The ArduPilot wiki contains more
[information on connecting and configuring battery monitors](https://ardupilot.org/copter/docs/common-powermodule-landingpage.html) for copter vehicles.

All supported connection types and their corresponding protocols are:

| Connection Type | Protocol |
| --------------- | -------- |
| `None` | `Disabled` |
| `Analog` | `Analog Voltage Only` |
| `Analog` | `Analog Voltage and Current` |
| `Analog` | `FuelLevelAnalog` |
| `Analog` | `Synthetic Current and Analog Voltage` |
| `I2C1`–`I2C4` | `Solo` |
| `I2C1`–`I2C4` | `Bebop` |
| `I2C1`–`I2C4` | `SMBus-Generic` |
| `I2C1`–`I2C4` | `FuelFlow` |
| `I2C1`–`I2C4` | `SMBUS-SUI3` |
| `I2C1`–`I2C4` | `SMBUS-SUI6` |
| `I2C1`–`I2C4` | `NeoDesign` |
| `I2C1`–`I2C4` | `SMBus-Maxell` |
| `I2C1`–`I2C4` | `Generator-Elec` |
| `I2C1`–`I2C4` | `Generator-Fuel` |
| `I2C1`–`I2C4` | `Rotoye` |
| `I2C1`–`I2C4` | `MPPT` |
| `I2C1`–`I2C4` | `INA2XX` |
| `I2C1`–`I2C4` | `LTC2946` |
| `I2C1`–`I2C4` | `EFI` |
| `I2C1`–`I2C4` | `AD7091R5` |
| `CAN1`–`CAN2` | `DroneCAN-BatteryInfo` |
| `PWM` | `FuelLevelPWM` |
| `SPI` | `INA239_SPI` |
| `other` | `ESC` |
| `other` | `Sum Of Selected Monitors` |
| `other` | `Torqeedo` |
| `other` | `Scripting` |

It is strongly recommended to use a battery monitor.
But if you do not have one select `none` in the flight controller connection:

![battery monitor none](images/blog/component_editor_battery_monitor_none.png)

If your battery monitor has an analog connection to the FC, select `analog` and one of the possible protocols:

![battery monitor analog](images/blog/component_editor_battery_monitor_analog.png)

If your battery monitor has an I2C connection to the FC, select the I2C bus and one of the possible protocols:

![battery monitor i2c](images/blog/component_editor_battery_monitor_i2c.png)

If your battery monitor has a CAN connection to the FC, select the CAN bus:

![battery monitor can](images/blog/component_editor_battery_monitor_can.png)

If your battery monitor has a SPI connection to the FC, select the SPI bus:

![battery monitor spi](images/blog/component_editor_battery_monitor_spi.png)

If your battery monitor has a PWM connection to the FC, select the PWM:

![battery monitor pwm](images/blog/component_editor_battery_monitor_pwm.png)

Otherwise select `other` and one of the possible protocols:

![battery monitor other](images/blog/component_editor_battery_monitor_other.png)

### Battery

The ArduPilot wiki contains more
[information on connecting and configuring batteries](https://ardupilot.org/copter/docs/common-powermodule-landingpage.html) for copter vehicles.

![battery](images/blog/component_editor_battery.png)

Select the correct battery chemistry, doing so will automatically set typical voltage thresholds for that battery chemistry
(see [Battery chemistry and cell voltages](#battery-chemistry-and-cell-voltages)).

Afterwards you should tweak the voltage thresholds to meet your requirements.

- `Volt per cell max` - PID values will only scale when below this voltage
- `Volt per cell arm` - vehicle will only arm if battery voltage is above this threshold
- `Volt per cell low` - first failsafe level gets triggered when below this value
- `Volt per cell crit` - second failsafe level gets triggered when below this value
- `Volt per cell min` - PID values will only scale when above this voltage

They must obey `Volt per cell crit` < `Volt per cell low` < `Volt per cell arm` < `Volt per cell max`

`Number of cells` is the number of cells connected in series.
For a 6S battery this is 6.

#### Battery chemistry and cell voltages

The battery **Chemistry** selects the recommended cell voltage limits for the battery.
The available chemistries are: `LiIon`, `LiIonSS`, `LiIonSSHV`, `Lipo`, `LipoHV`, `LipoHVSS`, `NiCd` and `NiMH`.

When you change the chemistry, the software shows a warning and replaces the cell voltage limits (maximum, arm, low, critical and minimum)
with the recommended values for the new chemistry. **Any custom voltage values you typed are overwritten.**
If you need custom limits, change the chemistry first and then edit the voltages.

#### Battery discharge characteristics

The voltage thresholds depend on multiple factors:

- **Battery Chemistry**: LiPo, LiFe, Li-ion, etc. have different discharge curves
- **Temperature**: Battery voltage varies significantly across temperature ranges
- **Load Current (C-rating)**: Higher discharge currents reduce available voltage
- **Specific Battery**: Each manufacturer's battery has unique characteristics

The following graphs show typical LiPo discharge curves.

![state-of-charge vs. Load Current](images/blog/typical_lipo_discharge_vs_load.png)

![state-of-charge vs. Temperature](images/blog/typical_lipo_discharge_vs_temperature.png)

**Always request these discharge curves from your battery manufacturer** to properly configure the voltage thresholds for your specific battery and operating conditions.
This ensures your vehicle operates safely and reliably across all expected temperatures and load conditions.

### ESC

The ArduPilot wiki contains more [information on connecting and configuring ESCs](https://ardupilot.org/copter/docs/connect-escs-and-motors.html) for copter vehicles.

Electronic speed controllers have a `FC->ESC Connection` for control of the motor speed and
an optional `ESC->FC Telemetry` for telemetry feedback from the ESC to the flight controller.

![esc main out](images/blog/component_editor_esc_main_out.png)

The `FC->ESC Connection` type can be `Main Out`, an `AIO` integrated output, a serial port, or a CAN bus.
The protocol is determined by the `MOT_PWM_TYPE` parameter (e.g. `Normal`, `DShot600`) for PWM outputs,
or the serial/CAN protocol (e.g. `FETtecOneWire`, `DroneCAN`) for digital connections.

The `ESC->FC Telemetry` type and protocol describe the return path:

| Connection Type | Protocol | Notes |
| --------------- | -------- | ----- |
| `None` | `None` | No ESC telemetry |
| same as FC->ESC | `BDShotOnly` | BDShot only on Main Out and/or AIO, without serial port backup channel |
| serial port | `ESC Telemetry` | DShot or BDShot serial telemetry backup channel |
| serial port | `FETtecOneWire` | Bidirectional FETtec protocol on the same wire |
| serial port | `Scripting` | For T-Motor/Hobbywing Datalink v2 serial telemetry |
| serial port | `Torqeedo` | For Torqeedo telemetry |
| serial port | `CoDevESC` | For CoDevESC serial telemetry |
| CAN port | `DroneCAN` | Telemetry over CAN bus |

When using BDShot only on `Main Out` (1-8) and/or `Aux I/O` (9-14) connection, without serial port backup channel:

![ESC telemetry BDShotOnly](images/blog/component_editor_esc_telem_main_out_aio.png)

When using DShot or BDShot with a serial port backup channel:

![ESC telemetry serial](images/blog/component_editor_esc_telem_serial.png)

### Motors

The ArduPilot wiki contains more [information on connecting and configuring motors](https://ardupilot.org/copter/docs/connect-escs-and-motors.html) for copter vehicles.

![Motor configuration interface showing pole count input](images/blog/component_editor_motors.png)

Enter the number of magnetic **poles** of the motor rotor.
This is the **P** number in the common `nNmP` motor winding notation (e.g. `12N14P` → 14 poles).
The value must be an even integer.
It is used by ArduPilot to calculate the actual motor RPM from the ESC telemetry electrical frequency.

### Propellers

The ArduPilot wiki contains more [information on connecting and configuring propellers](https://ardupilot.org/copter/docs/connect-escs-and-motors.html) for copter vehicles.

![Propeller configuration interface showing diameter input](images/blog/component_editor_propellers.png)

Enter the propeller **diameter in inches**.
This value affects many initial PID values.

### GNSS Receiver

The ArduPilot wiki contains more
[information on connecting and configuring GNSS receivers](https://ardupilot.org/copter/docs/common-positioning-landing-page.html) for copter vehicles.

![GNSS receiver configuration interface](images/blog/component_editor_gnss.png)

Select the FC connection **type** (serial port or CAN bus) and the matching **protocol**:

| Connection Type | Protocol |
| --------------- | -------- |
| None | `None` |
| CAN bus | `DroneCAN` |
| serial port — auto-detect | `AUTO` |
| serial port — vendor-specific | other |

If you do not have a GNSS receiver, select `None` as the connection type.

### Rangefinder

The ArduPilot wiki contains more
[information on connecting and configuring rangefinders](https://ardupilot.org/plane/docs/common-rangefinder-landingpage.html).

This describes the first rangefinder (`RNGFND1`).
Select the FC connection **type** (serial port, I2C bus, CAN bus, analog or PWM input) and then the **protocol**,
which is the sensor type.
The protocol list only offers the sensors that can use the chosen connection type.
The sensor names come from the ArduPilot parameter documentation of your firmware version.

The component sets `RNGFND1_TYPE`, and for a serial sensor the protocol of the chosen serial port, in the `62_range_finder.param`
configuration step of ArduCopter, ArduPlane and Rover.
Heli has no such step, so the component is only documentation there.

In ArduCopter, ArduPlane and Rover, the shortcut from step 35 to step 70 stops at step 62 if you selected a rangefinder sensor
or the step file already enables one. Review and upload the rangefinder settings there.
Advancing then takes you to step 70. Simple mode takes this shortcut automatically.
If you decline the shortcut in normal mode, the steps follow their usual order.

Moving the rangefinder to another serial port also moves the port's other settings in that step.
If you change to a rangefinder that does not use a serial port, they stay in the step.
If the component is `None` but the step already sets up a serial rangefinder, its port counts as the old port.
If several serial ports are set to Rangefinder and the component did not set any of them, they are all left as they are,
because the step cannot tell which one belongs to the first rangefinder.
The serial port of a second rangefinder is left as it is.
ArduPilot gives the lowest-numbered serial port set to Rangefinder to the first serial rangefinder,
so connect the first one to a lower-numbered port than the second one.
The step warns you if a lower-numbered port than the one you selected is also set to Rangefinder,
in the step or on the flight controller.
If you make such a move inside the configuration step, you are asked whether to disable the old port.
The separate component editor window does not ask, so check the protocol of the old port yourself.
If the sensor cannot use the new connection type, it is cleared and you must select another one.
Until then, the step only moves serial settings that it already has. It does not add new ones.
You can temporarily reuse a port in a configuration step.
If moving the rangefinder would rename `SERIAL1_BAUD` to an existing `SERIAL5_BAUD` in that step,
the parameter editor stops the move so you can decide which baud rate to keep.

For a CAN rangefinder, step 62 keeps the existing CAN settings. `CAN_Pn_DRIVER` assigns a driver to physical port `n`.
For example, with `CAN_P2_DRIVER` set to `1`, CAN2 uses `CAN_D1_PROTOCOL`.

When you upgrade an ArduCopter or Rover project older than format 2, including one without a format version,
the configurator adds `62_range_finder.param` if no existing configuration step sets a `RNGFND*` parameter.
If a step already sets one, the configurator leaves those settings in place and skips adding the file.
The Rangefinder component does not change those earlier steps.

If you do not have a rangefinder, leave both fields at `None`.
`None` leaves the configuration step as it is: it does not change `RNGFND1_TYPE`
or the serial port settings.
To disable a rangefinder that is already configured, set `RNGFND1_TYPE` to `0` in that step.

`PWM` covers two `RNGFND1_TYPE` values, so for a PWM rangefinder the step keeps the `RNGFND1_TYPE` value from the file.
If that value is not a PWM type (`5` or `22`), the step shows a warning.

### RC Controller

The ArduPilot wiki contains more [information on connecting and configuring RC controllers](https://ardupilot.org/copter/docs/common-rc-systems.html) for copter vehicles.

The hand-held controller used by the pilot.
Enter the manufacturer and model for documentation purposes.
This component has no FC connection — it communicates wirelessly via the RC Transmitter and RC Receiver pair.

### RC Transmitter

The ArduPilot wiki contains more [information on connecting and configuring RC transmitters](https://ardupilot.org/copter/docs/common-rc-systems.html) for copter vehicles.

The RF transmitter module (may be integrated in the RC Controller or a separate module).
Enter the manufacturer and model for documentation purposes.
This component has no FC connection.

### RC Receiver

The ArduPilot wiki contains more [information on connecting and configuring RC receivers](https://ardupilot.org/copter/docs/common-rc-systems.html) for copter vehicles.

Select the FC connection **type** and **protocol** that match how the receiver is wired to the flight controller:

| Connection Type | Protocol |
| --------------- | -------- |
| RCin/SBUS — auto-detect all protocols | `All` |
| RCin/SBUS | `PPM` |
| RCin/SBUS or serial | `SBUS` / `SBUS_NI` |
| serial port | `DSM` |
| serial port | `CRSF` |
| serial port | `FPORT` |
| serial port | `MAVRadio` |
| serial port — ExpressLRS MAVLink | `MAVLink2` |
| serial port — vendor-specific | other |

If your receiver is connected to a dedicated RC input pin, choose `RCin/SBUS` as the type.
If it is connected to a UART (e.g. CRSF, FPORT, DSM), choose the corresponding serial port.

#### ExpressLRS MAVLink receiver

Choose a serial port and the `MAVLink2` protocol for an ExpressLRS receiver that carries RC and telemetry over MAVLink
(the ExpressLRS *Link Mode* `MAVLink`).
This is not the same as `MAVRadio`, which is for a telemetry radio that also forwards RC channels.
The software then derives, for the chosen port `SERIALx`:

| Parameter | Value | Why |
| --------- | ----- | --- |
| `SERIALx_PROTOCOL` | 2 (MAVLink2) | the receiver speaks MAVLink instead of `RCIN` (23) |
| `SERIALx_BAUD` | 460 (460800 baud) | fixed baud rate of ExpressLRS MAVLink |
| `RSSI_TYPE` | 5 (telemetry radio RSSI) | the link quality is reported over MAVLink |
| `MAV_SYSID` (`SYSID_THISMAV` before 4.7) | the *MAVLink System ID* of the Flight Controller component | must match the receiver *Target SysID* |
| `RC_PROTOCOLS` | 1 (All, the default) | the RC channels arrive as MAVLink messages |

Set the receiver *Target SysID* (default 1) and *Source SysID* (default 255) in the ExpressLRS Lua script under
*Other Devices*, and set the ExpressLRS `Link Mode` to `MAVLink`.
See the [ExpressLRS MAVLink documentation](https://www.expresslrs.org/software/mavlink/) for the transmitter and receiver setup.
Their guide also asks to set the `SRx_*` / `MAVx_*` stream rates of that serial port to 1
(except `ADSB`, `PARAMS` and `RAW_CTRL`, which stay 0).
This is not derived by this software yet.

Limitations:

- The flight controller import cannot recognise this setup, because `SERIALx_PROTOCOL` 2 is also an ordinary MAVLink telemetry port.
  Select `MAVLink2` on the RC Receiver manually. Once selected, reopening the project keeps it.
- The rows `RSSI_TYPE`, `MAV_SYSID` (or `SYSID_THISMAV`) and `SERIALx_BAUD` are only written while `MAVLink2`
  is selected on a serial port.
  They are not removed when you later select another protocol or serial port.
  Check them in the receiver step, because they may overwrite earlier values.
- Do not place a telemetry radio on the same serial port, it would run at 460800 baud.
  The component editor rejects a telemetry entry on that port unless it uses `MAVLink2`.
- When you create a new project and AMC infers the components from the flight controller, the `MAVLink2` choice
  is dropped if the controller has one other RC protocol enabled, or several together with `RCIN` on a serial port.
  It is also dropped if `RC_PROTOCOLS` is 1 and the receiver port no longer uses `MAVLink2`, or does not run at
  460800 baud while another serial port is set to `RCIN`.
  An existing project keeps its choice when you open it.
- A system ID is only written once the project has one, taken from the flight controller or changed by you.
  Flight Controller component templates neither save it nor change it.
- Some existing settings break the RC link over MAVLink and are not changed by this software. Check that
  `SERIALx_OPTIONS` of the receiver port is 0 (no inversion or half-duplex), that `RC_OPTIONS` does not have
  bit 1 (ignore MAVLink overrides) set and that `RC_OVERRIDE_TIME` is not 0.

### Telemetry

The ArduPilot wiki contains more
[information on connecting and configuring telemetry links](https://ardupilot.org/copter/docs/common-telemetry-landingpage.html) for copter vehicles.

For extremely low cost, we recommend using [ESP32 hardware with dronebridge firmware](https://ardupilot.org/copter/docs/common-esp32-telemetry.html)

Select the FC connection **type** (serial port or CAN bus) and the matching **protocol**:

| Connection Type | Protocol | Notes |
| --------------- | -------- | ----- |
| None | `None` | when not present |
| serial | `MAVLink2` | recommended for most ground stations |
| serial | `MAVLink1` | legacy ground stations |
| serial | `MAVLink High Latency` | satellite / low-bandwidth links |
| serial | `DDS XRCE` | ROS 2 micro-XRCE-DDS bridge |
| serial | other | vendor-specific |

If you do not have a telemetry radio, select `None` as the connection type.

## Entering values

- **Dropdown lists** (comboboxes) offer the allowed values. Choosing a value from the list is the safest option.
- **Text fields** accept numbers or text. Values outside the allowed limits are highlighted in red (see [Validation](#validation)).
- **Connections to the flight controller** (ports, protocols and telemetry types) must match the physical wiring.
  The parameter values depend on them, so re-enter them if you change the wiring later.
- Some battery settings are linked to the battery chemistry (see [Battery chemistry and cell voltages](#battery-chemistry-and-cell-voltages)).

## Validation

Only the Vehicle Component Editor window checks whether components have conflicting port assignments.
Use **Edit vehicle components** to review the connections for your vehicle.
The [parameter editor](USERMANUAL.md#step-4-parameter-file-editor-and-uploader-interface) allows different steps to use
the same port for different purposes. For example, you can test a sensor in one step and restore the port's usual protocol
in a later step. The two files should retain their respective values.

The software checks your input before saving:

- Fields with an invalid value get a red background.
- When you press `Save data and start configuration`, a *Validation Errors* message lists the first three problems
  and tells you how many more there are.
- Correct the red fields and press `Save data and start configuration` again. Nothing is saved by that button while errors remain.

## Templates

Templates store the properties of a component so you can reuse them across vehicles.

- **Apply a template**: next to the component, press the **▼** button labelled **Template**, and choose a template from the list.
  The component's fields are filled in and a *Template Applied* message confirms the change.
  If the list says *No component templates available*, you have not saved any template for that component yet.
- **Save a template**: fill in the component, then press the template save button. Enter a name for the template,
  which is pre-filled with a suggested name. If a template with the same name exists, you are asked to confirm the overwrite.
- Templates are saved in your user templates file, so they are available for your next vehicles.

Saving a template does not change your vehicle directory. Only `Save data and start configuration` writes the vehicle's data.

## Saving and closing

- **Save data and start configuration**: validates the data, shows the confirmation dialog (if it is enabled),
  saves `vehicle_components.json` and closes the window. The parameter editor opens next.
- **Confirmation dialog**: asks you to confirm that *all component properties are correct*, because the parameter values depend on them.
  Answer *Yes* only after you have scrolled through the whole window.
- **Closing the window** (the window's close button) asks *Save changes?*:
  - **Yes**: saves the data and quits. This is not the same as the Save button: validation errors are not checked,
    the confirmation dialog is not shown, and the parameter editor does not open. When you are creating a new project,
    the program exits after saving. If the save fails, the error is shown and the window stays open.
  - **No**: discards your changes. If the vehicle directory was just created from a template, the files created for it are removed.
  - **Cancel**: returns to the window without closing it.

## Troubleshooting

- **A field is red**: the value is invalid or outside the allowed range. Read the *Validation Errors* message and correct the value.
- **The save fails**: the error message explains the problem, for example a file access or permission issue.
  Check that the vehicle directory is not open in another program and that you have write permission.
- **A component is missing**: switch the **GUI Complexity** to *normal*. In *simple* mode, components whose properties are all optional are hidden.
- **You changed the wiring or the hardware**: update the affected components in the window and save again,
  so the parameter values are recalculated from the new data.
- **Vehicle image missing**: add a `vehicle.jpg` file to the vehicle directory.
- **Still stuck**: see the [troubleshooting section](USERMANUAL.md#troubleshooting) of the main user manual, or the [FAQ](https://ardupilot.github.io/MethodicConfigurator/FAQ.html).

## Related documentation

- [User manual](USERMANUAL.md): the complete workflow, from connection to the parameter upload.
- [Component editor architecture](ARCHITECTURE_4_component_editor.md): design and implementation details for developers.
