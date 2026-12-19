# Customizing configuration steps

> ⚠️ **For most users**: You don't need to customize these files.
> This section is intended for advanced users, integrators, and developers who need to extend or modify the configuration workflow.

The ArduPilot Methodic Configurator uses several configuration files to manage and visualize vehicle parameters.
These files are crucial for the tool's operation and are organized in a specific directory structure.

## Overview of Configuration Files

The ArduPilot Methodic Configurator relies on the following key files:

- **Intermediate Parameter Files** (`.param`): Located in the vehicle-specific directory with two-digit prefixes (e.g., `02_imu_setup.param`).
  These contain the parameters configured in each step and are editable plain text files.
  Each file modifies a small subset of the flight controller's 1200+ parameters, enabling a stepwise configuration approach that reduces errors and improves traceability.

- **Configuration Steps File** (`configuration_steps_*.json`): Defines the workflow, documentation, explanations, and advanced behavior for each parameter file.
  Searched first in the vehicle-specific directory, then in the application's installation directory.
  A vehicle-specific file is used only if it passes schema validation; otherwise, the bundled file is tried.
  Unreadable files and invalid JSON or text encoding also trigger this fallback.
  Logs identify the rejected file path and the bundled file that was loaded.
  If neither file is valid or available, no configuration-step documentation or forced/derived parameters are loaded.

- **Default Parameter Values File** (`00_default.param`): Located in the vehicle-specific directory.
  Automatically downloaded from the flight controller via MAVFTP or extracted from a `.bin` log file when creating a new project.
  If broken or missing regenerate with:

  ```bash
  extract_param_defaults bin_log_file.bin -o 00_default.param
  ```

