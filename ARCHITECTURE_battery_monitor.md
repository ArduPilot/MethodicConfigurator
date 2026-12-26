# Battery Monitor Plugin Architecture

## Overview

The Battery Monitor plugin displays real-time voltage and current for each enabled battery monitor,
with color-coded status indication (green=safe, red=critical, gray=disabled/unavailable).
It also calibrates the voltage multiplier of analog monitors from a multimeter reading.
It reuses existing flight controller backend methods and follows the Model-View separation pattern.

**Key Features:**

- 500ms periodic display updates for up to 16 battery monitors
- Integrated at the battery monitor configuration step of every vehicle type
- Real-time monitoring with color-coded status display
- Numbered, scrollable battery rows with independent voltage and current readings
- Voltage calibration that stages a new `*_VOLT_MULT` value in the parameter table

## Architecture

### Component Layers

```text
┌─────────────────────────────────────────────────────────┐
│ GUI Layer (frontend_tkinter_battery_monitor.py)        │
│ - UI layout, periodic updates, color-coded display     │
│ - Scrollable, numbered rows for enabled batteries      │
└──────────────────┬──────────────────────────────────────┘
                   │
┌──────────────────▼──────────────────────────────────────┐
│ Data Model (data_model_battery_monitor.py)             │
│ - Business logic, status determination, data retrieval │
│ - Per-battery voltage thresholds and stream recovery   │
└──────────────────┬──────────────────────────────────────┘
                   │
┌──────────────────▼──────────────────────────────────────┐
│ Backend (backend_flightcontroller.py)                  │
│ - MAVLink telemetry (existing, reused methods)         │
│ - Per-ID telemetry cache and unavailable-field decoding│
└─────────────────────────────────────────────────────────┘
```

### Data Model (`data_model_battery_monitor.py`)

**Responsibilities:** Per-battery status determination, data retrieval coordination, backend abstraction

**Key Methods:**

- `get_enabled_battery_ids()` - Return enabled zero-based MAVLink battery IDs from the monitor parameters
- `is_battery_monitoring_enabled()` - Check whether any battery monitor is enabled
- `get_battery_statuses()` - Return a dictionary of battery IDs to (voltage, current) tuples, or None
- `get_voltage_thresholds(battery_id)` - Return the battery's minimum and maximum safe voltage
- `get_voltage_status(battery_id, voltage)` - Return translated "safe"/"critical"/"disabled"/"unavailable"
- `get_battery_status_color(battery_id, voltage)` - Map status to "green"/"red"/"gray"
- `get_voltage_calibration_unavailable_reason(battery_id)` - Explain why calibration does not apply, or return ""
- `propose_voltage_multiplier(battery_id, measured_voltage)` - Return a `VoltageCalibrationProposal`
- `apply_voltage_calibration(proposal)` - Stage the new multiplier and change reason in the current step's table
- `get_voltage_multiplier_parameter_name(battery_id)` - Return `BATT_VOLT_MULT` or `BATTn_VOLT_MULT` for a battery
- `get_table_value_text(parameter_name)` - Return the value the current step's table holds, for result messages
- `table_value_matches_flight_controller(parameter_name)` - Return True if the table's value is within tolerance of
  the FC's, so the result can say there is nothing to upload

The module-level `calculate_voltage_multiplier(current, reported, measured)` holds the arithmetic and its input guards.

**Voltage Thresholds:**

- Battery 1 uses the backend's `BATT_ARM_VOLT` and motor voltage limits
- Other batteries use their own arming voltage parameter, such as `BATT2_ARM_VOLT`, with no upper limit
- Missing or invalid thresholds produce an unavailable status

### GUI Layer (`frontend_tkinter_battery_monitor.py`)

**Responsibilities:** UI layout, periodic updates, visual presentation

**Key Features:**

- One numbered row per enabled monitor, with large, bold values and voltage color-coding
- `ScrollFrame` keeps all battery rows accessible in a small window
- Informational text explaining status indicators
- 500ms periodic refresh via tkinter `after()`
- `on_activate()`/`on_deactivate()` for plugin lifecycle; `on_deactivate()` also disables calibration while another tool
  owns the connection
- Add and remove rows when monitor parameters change
- Show N/A independently for missing or expired readings; show Disabled when all monitors are disabled
- *Voltage calibration* box: battery selector, measured-voltage entry, calculate button, reason and result text

## Data Flow

### Monitoring Flow

1. **Timer fires** (500ms) → `_periodic_update()` called
2. **Check connection** → Model verifies FC connection status
3. **Retrieve data** → Model gets battery voltage/current keyed by battery ID from backend
4. **Determine status** → Model evaluates each voltage against that battery's thresholds
5. **Update display** → GUI formats each row's values, applies color-coding, updates labels
6. **Schedule next** → Timer scheduled for next update

### Telemetry Stream and Cache

- ArduPilot sends one battery ID per BATTERY_STATUS stream interval, cycling through enabled monitors
- The model requests an interval of `500000 / enabled_monitor_count` microseconds,
  rounded down, so a complete cycle fits within the 500ms display interval
- A change in monitor count triggers a new stream request
- The model retries stream requests until readings arrive and recovers after telemetry loss
- The commands manager drains queued BATTERY_STATUS messages and caches the latest reading for each ID;
  packets from another system or component on the link are ignored
- Each reading expires independently after three seconds; disabled IDs and readings from an old connection are removed
- Cell voltage sentinels are decoded before summing; a valid pack total of 65535 mV remains valid

### Parameter Changes

Users upload battery parameter changes through the parameter editor's existing upload controls.
The plugin observes the resulting flight controller parameter values during subsequent refreshes.

### Voltage Calibration Flow