- **ArduPilot parameter documentation file** (`apm.pdef.xml`): Contains parameter documentation and metadata in XML format.
  Searched in this order: vehicle directory → installation directory → automatically downloaded
  from the [upstream location for the firmware version](#upstream-parameter-metadata).
  Generate from ArduPilot source code if needed:

  ```bash
  cd ardupilot
  ./Tools/autotest/param_metadata/param_parse.py --vehicle ArduCopter --format xml
  cp apm.pdef.xml /path/to/your/vehicle/directory
  ```

- **Vehicle Components File** (`vehicle_components.json`): Located in the vehicle-specific directory.
  Stores information about all vehicle components (flight controller, frame, battery, ESC, motors, propellers, receivers, GNSS, telemetry, etc.)
  including their connectivity, specifications, firmware versions, and notes.
  Used for deriving parameter values based on component specifications and validating configuration compatibility.
  Created manually or imported from templates.

- **Vehicle Image File** (`vehicle.jpg`): Located in the vehicle-specific directory.
  Optional photograph or diagram of the vehicle displayed in the GUI for visual reference during configuration.
  Helps users identify the correct vehicle and its physical layout during setup.

## Upstream Parameter Metadata

ArduPilot generates `apm.pdef.xml` from parameter descriptions in its vehicle and library source code using
`Tools/autotest/param_metadata/param_parse.py --vehicle <source_vehicle> --format xml`.
Methodic Configurator downloads these generated files; ArduPilot maintains their generation and publication.

| Firmware version | Download URL |
| --- | --- |
| Below 4.7.2 | `https://autotest.ardupilot.org/Parameters/versioned/<vehicle>/stable-<version>/apm.pdef.xml` |
| 4.7.2 and newer | `https://firmware.ardupilot.org/<vehicle>/stable-<version>/__METADATA__/apm.pdef.xml` |

The [historical metadata publisher](https://github.com/ArduPilot/ardupilot/blob/0c9b31f8323bd0ccaf6ff5dc26df987a7e66ec20/Tools/scripts/generate_pdef.xml_metadata.py)
checks out release tags, runs the parameter parser, adds provenance, and supports uploading the resulting versioned files.
These are served under [versioned parameter documentation](https://autotest.ardupilot.org/Parameters/versioned/).
The [firmware build script](https://github.com/ArduPilot/ardupilot/blob/60993a422c579f4c0a0cfdda125484e023cc6732/Tools/scripts/build_binaries.py)
generates metadata for firmware releases and places it in each release's `__METADATA__` directory, including
`apm.pdef.xml`, compressed copies, and release-tag information. For example, see
[Copter 4.7.2 metadata](https://firmware.ardupilot.org/Copter/stable-4.7.2/__METADATA__/).

`<version>` is the firmware release version, such as `4.7.2`. Server directory names are `Copter`
(also used for Heli), `Plane`, `Rover`, `Sub`, and `Blimp`.
AntennaTracker uses `Tracker` on the historical server and `AntennaTracker` on the firmware server;
AP_Periph uses `Periph` and `AP_Periph`, respectively.
When no firmware version is specified, the generic `https://autotest.ardupilot.org/Parameters/<vehicle_type>/`
location is used. Local cached XML files retain precedence over downloads.

If the release download fails during project loading or log analysis, Methodic Configurator can try a matching
major.minor snapshot from [ParameterRepository](https://github.com/ArduPilot/ParameterRepository), followed by generic
development metadata. Snapshot families include Copter (also Heli), Plane, Rover, Sub, Tracker, AP_Periph, and Blimp.
SITL skips the snapshot fallback. Multi-digit components are preserved: for example, Plane `3.10.0` uses `Plane-3.10`.
The standalone editor requires the exact release metadata and reports an error if it cannot be downloaded.

Methodic Configurator reads the release tag from `apm.pdef.xml`. For untagged downloads, it adds a comment to the
XML identifying the release, major.minor snapshot or development source. Older untagged files use the saved
controller firmware version unless `vehicle_components.json` contains a separate `Parameter metadata firmware version`.
AMC keeps this field when the controller version changes and a failed refresh leaves an untagged cache in place.
It removes the field once the XML identifies its own source.

On a connected open, a missing or unusable XML file, a version mismatch, or a cache marked as development triggers a
download. A snapshot with only a major.minor version matches controllers in that series. The application preserves
usable cached XML when a connected refresh falls back to development metadata. If the project needs to save development
XML, it marks the file for retry on the next connected open, including when the download happens without a controller.

The project saves the connected controller's firmware version so derived parameters use its rules.
If a refresh fails, Methodic Configurator can use the existing XML and keeps its metadata version for the next retry.
Startup warns when fallback XML is incompatible with a connected ArduPilot 4.6 controller. Opening fails if the
refresh and fallback sources yield no usable definitions or the application cannot save the component firmware data.
Offline opens reuse cached metadata.
Bundled template metadata and component files are not updated when template editing is disabled.

## Intermediate Parameter Files

Each intermediate parameter file is a plain text file, editable with ArduPilot Methodic Configurator or any common text editor like
[Notepad++](https://notepad-plus-plus.org/), [nano](https://www.nano-editor.org/), or [VS Code](https://code.visualstudio.com/).

**File contents**:

- **Official ArduPilot documentation** (optional): Included as comments above each parameter, eliminating the need for online documentation lookups
- **Change reason**: A comment on the same line as each parameter, explaining why it was changed

Comments start with the `#` character.
Example:

```text
# Arming with Rudder enable/disable
# Allow arm/disarm by rudder input. When enabled arming can be done with right rudder, disarming with left rudder.
# 0: Disabled
# 1: ArmingOnly
# 2: ArmOrDisarm
ARMING_RUDDER,0 # We find it safer to use only a switch to arm instead of through rudder inputs
```

### Configuration Steps file

The configuration steps file is a JSON file that defines the workflow, documentation, and advanced behavior for each intermediate parameter file.
It serves as the central control mechanism for how the Methodic Configurator processes vehicle configuration steps.

#### File Structure

The configuration steps file contains two main top-level objects:

- **`steps`**: Defines configuration for each parameter file (e.g., `02_imu_temperature_calibration_setup.param`)
- **`phases`** (optional): Groups steps into logical phases for better user organization

```json
{
  "steps": {
    "NN_step_name.param": {
      // Step configuration here
    }
  },
  "phases": {
    "Phase Name": {
      "description": "Phase description",
      "start": 2
    }
  }
}
```

#### Best Practices

Follow these guidelines when creating or modifying configuration steps:

1. **Always provide meaningful explanations**: The `why` and `why_now` fields are crucial for user understanding. Be clear and specific.
2. **Keep URLs current**: External documentation links may move. Regularly verify that `blog_url` and `wiki_url` are still valid.
3. **Use derived parameters for dynamic values**: When parameter values depend on component specifications, use `derived_parameters` with expressions rather
   than forcing fixed values.
4. **Provide fallbacks**: In `derived_parameters`, use `vehicle_components.get()` and `fc_parameters.get()` with default values to prevent errors.
5. **Organize with phases**: Group related configuration steps into phases to help users understand the overall workflow.
6. **Include migration info**: When renaming steps, keep the old filename in `old_filenames` to maintain backward compatibility with existing projects.
7. **Test expressions thoroughly**: Complex expressions in derived parameters should be tested with various input values to ensure correct calculations.

#### Step Fields Reference

Each step in the configuration file can include the following fields.
Start with the **Required Fields** for every step, then add **Optional Fields** as needed for advanced features.

##### Required Fields (All steps must include these)

**`why`**: Explains the purpose and importance of this configuration step.

- **Type**: String
- **Purpose**: Helps users understand the reasoning behind this step
- **Example**:

  ```json
  "why": "The IMU drift is temperature dependent and can cause gyro and/or accel inconsistent errors"
  ```

**`why_now`**: Explains why this step needs to be performed at this specific point in the configuration sequence.

- **Type**: String
- **Purpose**: Justifies the step's position in the workflow
- **Example**:

  ```json
  "why_now": "You need to cool down the FC to perform this calibration. It is easier to do before the FC is mounted in the vehicle"
  ```

**`blog_text`**: Short text describing the step for blog/documentation references.

- **Type**: String
- **Purpose**: Provides a concise title for external documentation
- **Example**:

  ```json
  "blog_text": "IMU (Inertial Measurement Unit) temperature calibration setup"
  ```

**`blog_url`**: URL to the blog or documentation page for this step.

- **Type**: String (must start with `https://`)
- **Purpose**: Direct link to detailed external documentation
- **Example**:

  ```json
  "blog_url": "https://ardupilot.github.io/MethodicConfigurator/TUNING_GUIDE_ArduCopter#41-setup-imu-temperature-calibration"
  ```

**`wiki_text`**: Short text describing the step for wiki references.

- **Type**: String
- **Purpose**: Provides a title for ArduPilot wiki documentation
- **Example**:

  ```json
  "wiki_text": "IMU Temperature Calibration"
  ```

**`wiki_url`**: URL to the ArduPilot wiki documentation for this step.

- **Type**: String
- **Purpose**: Link to official ArduPilot documentation
- **Example**:

  ```json
  "wiki_url": "https://ardupilot.org/copter/docs/common-imutempcal.html"
  ```

**`external_tool_text`**: Name of an external tool needed for this step (can be empty string if not needed).

- **Type**: String
- **Purpose**: Identifies external tools required by the user
- **Examples**:

  ```json
  "external_tool_text": "Mission Planner"
  "external_tool_text": "autotune"
  ```

- **Example (no tool needed)**:

  ```json
  "external_tool_text": ""
  ```

**`external_tool_url`**: URL to download or access the external tool (can be empty string if not needed).

- **Type**: String
- **Purpose**: Provides access to external tools
- **Example**:

  ```json
  "external_tool_url": "https://ardupilot.org/copter/docs/configuring-hardware.html"
  ```

**`mandatory_text`**: Indicates whether the step is mandatory or optional with percentages.

- **Type**: String
- **Format**: Must match the pattern `^[0-9]{1,3}% mandatory \([0-9]{1,3}% optional\)$`
- **Purpose**: Communicates to users the importance level of this step
- **Examples**:

  ```json
  "mandatory_text": "100% mandatory (0% optional)"
  "mandatory_text": "80% mandatory (20% optional)"
  "mandatory_text": "0% mandatory (100% optional)"
  ```

##### Optional Fields

**`auto_changed_by`**: Name of the tool or process that automatically modifies these parameters.

- **Type**: String
- **Purpose**: Informs users which tool is making automatic changes
- **Examples**:

  ```json
  "auto_changed_by": "Mission Planner"
  "auto_changed_by": "FlowCal"
  "auto_changed_by": ""  // Empty if no tool auto-changes these parameters
  ```

**`autoimport_nondefault_regexp`**: Array of regular expressions to match parameters for automatic import if they have non-default values.

- **Type**: Array of strings
- **Purpose**: Parameters to include in this configuration step if their flight controller value differs from the default
- **Use case**: When a user's flight controller already has some parameters configured, this regex pattern ensures those non-default values are imported into the GUI.
- **Example**:

  ```json
  "autoimport_nondefault_regexp": [
    "BRD_HEAT_.*",
    "INS_TCAL_OPTIONS",
    "TCAL_ENABLED"
  ]
  ```

**`forced_parameters`**: Parameters that are set to fixed values without user modification.

- **Type**: Object with parameter names as keys
- **Structure**: Each parameter must have:
  - `New Value`: The value to set (number or string)
  - `Change Reason`: Explanation of why this value is forced. Supports conditional Python expressions (see below)
- **Purpose**: Enforces critical parameter values that should not be changed by users
- **Behaviour**: If the parameter does not yet exist in the `.param` file it is automatically **added** to the GUI and saved to the file, so users can review it before uploading
- **Example**:

  ```json
  "forced_parameters": {
    "INS_TCAL1_ENABLE": {
      "New Value": 2,
      "Change Reason": "Activates the temperature calibration for IMU 1 at the next start"
    },
    "LOG_DISARMED": {
      "New Value": 1,
      "Change Reason": "Gather data for offline IMU temperature calibration while the FC is disarmed"
    },
    "INS_HNTCH_MODE": {
      "New Value": "1 if vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'None' else 3",
      "Change Reason": "'Throttle-based notch filter' if vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'None' else 'ESC telemetry RPM notch filter'"
    }
  }
  ```

**`derived_parameters`**: Parameters whose values are calculated based on other data (component specifications, expressions, etc.).

- **Type**: Object with parameter names as keys
- **Structure**: Each parameter must have:
  - `if` (optional): A Python expression that must evaluate to `True` for the parameter to be applied
  - `New Value`: An expression or formula to calculate the value (as a string)
  - `Change Reason`: Explanation of the derivation. Supports conditional Python expressions (see below)
- **Purpose**: Automatically calculates parameter values based on vehicle components or complex logic
- **Behaviour**: If the parameter does not yet exist in the `.param` file it is automatically **added** to the GUI and saved to the file, so users can review it before uploading
- **Example**:

  ```json
  "derived_parameters": {
    "INS_TCAL2_ENABLE": {
      "New Value": "2",
      "Change Reason": "Activates the temperature calibration for IMU 2 at the next start"
    },
    "BRD_HEAT_TARG": {
      "New Value": "65",
      "Change Reason": "Reasonable for most places on this planet"
    },
    "BATT_CAPACITY": {
      "New Value": "vehicle_components['Battery']['Specifications']['Capacity mAh']",
      "Change Reason": "Total battery capacity specified in the component editor"
    },
    "ATC_ACCEL_P_MAX": {
      "if": "vehicle_components.get('Propellers', {}).get('Specifications', {}).get('Diameter_inches', 0) > 0",
      "New Value": "max(10000,(round(-2.613267*vehicle_components['Propellers']['Specifications']['Diameter_inches']**3+343.39216*vehicle_components['Propellers']['Specifications']['Diameter_inches']**2-15083.7121*vehicle_components['Propellers']['Specifications']['Diameter_inches']+235771, -2)))",
      "Change Reason": "Derived from vehicle component editor propeller size"
    },
    "INS_HNTCH_MODE": {
      "New Value": "1 if vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'None' else 3",
      "Change Reason": "'Throttle-based notch filter' if vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'None' else 'ESC telemetry RPM notch filter'"
    }
  }
  ```

- **New Value** expressions can access:
  - Component specifications: `vehicle_components['Battery']['Specifications']['Capacity mAh']`
  - Flight controller parameters: `fc_parameters['PARAM_NAME']` or `fc_parameters.get('PARAM_NAME', default_value)`
  - Conditional logic: `if...else` expressions
  - Mathematical functions: `max()`, `min()`, `round()`, `log()`, conditional expressions with `if...else`
- **`if` expressions** use the same variable access as `New Value` and short-circuit evaluation: the parameter is skipped entirely when the expression evaluates to `False`.
- **`Change Reason` expressions**: When the field contains a Python `if...else` conditional expression it is evaluated at runtime
  and the appropriate branch is used as the displayed reason.
  If evaluation fails the raw string is used as a fallback and a warning is logged.

**`add_parameters`**: Parameters added to the configuration file if they are not already present.

- **Type**: Object with parameter names as keys
- **Structure**: Each parameter may have:
  - `if` (optional): A Python expression; the parameter is only added when this evaluates to `True`
  - `New Value` (optional): An expression for the parameter value; if absent, the current flight controller value is used
  - `Change Reason` (optional): Explanation of why the parameter is added. Supports conditional Python expressions (see `derived_parameters` above)
- **Purpose**: Ensures certain parameters appear in the file so users can review and edit them. Does not overwrite existing parameters
- **Behaviour**: If the parameter is not yet in the `.param` file it is automatically **added** to the GUI and saved to the file after the user navigates past the step
- **Example**:

  ```json
  "add_parameters": {
    "BATT_ARM_VOLT": {
      "New Value": "vehicle_components['Battery']['Specifications']['Volt per cell max'] * vehicle_components['Battery']['Specifications']['Number of cells in series'] * 0.95",
      "Change Reason": "95% of fully charged voltage as arm threshold"
    },
    "LOG_BITMASK": {
      "Change Reason": "Copy current FC value so the user can review it"
    },
    "SCR_ENABLE": {
      "if": "fc_parameters.get('SCR_ENABLE', 0) == 0",
      "New Value": "1",
      "Change Reason": "Enable scripting only if not already enabled"
    }
  }
  ```

**`delete_parameters`**: Parameters removed from the configuration file, optionally conditioned on a Python expression.

- **Type**: Object with parameter names as keys
- **Structure**: Each parameter may have:
  - `if` (optional): A Python expression; the parameter is only deleted when this evaluates to `True`
- **Purpose**: Removes parameters that are no longer relevant for this step
- **Example**:

  ```json
  "delete_parameters": {
    "LOG_DISARMED": {},
    "INS_TCAL1_ENABLE": {
      "if": "fc_parameters.get('INS_TCAL1_ENABLE', 0) == 2"
    }
  }
  ```

**`jump_possible`** offers a shortcut to another step.

Use destination filenames as keys and confirmation messages as values.
Simple mode takes the first available shortcut automatically. In normal mode, users can decline it.

```json
{
  "jump_possible": {
    "05_board_orientation.param": "Skip the optional IMU temperature calibration?"
  }
}
```

You can also use `if`, `then` and `else` to choose between two sets of destinations.
The condition uses the same expression evaluator as parameter rules.
It can read the current `vehicle_components` and the saved values in `step_parameters[filename][parameter_name]`.
Use an empty object for a branch that offers no shortcut. If evaluation fails, the editor stays on the selected step.

This example takes users who selected a rangefinder to step 62 before continuing to step 70.

```json
{
  "jump_possible": {
    "if": "'Rangefinder' in vehicle_components and vehicle_components['Rangefinder']['FC Connection']['Protocol'] not in ['', 'None']",
    "then": {
      "62_range_finder.param": {
        "message": "Configure the rangefinder before continuing to everyday use?",
        "continue_to": "70_everyday_use.param"
      }
    },
    "else": {
      "70_everyday_use.param": "Jump to everyday use?"
    }
  }
}
```

For a shortcut with `continue_to`, both files must exist in the project.
The intermediate stop must follow the current step, and the final destination must follow that stop.
The editor ignores the shortcut if either file is missing or the order would cause a loop.
The `continue_to` destination applies only when the user takes that shortcut.
Opening step 62 directly or through a different shortcut keeps the usual sequence.
The supplied ArduCopter configuration also checks step 62 for enabled sensors in older projects
that have no Rangefinder component.

**`old_filenames`**: List of previous filenames for this step (for migration purposes).

- **Type**: Array of strings
- **Purpose**: Tracks filename changes across versions for backward compatibility
- **Example**:

  ```json
  "old_filenames": ["04_board_orientation.param"]
  ```

**`rename_connection`**: Expression to dynamically rename a connection based on component data.

- **Type**: String
- **Purpose**: Updates connection names based on selected components
- **Example**:

  ```json
  "rename_connection": "vehicle_components['RC Receiver']['FC Connection']['Type']"
  ```

**`download_file`**: Downloads one or more files from the internet to the local vehicle project directory.

- **Type**: Object (legacy single-file format) or non-empty array of objects (recommended)
- **Required properties**:
  - `source_url`: URL to download from (must start with `https://`)
  - `dest_local`: Local filename to save as
- **Purpose**: Automatically fetches scripts or resources needed for this step
- **Example**:

  ```json
  "download_file": [{
    "source_url": "https://raw.githubusercontent.com/ArduPilot/ardupilot/Copter-4.5/libraries/AP_Scripting/applets/VTOL-quicktune.lua",
    "dest_local": "VTOL-quicktune.lua"
  }]
  ```

**`upload_file`**: Uploads one or more files from the vehicle project directory to the flight controller.

- **Type**: Object (legacy single-file format) or non-empty array of objects (recommended)
- **Required properties**:
  - `source_local`: Local filename to upload
  - `dest_on_fc`: Destination path on flight controller (must start with `/APM/`)
- **Purpose**: Sends scripts or configuration files to the flight controller
- **Example**:

  ```json
  "upload_file": [{
    "source_local": "VTOL-quicktune.lua",
    "dest_on_fc": "/APM/Scripts/VTOL-quicktune.lua"
  }]
  ```

Both transfer fields support legacy objects and arrays, including a mixture of formats in the same configuration file.
For example, these legacy entries are equivalent to the single-element arrays above:

```json
{
  "download_file": {
    "source_url": "https://raw.githubusercontent.com/ArduPilot/ardupilot/Copter-4.5/libraries/AP_Scripting/applets/VTOL-quicktune.lua",
    "dest_local": "VTOL-quicktune.lua"
  },
  "upload_file": {
    "source_local": "VTOL-quicktune.lua",
    "dest_on_fc": "/APM/Scripts/VTOL-quicktune.lua"
  }
}
```

When loading JSON, the application replaces each legacy object in the loaded dictionary with a single-element array.
Existing arrays retain their entries and order; the JSON file on disk is unchanged.
The rest of the application therefore always processes transfer lists.
Use arrays to configure multiple files; omit a transfer field when no transfers are needed.
Empty arrays and malformed entries are rejected by schema validation.

**`plugin`**: Loads a specialized plugin window for this step.

- **Type**: Object
- **Required properties**:
  - `name`: Plugin name (`"motor_test"` or `"battery_monitor"`)
  - `placement`: Where to display (`"left"` or `"top"`)
- **Purpose**: Provides specialized UI components for complex configuration tasks
- **Examples**:

  ```json
  "plugin": {
    "name": "motor_test",
    "placement": "left"
  }
  ```

  ```json
  "plugin": {
    "name": "battery_monitor",
    "placement": "left"
  }
  ```

Conditional plugins may add an `if` expression, evaluated by the existing safe expression evaluator.
The condition follows the plugin registration even if the step file is renamed.
For plugin conditions only, the evaluator refreshes these values on each request:

- `fc_parameters`: a copy of current live FC values, including an empty dictionary when unavailable.
  These values are never replaced with saved project values; after disconnect they may be stale.
- `is_fc_link_connected`: whether a controller transport exists, independently of parameter download.
- `saved_parameters`: numeric values from `compound_params(skip_default=True)`, excluding `00_default.param`.
  Existing file ordering and override precedence are retained. This is a fresh value dictionary, not mutable `Par` objects.

For example, a servo-output assistant shown only on QuadPlanes can explicitly select the live source whenever a link exists:

```json
"plugin": {
  "name": "servo_out",
  "placement": "left",
  "if": "fc_parameters.get('Q_ENABLE', 0) != 0 if is_fc_link_connected else saved_parameters.get('Q_ENABLE', 0) != 0"
}
```

An empty connected parameter download does not select the saved source. Offline projects use only explicitly
saved settings; frame labels and default-only values do not establish enablement. These contexts are local to
plugin evaluation and do not alter forced or derived parameter evaluation. Unconditional plugins return
without building this context or compounding parameters. Plugin evaluation performs no FC writes.

**`instructions_popup`**: Displays a popup message when the user enters this step.

- **Type**: Object
- **Required properties**:
  - `type`: Dialog type (`"info"` or `"warning"`)
  - `msg`: The message to display
- **Purpose**: Provides important instructions or warnings to users
- **Examples**:

  ```json
  "instructions_popup": {
    "type": "info",
    "msg": "This step is optional, only perform it if your vehicle is tiny, huge, or its motor outputs oscillate"
  }
  ```

  ```json
  "instructions_popup": {
    "type": "warning",
    "msg": "Propeller size has a big influence on the vehicle dynamics. Ensure you have specified the correct propeller diameter in the component editor."
  }
  ```

#### Phases (Optional)

Phases group related steps into logical sections of the configuration workflow.

**Phase fields**:

- `description`: Required. Describes the purpose of this phase
- `optional`: Optional boolean. Whether the entire phase is optional
- `start`: Optional integer. The starting step number of this phase

**Example**:

```json
"phases": {
  "IMU temperature calibration": {
    "description": "Temperature calibration for accurate sensor readings",
    "start": 2
  },
  "Basic mandatory configuration": {
    "description": "Core vehicle configuration required for safe operation",
    "start": 4
  },
  "Optical flow calibration": {
    "description": "Optional advanced positioning",
    "optional": true,
    "start": 50
  }
}
```

#### Complete Examples

The vehicle-specific default configuration steps files can be used as example/inspiration:

- [configuration_steps_ArduCopter.json](https://github.com/ArduPilot/MethodicConfigurator/blob/master/ardupilot_methodic_configurator/configuration_steps_ArduCopter.json)
- [configuration_steps_ArduPlane.json](https://github.com/ArduPilot/MethodicConfigurator/blob/master/ardupilot_methodic_configurator/configuration_steps_ArduPlane.json)
- [configuration_steps_Heli.json](https://github.com/ArduPilot/MethodicConfigurator/blob/master/ardupilot_methodic_configurator/configuration_steps_Heli.json)
- [configuration_steps_Rover.json](https://github.com/ArduPilot/MethodicConfigurator/blob/master/ardupilot_methodic_configurator/configuration_steps_Rover.json)

## Vehicle Components File

The vehicle components file (`vehicle_components.json`) is a JSON file located in the vehicle-specific directory that stores comprehensive information
about all vehicle components and their configurations.
It serves as the central data source for component specifications, connections, and firmware versions used by the Methodic Configurator.

### Purpose and Use Cases

The vehicle components file is used to:

- **Store component specifications**: Motor poles, propeller sizes, battery capacity, voltage thresholds, etc.
- **Track component connectivity**: How components connect to the flight controller (UART, I2C, SPI, etc.)
- **Maintain component metadata**: Manufacturer, model, firmware versions, URLs, and notes
- **Enable dynamic parameter derivation**: Configuration steps can automatically calculate parameter values based on component specifications
- **Provide component validation**: Validate that components are compatible with the flight controller and configured correctly
- **Preserve vehicle configuration history**: Keep track of all components used in the vehicle throughout its lifecycle

### File Structure and Schema

The vehicle components file follows a strict JSON schema defined in `vehicle_components_schema.json`.
It contains the following top-level properties:

```json
{
  "Format version": 1,
  "Program version": "x.x.x",
  "Configuration template": "Template Name",
  "Components": {
    "Flight Controller": { /* flight controller details */ },
    "Frame": { /* frame details */ },
    "Battery Monitor": { /* battery monitor details */ },
    "Battery": { /* battery details */ },
    "ESC": { /* ESC details */ },
    "Motors": { /* motor details */ },
    "Propellers": { /* propeller details */ },
    "RC Receiver": { /* RC receiver details */ },
    "RC Transmitter": { /* RC transmitter details */ },
    "Telemetry": { /* telemetry module details */ },
    "GNSS Receiver": { /* GNSS receiver details */ }
  }
}
```

### Component Properties

Each component can include the following properties:

#### Product Information

- **Manufacturer**: Company or brand name
- **Model**: Specific model number or name
- **URL**: Link to product page or datasheet
- **Version**: Hardware revision

#### Firmware Information (where applicable)

- **Type**: Firmware type (e.g., "ArduPilot", "BLHeli_32")
- **Version**: Firmware version number

#### Flight Controller Connection (for physically connected components)

- **Type**: Connection type (e.g., "UART1", "I2C1", "SPI", "CAN", "Analog")
- **Protocol**: Communication protocol (e.g., "MAVLink", "SBUS", "PPM", "CRSF")

#### Component-Specific Specifications

Each component type may have specialized specifications:

**Battery**:

- Chemistry (LiPo, Li-Ion, LiFe)
- Cell count (e.g., 4S means 4 cells in series)
- Capacity (mAh)
- Voltage thresholds (max per cell, arm threshold, low warning, critical, minimum)

**Motors**:

- Pole count (affects RPM calculations)

**Propellers**:

- Diameter (in inches, affects PID tuning calculations)

**Frame**:

- Minimum take-off weight (kg)
- Maximum take-off weight (kg)
- Frame class (Quad, Hexa, Octa, Plane, Rover, etc.)

#### Notes and Metadata

- **Notes**: Optional free-text field for additional information about the component

### Editing the Vehicle Components File

The vehicle components file can be edited in several ways:

#### 1. Using the GUI Component Editor

The recommended way for most users:

1. Open the ArduPilot Methodic Configurator
2. Load or create a vehicle configuration
3. Use the **Component Editor** window to view and modify all component information
4. Changes are saved to the vehicle's `vehicle_components.json` file

#### 2. Manual JSON Editing

For advanced users who want to edit directly:

1. Locate the vehicle-specific `vehicle_components.json` file
2. Edit with any JSON-compatible text editor ([VS Code](https://code.visualstudio.com/), [Notepad++](https://notepad-plus-plus.org/), [nano](https://www.nano-editor.org/))
3. Ensure the JSON remains valid
4. Validate against the schema before using in the application

### Deriving Parameters from Components

One of the key features of the vehicle components file is the ability to derive flight controller parameters automatically based on component specifications.
In the `configuration_steps_*.json` file, you can reference component data:

```json
"derived_parameters": {
  "BATT_CAPACITY": {
    "New Value": "vehicle_components['Battery']['Specifications']['Capacity mAh']",
    "Change Reason": "Total battery capacity from component editor"
  },
  "ATC_ACCEL_P_MAX": {
    "New Value": "max(10000,(round(-2.613267*vehicle_components['Propellers']['Specifications']['Diameter_inches']**3+343.39216*vehicle_components['Propellers']['Specifications']['Diameter_inches']**2-15083.7121*vehicle_components['Propellers']['Specifications']['Diameter_inches']+235771, -2)))",
    "Change Reason": "Derived from propeller size specifications"
  }
}
```

### Validation and Compatibility Checks

The application validates the vehicle components file to ensure:

- All required components are present (Flight Controller, Frame, Battery, ESC, Motors)
- Component connections are valid for the selected flight controller
- Battery specifications are within safe limits
- Component specifications are logically consistent

If validation errors are found, the application displays clear error messages indicating which components or properties need correction.

## Vehicle Image File

The vehicle image file (`vehicle.jpg`) is an optional photograph or diagram stored in the vehicle-specific directory that provides
a visual reference of the vehicle during configuration.

### File Format and Location

- **Format**: JPEG image file (`.jpg` extension)
- **Location**: Vehicle-specific directory (same level as `vehicle_components.json`, `.param` files, and configuration steps)

### Guidelines for Vehicle Images

When creating or providing a vehicle image:

- **Clarity**: Clear, well-lit photograph without shadows obscuring details
- **Size**: Reasonable file size (typically 200-500 KB) for responsive GUI performance
- **Subject**: Include the complete vehicle or key components being configured
- **Angle**: Position that best shows the vehicle's physical layout and component locations

### Creating or Updating the Vehicle Image

1. **Take a photograph**: Use a camera or smartphone to capture the vehicle
2. **Process the image**: Crop to show the vehicle clearly, adjust lighting if needed
3. **Convert to JPEG** (if not already): Use image editing software to save as `.jpg` format with at most 400x400 pixels
4. **Place in vehicle directory**: Copy to the same directory as `vehicle_components.json`
5. **Name consistently**: Ensure the filename is exactly `vehicle.jpg` for the application to locate it automatically

### Image Not Found Handling

If `vehicle.jpg` is missing:

- The application displays a placeholder or blank area where the image would appear
- Configuration functionality is not affected
- Users can add the image later by copying it to the vehicle directory