ArduPilot's analog monitors report `(pin_voltage - VLT_OFFSET) * VOLT_MULT`
([AP_BattMonitor_Analog.cpp](https://github.com/ArduPilot/ardupilot/blob/e4bb1f3fbd0e2d3432ed254c6b89f1a72666f64d/libraries/AP_BattMonitor/AP_BattMonitor_Analog.cpp#L160),
[AP_BattMonitor_AD7091R5.cpp](https://github.com/ArduPilot/ardupilot/blob/e4bb1f3fbd0e2d3432ed254c6b89f1a72666f64d/libraries/AP_BattMonitor/AP_BattMonitor_AD7091R5.cpp#L167)),
so the reported voltage is proportional to the multiplier and `new = old * measured / reported`.
This is the same calculation as Mission Planner's power module calibration.
`AMP_PERVLT` is the current scale and is not changed by this tool.

1. **Availability** → Calibration is enabled only when all of these hold. Otherwise the reason is shown and the controls
   are disabled.
   - The FC is connected and the plugin is not paused for another tool, such as the FC file browser, that owns the link.
   - The selected battery's `*_MONITOR` has a voltage multiplier: 3, 4, 25 (analog) or 28 (AD7091R5).
     Type 31 (analog current only) measures no voltage.
   - The FC has its `*_VOLT_MULT`, its value is above zero (at zero the FC reports no voltage, the AD7091R5 default),
     and that parameter is an editable row of the current step.
   - Bit 6 of `*_OPTIONS` is clear; with it set, `BATTERY_STATUS` carries a resistance-compensated voltage.
   - Bit 8 of `*_OPTIONS` is clear; with it set, the battery is for internal use only and no `BATTERY_STATUS` is sent.
   - `*_MONITOR`, `*_I2C_BUS`, `*_VOLT_PIN` and `*_VLT_OFFSET`, when in the table, match the FC, because the reading
     comes from the FC's sensor settings. All but `*_I2C_BUS` must also have an FC value; the AD7091R5 uses a fixed bus
     and has no I2C bus parameter.
   - No voltage parameter changed on the FC in the last three seconds. The backend keeps readings for up to three seconds,
     so a reading scaled with the multiplier from before an upload is never paired with the uploaded one.
     Each check records the voltage parameters of every enabled battery before any other test, so the change is noticed
     for a battery selected for the first time after an upload and after bit 6 of `*_OPTIONS` is cleared.
     This state is kept per flight controller, not per model, so reloading the step does not forget a recent change.
     Values within tolerance count as unchanged, so the exact float32 a live read stores does not start another wait.
     The first look at a battery also waits, because a change made just before it cannot be told apart.
     The message only says it is waiting for a reading, since on a first look nothing is known to have changed.
2. **Input** → The user selects a battery and enters the multimeter voltage; a decimal comma is accepted.
   Non-numeric input shows guidance with an example value. Changing the battery clears the entered voltage.
3. **Proposal** → The model reads the battery's latest reported voltage and reads `*_MONITOR`, `*_I2C_BUS`,
   `*_VOLT_PIN`, `*_VLT_OFFSET`, `*_VOLT_MULT` (those the FC has) and `*_OPTIONS` (always, since a missing value would
   hide bits 6 and 8) with `fetch_param()`, because they produced that reading, and calculates the new value rounded to
   four decimals. The read replaces the downloaded values, which are stale when the readback after an upload failed: if
   the FC does not answer or the link fails, calibration is refused. Every value read updates the cache and the table
   row's FC value, and is compared with the value cached before the read, since `fetch_param()` writes the cache. If a
   value was missing from the download or differs from it by more than the tolerance, the table is refreshed so a row
   that now differs shows with "only changed" on, and calibration waits three seconds for a reading taken with it. The
   "changed" message shows both values with six decimals, so a difference the voltage format would hide shows. After the
   reads the sensor rows are checked again: a value within tolerance of the download can still make a row differ from
   the FC, and then calibration is refused the same way. A read that fails after an earlier one changed a row refreshes
   the table too, and so does any refused calculation or a declined confirmation, because the live reads may have
   changed a row before. A refused calculation also clears the previous result, which may no longer match the table. The
   refresh keeps the step open even if no row differs any more. It refuses missing telemetry, a reported voltage below 1
   V, a non-positive measurement, a non-positive multiplier, a result that rounds to zero and one too large for a
   float32 parameter. Before refusing missing telemetry it reads `*_OPTIONS` from the FC, so a bit 8 the download missed
   is named as the reason instead of asking the user to wait. The backend only uses `BATTERY_STATUS` sent by the
   selected flight controller.
4. **Confirmation** → A dialog shows the readings and the `old → new` value. It uses a warning icon and lists warnings
   when the ratio changes by more than 20%, the result is outside the parameter's documented range, the table holds an
   unsaved value that differs from the FC and that the result would replace, or the table stages `*_OPTIONS` bit 6 or 8,
   which would stop the new multiplier from being checked after the upload.
5. **Staging** → On confirmation the value and a change reason go into the table's new value (out-of-range values are
   accepted because the user confirmed them) and the table is refreshed, keeping the step open even if no row differs
   any more, so the result stays visible. The change reason records both voltages with millivolt resolution. Notes in
   front of it are kept: those the user typed but has not saved, and those saved in the file with an earlier
   calibration. A saved reason that no calibration wrote is replaced. Only the text generated by an earlier calibration
   is removed: the exact text generated last time for that parameter on this flight controller, the generated text in
   the change reason saved in the file (read on its own, so it ends where the generated text ends), or else text
   matching the generated pattern. Every number in the generated text is followed by words ("…with 10.1 as
   multiplier."), so digits typed straight after it, even a note such as "2.5 V reference", are not read as part of a
   number. It is recognised in English and in every shipped translation, with each translated prefix paired with each
   translated details text, so a project saved with any UI language keeps its notes in another, even after a catalogue
   later translates more of the text. The translations come from `translations_in_every_language()` in
   `internationalization.py`, so the data model reads no files. Recalibrating never stacks calibration entries or drops
   the user's notes. If the value is within the parameter's tolerance, the table keeps its value and the result names
   it. Nothing is written to the FC; the user uploads it (ticking the row's upload box first in Normal mode; Simple mode
   hides that column and uploads every row) through the normal "Upload selected params to FC" flow and checks the
   reading again. If the table's value is within tolerance of the FC, the result says there is nothing to upload; if it
   still differs, for example when a repeated calibration keeps a value staged earlier but never uploaded, the result
   reminds the user to upload it.

## Integration

- **Configuration Step:** `09_battery_monitor.param` (ArduCopter, ArduPlane), `12_battery_monitor.param` (Rover),
  `16_battery_monitor.param` (Heli). Each step adds `BATT_VOLT_MULT` for analog and AD7091R5 monitors, and no step
  deletes it for them.
- **Plugin Registration:** `@plugin_factory(PLUGIN_BATTERY_MONITOR)` decorator
- **Backend Facade:** Uses `FlightController.get_battery_statuses()` to access the commands manager's per-ID cache
- **Parameter Editor Integration:** Shares the flight controller's uploaded parameter values; the model receives the
  `ParameterEditor` from `PluginModelContext` to stage calibrated values in `current_step_parameters`
- **Motor Test Integration:** Motor testing selects ID 0 and uses battery 1's thresholds;
  when `BATT_MONITOR` is disabled, the existing voltage verification warning permits testing

## Testing

BDD pytest tests cover complete user workflows:

- **Monitoring:** Status determination, threshold validation, error handling, UI updates
- **Multiple Batteries:** Independent readings, secondary-only monitoring, unavailable fields, round-robin streams
- **Integration:** Plugin lifecycle, data model + frontend interaction, row changes, scrolling
- **Voltage calibration:** Calculation, guards, availability per monitor type, staging and the confirmation dialog

Test files:

- `tests/plugins/bdd_battery_monitor.py` - End-to-end user scenarios
- `tests/plugins/acceptance_battery_monitor.py` - Data model + frontend integration
- `tests/plugins/unit_data_model_battery_monitor.py` - Data model and stream timing tests
- `tests/plugins/unit_data_model_battery_voltage_calibration.py` - Calibration guards and proposals
- `tests/plugins/unit_data_model_battery_voltage_change_reason.py` - Staging in the table and the change reason
- `tests/plugins/unit_data_model_battery_voltage_multiplier.py` - Multiplier arithmetic and voltage formatting
- `tests/plugins/unit_battery_monitor_plugin_wiring.py` - Plugin wiring and the step files' `BATT_VOLT_MULT` rules
- `tests/plugins/unit_frontend_tkinter_battery_voltage_calibration.py` - Calibration controls and dialogs
- `tests/test_backend_flightcontroller_commands.py` - MAVLink decoding, source filtering and per-battery cache tests
- `tests/plugins/test_data_model_motor_test.py` - Primary-battery safety checks, including translated status strings

## Design Decisions

- **500ms display interval:** Balances responsiveness with system load
- **Monitor-aware stream interval:** Keeps all rows current while preserving the three-second stale-reading limit
- **Color-coded display:** Immediate visual feedback (green/red/gray)
- **Backend reuse:** No telemetry logic duplication, proven implementation
- **Battery monitor step placement:** Contextually relevant during battery configuration
- **Shared parameter uploads:** The parameter editor manages uploads while the plugin displays their telemetry results
- **Calibration stages, never uploads:** The new multiplier is reviewed in the table and uploaded by the user, like any other edit
- **FC value as the base:** The reported voltage was computed with the FC's multiplier, not the table's unsaved value
- **Voltage only:** Current calibration needs a known load or charged-capacity measurement; the tuning guides describe it
