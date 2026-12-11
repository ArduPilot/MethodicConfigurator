# Implementation plan: MCP control interface for ArduPilot Methodic Configurator (AMC)

Status: plan for hand-off to an implementing agent. Repository: `ardupilot/MethodicConfigurator`.
Read `.github/copilot-instructions.md`, `CONTRIBUTING.md`, `COMPLIANCE.md` and `ARCHITECTURE.md` first and follow them
(file headers, BDD pytest style, `_()` for GUI strings, DCO sign-off, Conventional Commits, PyInstaller specs, REUSE).
Use the project skills: `update-software-dependencies` (new dependency), `pytest-testing`, `sitl-testing`,
`update-gui-translations` (new GUI strings), `architecture-validation` (new ARCHITECTURE doc).

---

## 1. Goal and scope

Let an LLM client (VS Code Copilot, Claude Desktop, etc.) observe and drive the **running AMC GUI session** through the
Model Context Protocol, while the human stays in control in the AMC window.

### In scope (requested features)

1. Explain the current configuration step: step file name, the step's documentation from `configuration_steps_*.json`
   (why, why_now, blog/wiki/external-tool text+URL, mandatory level, component, plugin, instructions popup,
   forced/derived/add/delete rules), and the documentation of every parameter in the step.
2. Change parameter **new values** in the current step.
3. Add parameters to the current step.
4. Delete parameters from the current step.
5. Read FC parameter values: those of the current step and any other parameter the LLM requests
   (cached values and, optionally, live re-read from the FC).
6. Read/write change reasons.
7. Read/change upload flags (the "Upload" checkbox column).
8. Read/change manual-override flags (forced/derived parameters).
9. Control the MAVFTP file browser functionality (list, download, upload, mkdir, delete, rename, last log, verify).
10. Run the internal `.bin` log analyser on a local path and return availability and analysis results.

Added by the maintainer (§5.8):

 1. Step navigation (next / previous / jump to step).
 2. Project overview (all steps, phases, progress, differences to FC).
 3. Vehicle components read, and write with confirmation.
 4. Parameter provenance (which steps set a parameter, history from `tuning_report.csv`).
 5. Validation of the current step.

### Explicitly out of scope for this plan (can be added later)

- Uploading parameters to the FC, saving the step file directly, FC reboot/reset, calibrations,
  motor test, firmware upload, component editor editing. The LLM prepares changes; the **human presses Upload**.
- Headless operation without the GUI.

### Non-functional requirements

- Disabled by default; opt-in via command-line flag or program setting.
- Listens only on loopback (`127.0.0.1`), requires a per-installation bearer token, validates `Host`/`Origin`.
- The GUI never freezes because of MCP; all Tk/model mutations happen on the Tk thread.
- The GUI always reflects MCP changes immediately (table repopulated, step docs unchanged).
- Every mutating MCP call is logged (INFO) and is visible to the user (status line / activity indicator).
- Destructive or risky actions require confirmation **in the AMC GUI** (not via MCP elicitation; see §3.6).
- Works in the PyInstaller-frozen Windows/Linux/macOS builds.

---

## 2. Relevant existing code (verified)

| Concern | Where | Notes |
| --- | --- | --- |
| App startup / main loop | `ardupilot_methodic_configurator/__main__.py` `main()`, `parameter_editor_and_uploader()` (≈ l.777) | `ParameterEditor` + `ParameterEditorWindow` are **re-created** in a `while True` loop after every component-editor visit. MCP must re-bind to the newest window. |
| Argument parsing | `__main__.create_argument_parser()` | Each module contributes `add_argparse_arguments(parser)`. |
| Data model of the editor | `data_model_parameter_editor.py` `ParameterEditor` | `current_file`, `current_step_parameters: dict[str, ArduPilotParameter]`, `update_parameter_value()`, `update_parameter_object()`, `add_parameter_to_current_file()`, `add_parameters_to_current_file()`, `MAX_BULK_ADD_SUGGESTIONS = 15`, `delete_parameter_from_current_file()`, `get_possible_add_param_names()`, `get_different_parameters()`, `fc_parameters`, `is_fc_connected`, `is_fc_link_connected`, `is_mavftp_supported`, `get_documentation_text_and_url(key, filename)`, `get_why_why_now_tooltip()`, `parse_mandatory_level_percentage()`, `is_configuration_step_optional()`, `get_plugin()`, `get_instructions_popup()`, `get_current_component()`, `configuration_phases()`, `parameter_files()`, `get_parameter_choices()`, MAVFTP delegates (`get_remote_files`, `download_remote_file`, `upload_file_to_fc`, `make_remote_directory`, `delete_remote_path`, `rename_remote_path`, `download_last_flight_log`, `verify_remote_file`), `get_log_analysis_context_inputs()` → `LogAnalysisInputs`. Errors: `InvalidParameterNameError`, `OperationNotPossibleError`, `ParameterValueUpdateStatus` (UPDATED/UNCHANGED/ERROR/CONFIRM_OUT_OF_RANGE). |
| Parameter domain object | `data_model_ardupilot_parameter.py` `ArduPilotParameter` | Properties: `name, is_calibration, is_readonly, is_bitmask, is_forced, is_derived, is_multiple_choice, is_manual_override, is_editable, has_fc_value, is_different_from_fc, is_dirty, choices_dict, bitmask_dict, min_value, max_value, fc_value_as_string, value_as_string, unit, change_reason, change_reason_for_file, tooltip_*`; methods `get_new_value(), set_new_value(value:str, ignore_out_of_range)`, `set_change_reason(str)->bool` (returns False for forced/derived without override), `set_manual_override(bool)`, `has_unknown_bits_set`, `fc_value_is_above_limit` etc. Use `change_reason` (editable) — never write `change_reason_for_file` (persistence form with `@manual_override`). Use `get_new_value()`, there is no `.new_value`. |
| Parameter metadata | `backend_filesystem.py` `LocalFilesystem.doc_dict[name]` (processed in `_process_parameter_fields` ≈ l.466) | Keys: `humanName`, `documentation` (list of str), `fields` (raw), `unit`, `unit_tooltip`, `min`, `max`, `Calibration`, `ReadOnly`, `RebootRequired`, `Bitmask` (int→str), `values` (str→str) / `Values` (numeric→str). `param_default_dict` holds defaults. Note: `values` may be suggested presets, not a strict enum. |
| Step definition | `LocalFilesystem.configuration_steps[filename]`, JSON files `configuration_steps_{ArduCopter,ArduPlane,Heli,Rover}.json`, schema `configuration_steps_schema.json` | Keys seen: `why, why_now, blog_text, blog_url, wiki_text, wiki_url, external_tool_text, external_tool_url, mandatory_text, old_filenames, auto_changed_by, autoimport_nondefault_regexp, forced_parameters, derived_parameters, add_parameters, delete_parameters, plugin, component, instructions_popup, rename_connection, jump_possible, related_bin_messages, download_file, upload_file`. Phases in `configuration_phases()`. |
| Window / orchestration | `frontend_tkinter_parameter_editor.py` `ParameterEditorWindow` | `navigation_lock` (`frontend_tkinter_navigation_lock.NavigationLock`, `.locked`), `repopulate_parameter_table()`, `write_changes_to_intermediate_parameter_file()`, `_pause_plugin_receiver()` (returns resume callable), `@_with_fc_operation` decorator, `_upload_params`, `on_download_bin_logs_click` (file browser), `_analyse_log_file` (log analysis flow incl. mismatch handling with `ui.load_apm_doc`), `ui` = `ParameterEditorUiServices` (`ask_yesno`, `show_error`, `extract_log_data`, `analyze_log_data`, `load_apm_doc`, ...). |
| Table / upload flags | `frontend_tkinter_parameter_editor_table.py` | **Upload selection exists only in Tk state**: `upload_checkbutton_var: dict[str, tk.BooleanVar]`, `_upload_selection_defaults`, `_bulk_upload_selected`, initial value rule in `_create_upload_checkbutton()` (≈ l.1091: selectable = not readonly; default = fc_connected and (is_different_from_fc or not has_fc_value)), `get_upload_selected_params(gui_complexity)` (≈ l.1447; in "simple" GUI all params are uploaded), `_should_show_upload_column()`. Manual override checkbox `_create_manual_override_widget()` calls `param.set_manual_override()` then `repopulate_parameter_table()` keeping scroll position. Value entry commits on `<Return>`/`<FocusOut>` (≈ l.850–915). |
| Tk-thread marshalling | `frontend_tkinter_progress_window.py` `TkThreadCallbacks` | Queue + `Future` pattern; worker threads must never call Tk. Reuse the pattern. |
| File browser | `frontend_tkinter_file_browser.py`, `frontend_tkinter_file_browser_operations.py` (Tk-independent path/conflict checks, transfer plans), `backend_flightcontroller_files.py` (`_mavftp_lock` serializes MAVFTP), `data_model_transfer_progress.py` (`TransferProgress`), `ARCHITECTURE_file_browser.md` (path boundary rules §"Path and filesystem boundaries"). | Remote entries: `FlightControllerLogFile(name, remote_path, size_bytes, is_directory, modified_at)`. |
| FC parameter read | `backend_flightcontroller.py` `FlightController.fetch_param(name, timeout=5) -> float \| None`, `fc_parameters` cache, `download_params()` | Live reads use the MAVLink link → pause plugin receiver, run off the Tk thread. |
| Log analysis | `log_analysis/backend_log_analysis.py` `analyze_log_file()`, `analyze_log_data()`; `backend_bin_log.extract_log(path, progress_callback)`; `log_analysis/data_model_log_analysis.py` `LogSummary`, `validate_log_matches_vehicle()`; result classes in `data_model_log_availability.py` (`LogAvailabilityState`, `AvailabilityIssue`, `LogAvailabilityResult`, `MessageValidation`, `StepValidationResult`, `PMStatus`), `data_model_log_analysis_result.py` (`LogAnalysis`, `LogAnalysisResult`); `log_analysis/log_analysis_report_schema.json` (top-level: `schema_version, flight, vehicle_components, data_availability, analysis`) | **No Python serializer exists yet** (`report = None` in `_analyse_log_file`). Hardware report: `data_model_vehicle_overview*.py`. Test fixture: `tests/fixtures/backend_log_80k.bin`. |
| Plugins | `plugins/plugin_factory.py`, `__main__.register_plugins()` | Plugins may own the connection / navigation lock (calibrations, motor test). |
| Frozen builds | `windows/`, `linux/`, `macos/` `ardupilot_methodic_configurator.spec` | Must collect the MCP SDK and its dynamic imports. |

MCP SDK facts (as of 2026-12): `pip install mcp` installs **v2.x**; `FastMCP` was renamed **`MCPServer`** (decorator API
unchanged); it serves the 2026-07-28 protocol revision and older 2025 clients over Streamable HTTP and stdio. In the
2026-07-28 revision, server-initiated requests (elicitation, sampling) are **not available** (`NoBackChannelError`), so
confirmations must be done in the AMC GUI. Progress notifications (server→client) are still supported.
v2 has an in-memory `Client(server)` useful for tests. Streamable HTTP rejects bodies > 4 MiB by default.
Docs: <https://py.sdk.modelcontextprotocol.io/whats-new/>.

---

## 3. Architecture

### 3.1 Layering (follows the repository backend / data_model / frontend separation)

```text
LLM client ──HTTP (127.0.0.1, bearer token)──► backend_mcp_server.py          (asyncio thread; MCP SDK; no Tk, no model mutation)
                                                    │  calls
                                                    ▼
                                         frontend_tkinter_mcp_bridge.py        (TkMcpBridge: marshals to Tk thread, GUI
                                                    │                            confirmations, table refresh, locks, plugin pause)
                                                    ▼
                                         data_model_mcp_services.py            (AmcMcpServices: pure, Tk-free, unit-testable
                                                    │                            facade over ParameterEditor, returns DTOs)
                                                    ▼
                        ParameterEditor / ArduPilotParameter / UploadSelection / FlightController / log_analysis
```

New modules (all with the full project header; tests are executable `100755` with shebang):

| File | Responsibility |
| --- | --- |
| `ardupilot_methodic_configurator/backend_mcp_server.py` | `AmcMcpServer`: builds `MCPServer`, registers tools/resources, runs Streamable HTTP (uvicorn) in a daemon thread with its own event loop; auth middleware (bearer token, Host/Origin allow-list); `start()`, `stop()`, `url`; `add_argparse_arguments()`. Tool functions are thin: validate args → `await bridge.call(...)` → return DTO. |
| `ardupilot_methodic_configurator/data_model_mcp_dto.py` | `TypedDict`/frozen dataclasses for every tool result; `to_jsonable()` (NaN/±inf → `None`, numpy scalars → Python, enums → value, `Path` → str); stable error codes enum `McpErrorCode`; exception `McpToolError(code, message, details)`. |
| `ardupilot_methodic_configurator/data_model_mcp_services.py` | `AmcMcpServices`: all business rules for MCP tools, operating on a `ParameterEditor` (+ `UploadSelection`). No Tk imports. |
| `ardupilot_methodic_configurator/frontend_tkinter_mcp_bridge.py` | `TkMcpBridge`: owns the Tk-side request queue polled with `root.after`, binds/unbinds the active `ParameterEditorWindow`, enforces preconditions (active editor, navigation lock, expected step), commits in-progress cell edits, asks confirmations with existing `ParameterEditorUiServices` dialogs, repopulates the table, runs FC/MAVFTP/log work in worker threads with plugin receiver paused. Also the small "MCP" status indicator/button. |
| `ardupilot_methodic_configurator/data_model_upload_selection.py` | `UploadSelection`: model-owned upload flags (moved out of the Tk table, see §4). |
| `ardupilot_methodic_configurator/log_analysis/data_model_log_report_json.py` | `summary_to_dict(summary, *, detail)` (LLM-oriented) and `build_log_analysis_report(summary, vehicle_components)` (schema-conformant to `log_analysis_report_schema.json`). |
| `ardupilot_methodic_configurator/data_model_local_path_policy.py` (or extend `frontend_tkinter_file_browser_operations.py` by moving its Tk-independent path checks here) | Validation of local paths supplied by the LLM (allowed roots, no symlink escape, extension checks). |
| `ARCHITECTURE_mcp_server.md`, `USERMANUAL_mcp.md` | Documentation (see §9). |

### 3.2 Threading model

- The MCP server runs in a **daemon thread** with its own asyncio loop (uvicorn `Server(config).serve()`); never touches Tk.
- `TkMcpBridge.call(fn, *, kind)` from the server thread:
  1. Put a `(callable, concurrent.futures.Future)` on a `queue.SimpleQueue`.
  2. `await asyncio.wrap_future(future)` with a timeout (default 30 s for model ops; long ops use a separate path).
- On the Tk thread, `TkMcpBridge._poll()` is scheduled via `root.after(50, ...)` while a window is bound. It drains the
  queue and executes each callable **on the Tk thread**. Do **not** call `root.after` from the server thread
  (tkinter is not thread-safe); use only the queue.
- Long-running operations (live FC reads, MAVFTP transfers, log extraction/analysis):
  - Phase A on Tk thread: validate preconditions, snapshot inputs, acquire `navigation_lock` with an MCP owner object,
    call `_pause_plugin_receiver()`; obtain the resume callable.
  - Phase B in a worker thread (`threading.Thread` or `concurrent.futures.ThreadPoolExecutor(max_workers=1)` owned by the
    bridge): run the blocking backend call; report progress via a thread-safe callback that forwards to the MCP
    `ctx.report_progress()` using `asyncio.run_coroutine_threadsafe(..., server_loop)`.
  - Phase C on Tk thread (queued): release navigation lock, resume plugin, refresh GUI, resolve the future.
  - Phase C must run in `finally` semantics even if B raises.
- Only one MCP operation at a time: an `asyncio.Lock` in the server serializes tool calls (simple and predictable).
  Read-only cheap tools may bypass it later; start serialized.

### 3.3 Binding to the active editor window

- `AmcMcpServer` and `TkMcpBridge` are created once in `__main__.main()` after `register_plugins()` if MCP is enabled
  and stored in `ApplicationState` (`state.mcp_server`).
- `ParameterEditorWindow.__init__` receives an optional `mcp_bridge` (default `None`) and calls
  `mcp_bridge.bind(self)`; on window destruction (`<Destroy>` of root / in `run()` exit path) it calls
  `mcp_bridge.unbind(self)`. `parameter_editor_and_uploader()` passes `state.mcp_bridge` on every loop iteration.
- While unbound (startup, component editor open, project selection), every tool except `amc_get_status` returns
  `McpErrorCode.NO_ACTIVE_EDITOR` with a human-readable message ("AMC is not in the parameter editor").
- Shutdown: `main()` calls `state.mcp_server.stop()` before `flight_controller.disconnect()`; also register `atexit`.

### 3.4 Optimistic concurrency with the human user

- Every mutating tool requires an `expected_step: str` argument (the step file name the LLM believes is current).
  If `parameter_editor.current_file != expected_step` → `STEP_CHANGED` with the actual step in `details`.
- Every tool that requires `expected_step` also requires the `editor_session_id` returned by the active editor.
  The bridge assigns a fresh ID on each binding and rejects stale IDs with `EDITOR_CHANGED`.
  The tool signatures below omit this common argument.
- If `window.navigation_lock.locked` or `window._param_file_change_active` → `BUSY`.
- If a plugin owns the FC connection exclusively (calibration/motor test running), FC/MAVFTP tools → `BUSY`.
- Before applying table mutations, commit any in-progress cell edit: call `window.root.focus_set()` then
  `window.root.update_idletasks()` so the focused `Entry` fires its `<FocusOut>` commit, exactly as a user click would.
  (If the commit opens an out-of-range dialog, the bridge waits; the MCP call times out with `BUSY` if it exceeds the timeout.)
- After every mutation: `window.repopulate_parameter_table()` while preserving scroll position (same pattern as the
  manual-override `on_toggle`: read `canvas.yview()[0]`, repopulate, `yview_moveto`). Add a public helper
  `ParameterEditorTable.repopulate_preserving_scroll()` rather than reaching into internals from the bridge.
- Edits made via MCP stay in memory exactly like GUI edits; they are persisted by the existing
  `handle_write_changes_workflow` prompt on step change/upload. Return `has_unsaved_changes` in results so the LLM can
  tell the user.

### 3.5 Security

- Disabled by default. Enabled by `--mcp-server` CLI flag or ProgramSettings `mcp_server_enabled: bool`.
- Bind `127.0.0.1` only (no option for `0.0.0.0` in v1). Port: `--mcp-port` / setting `mcp_server_port`,
  default `8735` (any free fixed port; must be stable so client config files keep working). If busy, log an error, show
  a GUI warning once, and continue without MCP.
- Auth: random 32-byte URL-safe token generated on first enable, stored in the ProgramSettings directory as
  `mcp_token` with `0o600` permissions (Windows: user profile dir). Every HTTP request must carry
  `Authorization: Bearer <token>`; constant-time compare (`hmac.compare_digest`). Reject otherwise with 401.
- DNS-rebinding protection: accept only `Host` ∈ {`127.0.0.1:<port>`, `localhost:<port>`} and, if `Origin` present,
  only `http://127.0.0.1:<port>`/`http://localhost:<port>` (use the SDK's transport-security settings if available,
  otherwise a Starlette middleware).
- Request-body limit: keep SDK default (4 MiB). Tool results capped (see each tool) and truncated with a
  `truncated: true` flag.
- Input validation: parameter names `^[A-Z][A-Z0-9_]{0,15}$` after `.upper()`; lists capped (e.g. 200 names per read,
  50 per write, `MAX_BULK_ADD_SUGGESTIONS` per add); remote paths normalized absolute POSIX, no `..`; local paths via
  `data_model_local_path_policy` (allowed roots = vehicle directory and its subdirectories + the user's default log
  download directory; resolve symlinks and require the resolved path to remain under an allowed root).
- Confirmation policy (ProgramSettings `mcp_confirmations`, defaults in brackets):
  out-of-range value [ask], delete parameter [ask], MAVFTP upload/overwrite/delete/rename/mkdir [ask],
  live FC reads [no], log analysis [no], value/reason/flag edits [no].
  Confirmations use `window.ui.ask_yesno` with translated text prefixed "AI assistant request:" so the user knows the
  origin. Declined → `USER_DECLINED`.
- Audit: `logging_info("MCP %s %s", tool_name, sanitized_args)` for every mutating tool + outcome.
- Visible indicator: a small label/button in the parameter editor header (`MCP: listening` / `MCP: <tool> …`) with a
  tooltip showing URL; clicking opens a dialog with the URL, token copy button and ready-to-paste client configs
  (VS Code `.vscode/mcp.json` `{"servers":{"amc":{"type":"http","url":"http://127.0.0.1:8735/mcp","headers":{"Authorization":"Bearer …"}}}}`,
  and a generic one). This dialog also allows "Regenerate token" and "Stop MCP server".
- MCP tool annotations: set `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint=False` correctly on each tool.

### 3.6 Why not MCP elicitation for confirmations

The 2026-07-28 protocol revision removed server-initiated requests; `ctx.elicit()` raises `NoBackChannelError`
for modern clients. The human is in front of AMC anyway, so confirmations are AMC dialogs. Tool docstrings must tell
the LLM: "The user may be asked to confirm in the AMC window; tell the user to look at AMC."

### 3.7 Internationalization

- MCP tool names, descriptions and JSON keys are **English and not translated** (they are an API for the LLM; stable).
  Do not wrap them in `_()`; add a comment so translators' tooling does not pick them up.
- Error results carry a stable `code` plus a `message`; messages coming from existing model code are already localized
  via `_()` — that is acceptable. New GUI strings (indicator, dialogs, confirmations) must use `_()` and the POT/PO files
  must be updated (`update-gui-translations` skill).

### 3.8 stdio proxy (for stdio-only MCP clients)

Purpose: MCP clients that can only launch stdio servers start a small proxy process. The proxy forwards MCP traffic to
the **already running** AMC GUI's Streamable-HTTP endpoint. The proxy never starts a GUI, never talks to the FC, and
contains no tool logic. The single source of truth stays in the AMC process.

New module `ardupilot_methodic_configurator/backend_mcp_stdio_proxy.py` with `main()`.

Entry points:

- pip/uv installs: console script in `pyproject.toml` `[project.scripts]`:
  `amc_mcp_proxy = "ardupilot_methodic_configurator.backend_mcp_stdio_proxy:main"`.
- Frozen builds (no extra executable): `ardupilot_methodic_configurator --mcp-stdio-proxy [--mcp-port N]`.
  Dispatch this in `__main__.main()` **before anything else**: in `_run_validation_command()` style, before
  argument parsing for the GUI, plugin registration, desktop-icon creation, update checks, popups and Tk import side
  effects. Reason: stdout is the protocol channel, and any stray output corrupts it.
  The Windows spec builds a console exe (`console=True`), so stdio works there. Linux/macOS specs use `console=False`;
  stdio still works when the inner binary is launched directly by the client (macOS:
  `<App>.app/Contents/MacOS/ardupilot_methodic_configurator`). Verify on all three platforms in the packaging job.
- Also allow `python -m ardupilot_methodic_configurator.backend_mcp_stdio_proxy`.

Behaviour:

1. **stdout hygiene:** configure logging to **stderr only** (level from `--loglevel`, default WARNING) before importing
   anything noisy. Never `print()`. Add a test that runs the proxy and asserts that every stdout line is valid JSON-RPC.
2. **Discovery:** port from `--mcp-port`, else ProgramSettings `mcp_server_port`, else 8735. Token read from the same
   `mcp_token` file in the ProgramSettings directory as the server (same OS user, so no secret goes into the client
   config). If the token file is missing, log a clear stderr message and answer requests with the error in point 4.
3. **Transport bridging:** use the SDK's stdio server transport for the client side and the SDK's Streamable-HTTP
   client transport (`Authorization: Bearer <token>`, URL `http://127.0.0.1:<port>/mcp`) for the AMC side. Pump
   messages in both directions with an `anyio` task group. Forward raw JSON-RPC messages transparently; do not
   re-implement tools. The proxy therefore supports whatever protocol revision client and AMC negotiate. If SDK 2.x
   provides a ready-made transport bridge or proxy helper, prefer it over a hand-written pump.
4. **AMC not running / MCP disabled / 401:** connect lazily on the first message. If unreachable, reply to every
   request that carries an `id` with JSON-RPC error `-32000`, message
   `"ArduPilot Methodic Configurator is not running, or its MCP server is disabled (start AMC with --mcp-server)."`
   (401: `"... token mismatch; restart the proxy after AMC regenerated its token."`). Drop notifications. Retry the
   connection on the next request (simple backoff, at most once per second). Never exit just because AMC is down.
5. **AMC restart while the proxy runs:** with the 2026-07-28 revision (stateless) simply reconnect. For 2025-era
   sessions, cache the client's `initialize` request and `notifications/initialized`. On reconnect (HTTP 404 for an
   unknown session id, or connection reset), replay them to obtain a new session, swallow the replayed `initialize`
   response, then forward the pending request. Pending requests that fail during the outage get the point-4 error.
6. **Exit:** exit 0 when stdin reaches EOF (client closed); close the HTTP session (`DELETE` per spec, handled by the SDK).
7. **Large results:** set the client transport's `max_sse_event_size` high enough for log-analysis results (or `None`),
   consistent with the server-side result caps in §5.
8. **Security:** connect only to `127.0.0.1`; the host is not configurable. Do not follow redirects (SDK default
   follows only same-origin redirects; keep that).

Client configuration examples (to be shown in the GUI MCP dialog and in `USERMANUAL_mcp.md`):

```jsonc
// VS Code .vscode/mcp.json — stdio via proxy (pip install)
{"servers": {"amc": {"type": "stdio", "command": "amc_mcp_proxy"}}}
// VS Code — stdio via frozen Windows install
{"servers": {"amc": {"type": "stdio",
  "command": "C:\\Program Files\\ArduPilot Methodic Configurator\\ardupilot_methodic_configurator.exe",
  "args": ["--mcp-stdio-proxy"]}}}
// VS Code — direct HTTP (preferred when the client supports it)
{"servers": {"amc": {"type": "http", "url": "http://127.0.0.1:8735/mcp",
  "headers": {"Authorization": "Bearer <token>"}}}}
```

The GUI MCP dialog (§3.5) shows these snippets with the real executable path (`sys.executable` when frozen, otherwise
the `amc_mcp_proxy` script path) and port.

---

## 4. Prerequisite refactor: move upload flags into the model

Today upload flags exist only in `ParameterEditorTable.upload_checkbutton_var` (Tk). MCP must read/write them without Tk
state races, and tests must be Tk-free.

1. Create `data_model_upload_selection.py`:

   ```python
   class UploadSelection:
       """Upload checkbox state for the parameters of one configuration step or external file."""
       def __init__(self) -> None: ...
       def reset(self) -> None                                   # new step / repopulate from scratch
       def is_selectable(self, param: ArduPilotParameter, fc_connected: bool, external: bool) -> bool
       def default_for(self, param: ArduPilotParameter | None, fc_connected: bool) -> bool  # current rule from _create_upload_checkbutton
       def get(self, name: str, param, fc_connected: bool) -> bool   # explicit value or default
       def set(self, name: str, selected: bool) -> None
       def set_all(self, names: Iterable[str], selected: bool) -> None  # replaces _bulk_upload_selected/_upload_selection_defaults
       def selected_names(self, params: Mapping[str, ArduPilotParameter], fc_connected: bool) -> list[str]
       def forget(self, name: str) -> None                       # on delete
   ```

   Preserve exact current semantics: readonly → not selectable and False; for project steps default =
   `fc_connected`; for external rows default = `fc_connected and (is_different_from_fc or not has_fc_value)`;
   bulk toggle remembered for rows not yet rendered and across filter changes ("show only changed").
2. `ParameterEditor` owns one `self.upload_selection = UploadSelection()` for current-step rows; reset it when the
   current file changes (in `handle_param_file_change_workflow` / `_repopulate_configuration_step_parameters`) and
   `forget()` on delete. The external-file upload window (`ParameterFileUploadWindow`) gets its own instance.
3. Refactor `ParameterEditorTable`: `BooleanVar`s become views of `UploadSelection` (create var from `get()`,
   `trace_add("write", ...)` → `set()`); `_toggle_all_upload_checkbuttons` → `set_all`; `get_upload_selected_params`
   uses `selected_names()`; keep the "simple GUI uploads everything" rule in the table (it is a GUI-complexity rule) but
   expose it to MCP as `upload_column_visible=false` + note.
4. All existing tests in `tests/test_frontend_tkinter_parameter_editor_table.py`, `gui_*`, `integration_*` must keep
   passing; add Tk-free unit tests for `UploadSelection` covering default rule, readonly, bulk toggle persistence across
   filter changes, delete.

Commit this refactor separately (`refactor(parameter-editor): move upload selection into data model`).

### 4.1 Small model accessors to add to `ParameterEditor` (no filesystem leakage)

- `get_configuration_step_definition(filename: str | None = None) -> dict[str, Any]` — deepcopy of
  `self._local_filesystem.configuration_steps.get(filename, {})`.
- `get_parameter_metadata(param_name: str) -> dict[str, Any]` — deepcopy of `doc_dict.get(name, {})`.
- `get_parameter_default(param_name: str) -> float | None` — from `param_default_dict`.
- `get_phase_for_step(filename) -> str | None` — derived from `configuration_phases()` (`start`/`end` step numbers).
- `has_unsaved_changes() -> bool` — public wrapper of `_has_unsaved_changes()`.
- `set_manual_override(param_name, enabled) -> None` and `set_change_reason(param_name, reason) -> bool` thin wrappers
  that raise `InvalidParameterNameError` for unknown names, so the services layer does not touch internals.

---

## 5. MCP tool catalog (v1)

Conventions for all tools:

- Prefix `amc_`. Snake_case. JSON results; every result has `"ok": true|false`; errors as
  `{"ok": false, "code": "<McpErrorCode>", "message": str, "details": {...}}` (also raise SDK tool error so `isError` is set).
- `McpErrorCode`: `NO_ACTIVE_EDITOR, STEP_CHANGED, BUSY, FC_NOT_CONNECTED, MAVFTP_NOT_SUPPORTED, PARAMETER_NOT_FOUND,
  PARAMETER_NOT_IN_STEP, PARAMETER_ALREADY_IN_STEP, PARAMETER_NOT_EDITABLE, PARAMETER_READONLY, INVALID_VALUE,
  OUT_OF_RANGE, USER_DECLINED, LIMIT_EXCEEDED, PATH_NOT_ALLOWED, FILE_NOT_FOUND, REMOTE_ERROR, LOG_MISMATCH,
  LOG_ANALYSIS_FAILED, TIMEOUT, INTERNAL_ERROR`.
- Batch tools return per-item results: `{"name": str, "status": "updated"|"unchanged"|"error", "code"?: str, "message"?: str}`.

### 5.1 Parameter DTO (`ParameterInfo`)

```jsonc
{
  "name": "BATT_MONITOR",
  "new_value": 4.0,                 // get_new_value(); null if NaN
  "new_value_text": "Analog Voltage and Current",   // choice label / bitmask bit names / value_as_string
  "value_on_file": 4.0,
  "fc_value": 0.0,                  // null if not has_fc_value
  "fc_value_text": "Disabled",
  "default_value": 0.0,             // param_default_dict
  "is_different_from_fc": true,
  "is_dirty": false,                // edited since last save
  "change_reason": "…",             // change_reason (NOT change_reason_for_file)
  "is_forced": false, "is_derived": false, "is_manual_override": false,
  "is_editable": true, "is_readonly": false, "is_calibration": false, "reboot_required": false,
  "upload_selected": true, "upload_selectable": true,
  "unit": "V", "min": 0.0, "max": 30.0,
  "choices": {"0": "Disabled", "4": "Analog Voltage and Current"},  // may be presets, see note
  "choices_are_presets": false,     // true when range-capable parameter (see is_multiple_choice exceptions)
  "bitmask": {"0": "…"},
  "warnings": ["FC value above maximum", "unknown bits set"],     // from fc_value_is_above_limit etc.
  "documentation": {                // only when include_docs=true
    "human_name": "Battery monitoring", "description": "…joined documentation…",
    "fields": {"Range": "…", "Units": "…", "RebootRequired": "True"}
  }
}
```

Value helpers in services: `_value_text(param, value)` uses `choices_dict` / `bitmask_dict` (`BitmaskHelper.get_checked_keys`).

### 5.2 Status and explanation (read-only)

1. **`amc_get_status()`** → `{amc_version, mcp_api_version: 1, editor_active, vehicle_dir, vehicle_type, project_firmware_version,
   fc: {link_connected, parameters_downloaded, vehicle_type, firmware_version, board, mavftp_supported},
   current_step, step_number, step_count, phase, gui_complexity, upload_column_visible, navigation_locked,
   has_unsaved_changes, file_browser_open}`. Works even when no editor is bound (fields null).
2. **`amc_get_current_step(include_parameter_docs: bool = true, only_different_from_fc: bool = false)`** →

   ```jsonc
   {
     "step": "07_telemetry.param", "step_number": 7, "phase": "…", "is_optional": false,
     "documentation": {
       "title": "07_telemetry.param Documentation",
       "why": "…", "why_now": "…", "blog_text": "…", "blog_url": "…", "wiki_text": "…", "wiki_url": "…",
       "external_tool_text": "…", "external_tool_url": "…", "mandatory_text": "100% mandatory (0% optional)", "mandatory_percent": 100
     },
     "component": "Telemetry", "plugin": {"name": "data_telemetry", "placement": "top"},
     "instructions_popup": {...} | null,
     "rules": {"forced_parameters": {...}, "derived_parameters": {...}, "add_parameters": ..., "delete_parameters": ...,
               "rename_connection": ..., "jump_possible": ..., "related_bin_messages": [...],
               "upload_file": ..., "download_file": ...},
     "parameters": [ParameterInfo, ...],
     "has_unsaved_changes": false
   }
   ```

   Source: `get_configuration_step_definition()`, `get_documentation_text_and_url(key)` for blog/wiki/external_tool/mandatory,
   `parse_mandatory_level_percentage()`, `is_configuration_step_optional()`, `get_plugin()`, `get_current_component()`,
   `get_instructions_popup()`, `current_step_parameters`. Translate `why`/`why_now` with `_()` like the GUI does
   (the JSON strings are in `configuration_steps_strings.py`), and also return the untranslated originals as
   `why_en`/`why_now_en` only if the GUI language is not English. Keep `rules` raw (expressions are informative for the LLM).
   Cap: if serialized result > 200 kB, drop `documentation` from parameters and set `truncated: true`.
3. **`amc_get_parameter_documentation(names: list[str])`** (≤ 200) → `{name: {human_name, description, unit, unit_tooltip,
   min, max, choices, bitmask, reboot_required, readonly, calibration, default_value, fields} | null}`. Any parameter, not
   only current step. Supports `fnmatch` patterns (e.g. `"BATT_*"`), expanded against `doc_dict` keys, result capped.
4. **`amc_search_parameters(query: str, limit: int = 50)`** → names from `get_possible_add_param_names()` ∪ current-step
   names whose name or `humanName` contains `query` (case-insensitive), with `human_name`, `in_current_step`,
   `fc_value`. Helps the LLM pick correct names for add/read.

### 5.3 FC parameter values (read-only)

1. **`amc_get_fc_parameters(names: list[str] = [], patterns: list[str] = [], current_step: bool = false,
   source: "cache" | "live" = "cache", include_docs: bool = false)`**
   - Resolves the set: explicit names ∪ patterns (`fnmatch` over `fc_parameters` keys) ∪ current-step names if requested; ≤ 200 (live: ≤ 50).
   - `cache`: `parameter_editor.fc_parameters` (fast, Tk thread).
   - `live`: requires `is_fc_link_connected`; long-op path (§3.2): pause plugin, `flight_controller.fetch_param(name, timeout=5)`
     sequentially in worker, progress notifications per parameter. **Also update the cache** `fc_parameters[name]` and call
     `param.set_fc_value()` for current-step params, then repopulate the table so the GUI shows the refreshed FC column.
   - Result: `{name: {value, default_value, text, in_current_step, documentation?} | {error}}` plus `missing: [...]`.

### 5.4 Editing the current step (mutating; all require `expected_step`)

1. **`amc_set_parameter_values(expected_step, changes: [{name, value: str|number, change_reason?: str, allow_out_of_range?: bool=false}])`** (≤ 50)
   - `value` accepted as number, numeric string, choice label (exact, case-insensitive match against `choices_dict` values),
     or for bitmasks a list of bit indices/labels → converted with `BitmaskHelper.get_value_from_keys`.
   - Unknown name in step → `PARAMETER_NOT_IN_STEP` (hint: use `amc_add_parameters`).
   - `is_readonly` → `PARAMETER_READONLY`. Forced/derived without manual override → `PARAMETER_NOT_EDITABLE`
     (hint: `amc_set_manual_override`).
   - Use `ParameterEditor.update_parameter_value(name, value, include_range_check=True)`.
     On `CONFIRM_OUT_OF_RANGE`: if `allow_out_of_range` is false → item error `OUT_OF_RANGE` with message;
     if true → per confirmation policy ask user in GUI, then retry with `include_range_check=False`.
   - If `change_reason` given, apply after the value with `set_change_reason` (ignore if unchanged).
   - Return per-item status + updated `ParameterInfo` for each changed item + `has_unsaved_changes`.
2. **`amc_set_change_reasons(expected_step, changes: [{name, reason}])`** — `ParameterEditor.set_change_reason()`; if the
   param is forced/derived without override → `PARAMETER_NOT_EDITABLE`. Reason length ≤ 500 chars, single line
   (strip newlines; `.param` comments are single-line).
3. **`amc_add_parameters(expected_step, names: list[str], values?: {name: value}, change_reasons?: {name: str})`**
   - ≤ `ParameterEditor.MAX_BULK_ADD_SUGGESTIONS` (15) per call → else `LIMIT_EXCEEDED`.
   - Uses `add_parameters_to_current_file(names)` → `(added, skipped, failed)`; map to per-item statuses
     (`PARAMETER_ALREADY_IN_STEP`, `PARAMETER_NOT_FOUND`, …) with the model's messages.
   - Then apply optional values/reasons through the same code path as `amc_set_parameter_values`.
   - Newly added params are upload-selected per `UploadSelection` default.
4. **`amc_delete_parameters(expected_step, names: list[str])`** — confirmation per policy (one dialog listing all names),
   then `delete_parameter_from_current_file(name)` + `upload_selection.forget(name)`. Unknown → `PARAMETER_NOT_IN_STEP`.
5. **`amc_set_upload_flags(expected_step, flags?: {name: bool}, select?: "all"|"none"|"different_from_fc")`**
    - Requires `is_fc_connected` (checkboxes are disabled otherwise) → else `FC_NOT_CONNECTED`.
    - Non-selectable (readonly) → item error. In simple GUI (`upload_column_visible=false`) return a warning that all
      parameters are uploaded regardless.
    - Returns full current flag map.
6. **`amc_set_manual_override(expected_step, flags: {name: bool})`** — only for `is_forced or is_derived` and not
    readonly → else `PARAMETER_NOT_EDITABLE`. Uses `ArduPilotParameter.set_manual_override` (it restores/clears value and
    reason correctly). Return updated `ParameterInfo`s.

Read access to reasons/upload flags/overrides is covered by `ParameterInfo` in `amc_get_current_step`.
Also provide **`amc_get_step_parameters(names?: list[str], only_dirty?: bool, only_different_from_fc?: bool, include_docs?: bool=false)`**,
which returns just the `ParameterInfo` list to avoid re-sending docs.

### 5.5 MAVFTP (requires `is_fc_link_connected` and `is_mavftp_supported`)

All long-op path (§3.2). If the GUI file browser window is open → `BUSY` with message "Close the file browser first"
(avoids stale browser views; `FlightControllerFiles._mavftp_lock` still serializes). Add a public
`ParameterEditorWindow.is_file_browser_open` flag set in `on_download_bin_logs_click` / `on_browser_closed`.

 1. **`amc_ftp_list(remote_dir: str = "/")`** → `[{name, remote_path, size_bytes, is_directory, modified_at}]` from
    `get_remote_files()`; cap 1000 entries.
 2. **`amc_ftp_download(remote_paths: list[str], local_dir?: str, overwrite: bool = false, verify_crc: bool = true)`**
    - Default `local_dir` = `<vehicle_dir>/logs` (create if missing). Local path policy enforced; reuse
      `frontend_tkinter_file_browser_operations` Tk-independent planning/conflict checks (move them into a data-model
      module if they import Tk). Directories: non-recursive in v1 (return error), unless the existing plan builder
      supports recursion safely — then allow `recursive: bool=false`.
    - Progress notifications from `TransferProgress` snapshots (bytes, total, phase).
    - Result per file: `{remote_path, local_path, size_bytes, verified: true|false|null, status, message}`.
 3. **`amc_ftp_download_last_log(local_dir?: str)`** → wraps `download_last_flight_log()`; returns `local_path`
    (ready to pass to `amc_analyze_bin_log`).
 4. **`amc_ftp_upload(local_path: str, remote_path: str, overwrite: bool = false)`** — confirmation per policy; existence
    check via listing; result with CRC verification (`verify_remote_file`).
 5. **`amc_ftp_mkdir(remote_dir)`**, **`amc_ftp_delete(remote_path, is_directory: bool=false)`** (non-recursive),
    **`amc_ftp_rename(remote_path, new_remote_path)`** — confirmation per policy; same remote path rules as the browser
    (normalized absolute POSIX, no `..`, single-component names for create/rename).

### 5.6 Internal `.bin` log analyser

 1. **`amc_analyze_bin_log(path: str, allow_vehicle_mismatch: bool = false, detail: "summary"|"full" = "summary", show_report_in_gui: bool = false)`**
    - Validate: file exists, regular file, `.bin` suffix (case-insensitive), size ≤ setting (default 2 GiB), local path
      policy (allowed roots incl. vehicle dir and user's log dir; plus any path explicitly opened by the user — keep it
      simple: allowed roots configurable in settings `mcp_allowed_log_dirs`).
    - Tk phase A: `inputs = parameter_editor.get_log_analysis_context_inputs()`; set `window._log_analysis_running`
      guard (reject if already running → `BUSY`). No plugin pause needed (no FC use).
    - Worker phase B: `log_data = ui.extract_log_data(path, progress_cb)` (forward progress); check
      `vehicle_type/firmware_version` presence; `validate_log_matches_vehicle(...)`; on mismatch:
      if not `allow_vehicle_mismatch` → `LOG_MISMATCH` with both identities; else
      `apm_doc = ui.load_apm_doc(vehicle_dir, log_vehicle_type, version_text)` (may download — note `openWorldHint`)
      and `inputs = parameter_editor.get_log_analysis_context_inputs(apm_doc=apm_doc)` (do this call on Tk thread).
      Then `summary = ui.analyze_log_data(log_data, ..., validate_project=False)`.
    - Serialize with `summary_to_dict(summary, detail=detail)`:

      ```jsonc
      {
        "log": {"path": "...", "file_size_bytes": 0, "flight_duration_sec": 0.0, "total_messages": 0, "message_types": 0,
                "parameter_count": 0, "vehicle_type": "...", "firmware_version": "4.6.2"},
        "status": {...build_report_status(summary)...},
        "performance_monitor": {...PMStatus/MessageValidation...},
        "data_availability": [{"key", "name", "available", "state", "reason", "issues": [{...}], "related_step"}],
        "analysis": [{"key", "name", "available", "reason", "related_step",
                      "outcomes": [{"message", "timestamp_us", "value", "related_step", "parameter", "suggested_value"}]}],
        "configuration_steps": [StepValidationResult...],
        "hardware": {...HardwareReport...},                  // full only, or condensed in summary
        "related_parameter_values": {...},                  // full only
        "suggested_parameter_changes": [{"parameter", "suggested_value", "current_log_value", "related_step", "reason"}]
      }
      ```

      `suggested_parameter_changes` is a flattened convenience list derived from outcomes that carry `parameter` and
      `suggested_value` — the LLM can then navigate/ask the user and use `amc_set_parameter_values`. Summary mode caps outcomes per analysis
      (e.g. 20) and strips large arrays; result ≤ 500 kB, else `truncated: true`.
    - `show_report_in_gui=true` → on Tk thread open `LogAvailabilityReportWindow` with the same summary (refactor
      `_analyse_log_file` so the window-opening part is a reusable method `show_log_availability_report(summary)`).
    - Cache the last summary (path + mtime + size key) in the bridge so a follow-up
      **`amc_get_log_analysis_details(analysis_key: str)`** returns full outcomes for one subsystem without re-parsing.
    - Also implement `build_log_analysis_report()` conforming to `log_analysis/log_analysis_report_schema.json` and
      validate it in tests with `jsonschema` (already used by `backend_filesystem_json_with_schema.py`). Optionally
      expose **`amc_export_log_analysis_report(path_out)`** later.

### 5.7 MCP resources and prompts (cheap, optional in v1 but recommended)

- Resource `amc://step/current` (markdown rendering of `amc_get_current_step` without parameters), `amc://parameter/{name}` (doc),
  `amc://configuration-steps` (list of step files with phase + mandatory_text).
- Prompt `explain_current_step`: instructs the LLM to call `amc_get_current_step` and explain why/why now, what to
  change, and remind the user to press Upload in AMC.
- Server `instructions` text (MCPServer `instructions=`): short operating rules for the LLM: always pass
  `expected_step`; edits are not uploaded until the user presses Upload; user may need to confirm in AMC; never assume
  FC values are current unless `source="live"`.

### 5.8 Additional features selected by the maintainer

#### 5.8.1 Step navigation (mutating; requires `expected_step`)

Existing code: `ParameterEditorWindow.on_skip_click()`, `on_previous_click()`, `on_param_file_combobox_change(event, forced)`,
`file_selection_combobox`, `ParameterEditor.get_next_non_optional_file()/get_previous_non_optional_file()`
(both honour `gui_complexity` and optional steps), `is_configuration_step_optional()`, `jump_possible` in step JSON,
`write_changes_to_intermediate_parameter_file()` (asks the user to save), `handle_param_file_change_workflow()`
(may show dialogs: IMU temperature calibration, copy FC values, configured file upload, instructions popup).

 1. **`amc_navigate(expected_step, target: "next" | "previous" | "step", step?: str, include_optional: bool = false)`**
    - `next`/`previous`: use `get_next_non_optional_file` / `get_previous_non_optional_file` with the window's
      `gui_complexity` (when `include_optional=true`, pick the adjacent file in `parameter_files()` order instead).
      `step`: must be in `parameter_files()` → else `STEP_NOT_FOUND` (new code).
    - Must **not** reproduce `on_skip_click`'s end-of-sequence behaviour (summary files + close). If there is no next
      step → `AT_LAST_STEP` (new code) and tell the LLM the user finishes the configuration in the GUI.
    - Implementation: extract a public `ParameterEditorWindow.navigate_to_step(filename) -> str` from
      `on_previous_click`/`on_skip_click` (write pending changes, set combobox, call `on_param_file_combobox_change(None)`,
      return `parameter_editor.current_file`) and reuse it from the buttons, from `_navigate_to_config_step` and from MCP.
    - Dialogs shown by the workflow are normal Tk modal dialogs that the user answers; the bridge call therefore uses a
      long timeout (setting `mcp_navigation_timeout_s`, default 600 s). The bridge must be **re-entrancy safe**: while a
      queued callable runs (modal dialogs spin a nested event loop that also runs `after` callbacks), `_poll()` must not
      start another queued callable (guard flag); further MCP requests wait or return `BUSY`.
    - Respect `navigation_lock.locked` → `BUSY`. If a jump changes the final file (`final_file != selected_file`),
      return both.
    - Result: `{previous_step, current_step, jumped: bool, saved_changes: bool|null, instructions_popup?: {...}}` plus a
      compact `amc_get_current_step(include_parameter_docs=false)` payload so the LLM need not call again.
    - Annotations: not read-only, not destructive (files are only written after the user's own save confirmation).

#### 5.8.2 Project overview (read-only)

 1. **`amc_get_project_overview()`** →

    ```jsonc
    {
      "vehicle_dir": "...", "vehicle_type": "ArduCopter", "project_firmware_version": "4.6.2",
      "current_step": "07_telemetry.param", "last_uploaded_step": "06_...param",
      "phases": [{"name", "description"?, "start", "end", "weight"?, "optional"?}],      // configuration_phases()
      "steps": [{
        "step": "07_telemetry.param", "step_number": 7, "phase": "...",
        "mandatory_text": "...", "mandatory_percent": 100, "is_optional": false,
        "component": "Telemetry", "plugin": "data_telemetry",
        "parameter_count": 12,
        "different_from_fc_count": 3, "missing_on_fc_count": 0,          // null when FC parameters are not available
        "different_from_fc": ["SERIAL1_PROTOCOL", ...],                 // capped at 20 names per step
        "status": "current" | "before_current" | "after_current"
      }],
      "has_unsaved_changes": false,
      "fc_params_missing_or_different_in_project": ["NAME", ...]         // capped; see below
    }
    ```

    - Data: `parameter_files()`, `_local_filesystem.file_parameters[step]` (`ParDict` of value+comment per file),
      `fc_parameters`, `get_documentation_text_and_url(key, filename)` for `mandatory`, `is_configuration_step_optional(filename)`,
      `get_plugin(filename)`, `LocalFilesystem.get_component(filename)`, `configuration_phases()` /
      `get_sorted_phases_with_end_and_weight(get_last_configuration_step_number())`.
    - `last_uploaded_step`: add a public read accessor in `LocalFilesystem` for `last_uploaded_filename.txt`
      (today only the private `__read_last_uploaded_filename()` exists) and expose it via `ParameterEditor`.
    - Per-step FC difference uses file values (not in-memory edits, except for the current step, which uses
      `current_step_parameters`), comparing with the same tolerance logic as `ArduPilotParameter.is_different_from_fc`
      (reuse it by constructing parameters via `ConfigurationStepProcessor.create_ardupilot_parameter`, or extract the
      comparison into a shared helper — do not duplicate the float-compare rule). Forced/derived values that are only
      applied at runtime should be mentioned in `notes`.
    - `fc_params_missing_or_different_in_project`: reuse the logic behind
      `export_fc_params_missing_or_different_up_to_current_step()` but **without writing a file**: refactor
      `_export_fc_params_missing_or_different_in_amc_files` into a pure computation + a writer, and call only the
      computation.
    - Performance: computing all steps can take a moment on large projects; run on the Tk thread but measure; if
      > 200 ms, compute from snapshots in a worker.

#### 5.8.3 Vehicle components (read; write with confirmation)

Existing code: `vehicle_components.json` loaded in `LocalFilesystem.vehicle_components_fs` (`data["Components"]`),
`ParameterEditor.update_vehicle_components(components) -> bool` (**must update in place**; derived-parameter evaluator holds
a reference), `save_vehicle_components() -> (ok, msg)`, `revert_vehicle_components()`, `refresh_current_step_computed_parameters()`,
`get_current_component()`, `get_component_editor_deps()`; validation in `data_model_vehicle_components_validation.py`
`ComponentDataModelValidation` (`validate_entry_limits`, `validate_cell_voltage`, `validate_against_another_value`,
`validate_all_data(entry_values)`, `init_possible_choices(doc_dict)`), composite `ComponentDataModel(raw_data, datatypes, schema)`
(see `frontend_tkinter_component_editor_base.py` ≈ l.212 for construction from schema `VehicleComponentsJsonSchema`).
Inline editor sync: `ParameterEditorWindow._on_component_data_changed()` / `_update_inline_component_editor()`.

 1. **`amc_get_vehicle_components(component?: str)`** → `{components: {...deepcopy of data["Components"]...},
    current_step_component: str|null, schema_hints: {path: {type, choices?, min?, max?, unit?}}, has_unsaved_changes}`.
    `schema_hints` come from the JSON schema / `init_possible_choices(doc_dict)` (FC connection types/protocols) so the LLM
    proposes valid values.
 2. **`amc_set_vehicle_component_values(expected_step, changes: [{path: list[str], value: str|number|bool}], save: bool = false)`** (≤ 30)
    - Build a `ComponentDataModel` over a **deep copy** of the current components (same construction as the component
      editor), apply each change with `set_component_value(path, value)`, then validate: per-field
      `validate_entry_limits`/`validate_cell_voltage`/`validate_against_another_value` and `validate_all_data`
      (build `entry_values` from the copy). Any error → no changes applied; return per-path errors (`INVALID_VALUE`).
      Unknown path → `COMPONENT_PATH_NOT_FOUND` (new code). Paths not editable in the GUI (e.g. read-only/derived from FC
      such as firmware info) → `PARAMETER_NOT_EDITABLE`.
    - Confirmation per policy (`component_edit`, default **ask**), listing old → new values.
    - Apply with `parameter_editor.update_vehicle_components(new_components)` (in place), then
      `refresh_current_step_computed_parameters()`, refresh the inline component editor if visible (add a public
      `ParameterEditorWindow.reload_inline_component_editor()` that rebuilds it from model data with
      `_updating_inline_editor` guard), update plugin layout like `_on_component_data_changed`, and repopulate the table.
    - `save=true` → `save_vehicle_components()`; otherwise the existing unsaved-component prompt on step change handles it.
    - Return: changed paths, derived parameters of the current step whose values changed as a consequence
      (diff `current_step_parameters` new values before/after), `has_unsaved_changes`.
    - Note in tool description: components drive derived parameters across many steps; prefer editing components over
      overriding derived parameters.

#### 5.8.4 Parameter provenance (read-only)

 1. **`amc_get_parameter_provenance(names: list[str])`** (≤ 50; patterns allowed) → per parameter:

    ```jsonc
    {
      "name": "ATC_RAT_RLL_P",
      "set_in_steps": [{"step": "...", "value": 0.135, "change_reason": "...", "is_current_step": false,
                        "forced": false, "derived": false, "manual_override": false}],
      "effective_project_value": 0.135,        // value in the last step (file order) that sets it, up to the end
      "effective_value_up_to_current_step": 0.12,
      "current_step_new_value": 0.135 | null,  // in-memory, including unsaved edits
      "fc_value": 0.12 | null, "default_value": 0.135 | null,
      "steps_with_forced_or_derived_rule": ["..."],  // from configuration_steps JSON forced/derived/add/delete rules
      "tuning_history": {"steps": ["..."], "values": [..]} | null   // tuning_report.csv
    }
    ```

    - Data: iterate `_local_filesystem.file_parameters` (ordered step → `ParDict`); comments are change reasons. Strip a
      leading `@manual_override` marker to `manual_override: true` (reuse `MANUAL_OVERRIDE_PREFIX`).
      Forced/derived rule detection: scan `configuration_steps[step]` for `forced_parameters`, `derived_parameters`,
      `add_parameters`, `delete_parameters`, `rename_connection`.
    - Tuning history: `log_analysis/data_model_tuning_report.load_tuning_report(<vehicle_dir>/tuning_report.csv)`
      → `TuningReport(steps, values)` (forward-filled); missing file → `null`; `ValueError` → `null` + `notes`.
    - Expose a new `ParameterEditor.get_parameter_provenance(name)` returning a dataclass, so services stay filesystem-free.

#### 5.8.5 Validate current step (read-only)

 1. **`amc_validate_current_step(expected_step?)`** → `{step, issues, summary: {errors, warnings}}`.
    Each issue contains `{severity: "error"|"warning"|"info", code, parameter?, message, suggestion?}`.
    Checks (each a small pure function in a new `data_model_step_validation.py`, unit-tested in isolation):
    - `NEW_VALUE_OUT_OF_RANGE` / `FC_VALUE_OUT_OF_RANGE`: `is_above_limit()`/`is_below_limit()` and
      `fc_value_is_above_limit()`/`fc_value_is_below_limit()`.
    - `UNKNOWN_BITMASK_BITS` (new and FC value): `has_unknown_bits_set()` / `fc_value_has_unknown_bits_set()`.
    - `VALUE_NOT_IN_CHOICES` (warning only, because `values` can be presets — respect the `is_multiple_choice` exceptions).
    - `INVALID_NUMBER`: `is_invalid_number()`.
    - `REBOOT_REQUIRED` (info): parameter selected for upload, different from FC, and metadata `RebootRequired`.
    - `READONLY_IN_STEP` (warning): read-only parameter present in the step file.
    - `CALIBRATION_PARAMETER` (info): `is_calibration` and different from FC (would overwrite a calibration).
    - `FORCED_OR_DERIVED_OVERRIDDEN` (info): manual override active — show the forced/derived value that was overridden.
    - `DERIVED_MISMATCH` (warning): a derived parameter's new value differs from what component data currently derives
      (re-evaluate with the step processor; happens when components changed after a manual edit).
    - `MISSING_CHANGE_REASON` (warning): edited/different-from-FC parameter with empty `change_reason`
      (AMC's methodology expects traceable reasons).
    - `NOT_SELECTED_FOR_UPLOAD` (info): different from FC but upload flag off.
    - `NOT_ON_FC` (warning): FC connected, parameter absent from `fc_parameters` (feature not enabled / wrong firmware);
      suggest the enabling parameter when the name prefix matches a known `*_ENABLE`/`*_TYPE` parameter in `doc_dict`.
    - `COMPONENT_DATA_INVALID` (error): `ComponentDataModelValidation.validate_all_data` reports errors for the component
      of the current step.
    - Do not duplicate the GUI's existing checks: reuse the same `ArduPilotParameter` methods the table uses for its
      warnings so the GUI and MCP agree.

New error codes for §5.8: `STEP_NOT_FOUND`, `AT_LAST_STEP`, `COMPONENT_PATH_NOT_FOUND`.
New confirmation-policy key: `component_edit` (default ask).

---

## 6. Wiring changes to existing files

| File | Change |
| --- | --- |
| `__main__.py` | In `create_argument_parser()` add `parser = AmcMcpServer.add_argparse_arguments(parser)` (`--mcp-server`, `--mcp-port`). In `ApplicationState` add `mcp_server`, `mcp_bridge`. In `main()` after `register_plugins()`/logging: if enabled, create bridge + server and `start()`; on failure log + continue. Pass `mcp_bridge` into `ParameterEditorWindow(...)` in `parameter_editor_and_uploader()`. Stop server before `flight_controller.disconnect()`. |
| `frontend_tkinter_parameter_editor.py` | Optional `mcp_bridge` ctor arg; bind/unbind; header indicator widget; `is_file_browser_open` flag; extract `show_log_availability_report(summary)` from `_analyse_log_file`; public `get_upload_selection()` if needed; extract public `navigate_to_step(filename)` used by Previous/Skip/log-report navigation/MCP (§5.8.1); public `reload_inline_component_editor()` (§5.8.3). |
| `backend_filesystem.py` | Public `read_last_uploaded_filename()` accessor (§5.8.2). |
| `data_model_parameter_editor.py` (additional) | Split `_export_fc_params_missing_or_different_in_amc_files` into pure computation + writer; `get_parameter_provenance(name)`; `get_last_uploaded_step()`. |
| `data_model_step_validation.py` (new) | Pure validation checks for §5.8.5. |
| `frontend_tkinter_parameter_editor_table.py` | Use `UploadSelection` (§4); add `repopulate_preserving_scroll()`. |
| `data_model_parameter_editor.py` | Own `UploadSelection`; accessors §4.1. |
| `backend_filesystem_program_settings.py` | New settings: `mcp_server_enabled` (False), `mcp_server_port` (8735), `mcp_confirmations` (dict, §3.5), `mcp_allowed_log_dirs` (list). Add migration default values following the existing settings-version migration mechanism. |
| `frontend_tkinter_file_browser_operations.py` | If its path checks import Tk, move Tk-independent checks to `data_model_local_path_policy.py` and import from both. |
| `pyproject.toml` | Add `mcp==<latest 2.x>` pinned like the other dependencies (and explicitly `uvicorn` if not pulled transitively) to the **core** `dependencies`. Verify no conflict with `httpx2`, pydantic versions, Python ≥ 3.11. Run `uv lock`/sync. Add console script `amc_mcp_proxy` (§3.8). |
| `__main__.py` (proxy) | Early dispatch of `--mcp-stdio-proxy` before any GUI/startup side effects (§3.8). Add `--mcp-stdio-proxy` and `amc_mcp_proxy` to `ardupilot_methodic_configurator_command_line_completion.psm1`. |
| `credits/CREDITS.md`, `credits/update_credits_licenses.py`, `REUSE.toml`, `LICENSES/` | Add MCP SDK (MIT) and new transitive deps not already credited (starlette, uvicorn, sse-starlette, pydantic, anyio, …) per `update-software-dependencies` skill. |
| `windows/`, `linux/`, `macos/` `ardupilot_methodic_configurator.spec` | `collect_submodules("mcp")`, `collect_submodules("uvicorn")` (uvicorn imports loops/protocols dynamically), `collect_data_files` where needed; add `--validate-mcp` packaging check (similar to `--validate-plugins` in `_run_validation_command`) that imports and constructs the server without starting it, and run it in the packaging CI job. Also smoke-test `--mcp-stdio-proxy` in each frozen build: start it, send an `initialize` request on stdin with AMC not running, expect the JSON-RPC error from §3.8 on stdout and nothing else. |
| `ardupilot_methodic_configurator_command_line_completion.psm1` | Add the new CLI flags. |
| `ARCHITECTURE.md` | Add "MCP server" entry under parameter editor sub-applications, link `ARCHITECTURE_mcp_server.md`. |
| `USERMANUAL.md` | Link `USERMANUAL_mcp.md`. |
| `SYSTEM_REQUIREMENTS.md` | Add requirements for MCP control (security, confirmation). |

---

## 7. Implementation phases (each a separate, reviewable commit/PR)

1. **Refactor upload selection** (§4) + tests. No behaviour change.
2. **Model accessors** (§4.1) + `data_model_mcp_dto.py` + `data_model_mcp_services.py` read-only functions
   (status, current step, parameter docs, search, step parameters, cache FC reads) + unit tests (Tk-free, use
   `tests/test_data_model_parameter_editor.py` fixtures `parameter_editor`, `mock_flight_controller`, `mock_local_filesystem`
   and a real `LocalFilesystem` on a copied vehicle template for integration).
3. **Mutating services** (values, reasons, add, delete, upload flags, manual override) + unit tests for every
   error code and the out-of-range flow.
4. **Bridge** (`TkMcpBridge`) + window binding + indicator + confirmations + table refresh; tests with a real Tk root under
   `xvfb-run` (follow existing `tests/test_frontend_tkinter_parameter_editor*.py` patterns) and with injected
   `ParameterEditorUiServices` fakes for dialogs.
5. **Server** (`backend_mcp_server.py`): MCPServer, tool registration, auth/Host/Origin middleware, lifecycle, CLI and
   settings; tests using the SDK v2 in-memory `Client(server)` for tool contracts and an HTTP test (httpx against a
   started server on an ephemeral port) for 401/Host/Origin rejection.
6. **MAVFTP tools** + tests with a fake `FlightController` (reuse `tests/test_backend_flightcontroller_file_browser.py`
   fakes) and a SITL test (`sitl` marker; `sitl-testing` skill) for list/download/upload/delete round-trip.
7. **Live FC reads** + SITL test (`fetch_param` updates cache and GUI table).
8. **Log analysis tool** + `data_model_log_report_json.py` + schema validation test using `tests/fixtures/backend_log_80k.bin`;
   mismatch tests (allowed/not allowed; `load_apm_doc` faked).
9. **Read-only project insight**: project overview (§5.8.2), parameter provenance (§5.8.4), step validation (§5.8.5)
   with Tk-free unit tests on a copied vehicle template.
10. **Navigation** (§5.8.1): extract `navigate_to_step`, re-entrancy-safe bridge polling, GUI tests that answer the
    workflow dialogs through injected `ParameterEditorUiServices` fakes.
11. **Vehicle components** (§5.8.3): read + validated write + inline-editor refresh; tests that derived parameters of the
    current step update after a component change.
12. **stdio proxy** (§3.8): `backend_mcp_stdio_proxy.py`, console script, `--mcp-stdio-proxy` early dispatch; tests
    that start the real server on an ephemeral port and drive the proxy over stdio in a subprocess.
13. **Packaging & docs**: PyInstaller specs, `--validate-mcp`, credits/REUSE, ARCHITECTURE/USERMANUAL, translations
   (create_pot_file / merge / insert missing per skill), command-line completion.

After each phase run (Linux):

```bash
PATH="$PWD/.venv/bin:$PATH" xvfb-run -a python -m pytest -q tests/<new and touched test files>
ruff format && ruff check --fix && mypy && pyright && pylint $(git ls-files '*.py')
pre-commit run --files <changed files>
```

---

## 8. Testing requirements (BDD, Given-When-Then, descriptive names)

Minimum behaviour tests (examples of names):

- `test_llm_can_read_current_step_documentation_and_parameter_docs`
- `test_llm_edit_is_rejected_when_user_switched_step` (STEP_CHANGED)
- `test_llm_cannot_edit_forced_parameter_without_manual_override`
- `test_llm_can_edit_forced_parameter_after_enabling_manual_override_and_reason_is_persisted_with_marker`
  (save via `_export_current_file`; file contains `@manual_override` exactly once)
- `test_out_of_range_value_requires_explicit_flag_and_user_confirmation`
- `test_choice_label_is_converted_to_numeric_value` / `test_bitmask_bits_are_converted_to_value`
- `test_adding_more_than_bulk_limit_is_rejected`
- `test_deleting_parameter_asks_user_and_removes_upload_flag`
- `test_upload_flags_follow_existing_default_rule_and_survive_show_only_changed_filter`
- `test_upload_flags_cannot_be_changed_without_fc_connection`
- `test_live_fc_read_updates_cache_and_table_fc_column` (fake FC; SITL variant)
- `test_mavftp_delete_requires_confirmation_and_is_non_recursive`
- `test_local_download_path_outside_allowed_roots_is_rejected` (incl. symlink escape)
- `test_log_analysis_returns_availability_and_analysis_for_fixture_log`
- `test_log_analysis_rejects_mismatched_log_unless_allowed`
- `test_log_analysis_report_conforms_to_json_schema`
- `test_requests_without_valid_bearer_token_are_rejected` / `test_foreign_origin_is_rejected`
- `test_tools_report_no_active_editor_while_component_editor_is_open`
- `test_gui_table_is_repopulated_after_mcp_change_preserving_scroll`
- `test_mcp_server_stops_on_application_exit`
- `test_llm_can_navigate_to_next_non_optional_step_and_gets_new_step_payload`
- `test_navigation_past_last_step_reports_at_last_step_and_does_not_close_amc`
- `test_navigation_is_rejected_while_navigation_lock_is_held`
- `test_bridge_does_not_run_second_request_while_modal_dialog_is_open`
- `test_project_overview_counts_parameters_different_from_fc_per_step`
- `test_project_overview_does_not_write_missing_or_different_export_file`
- `test_invalid_component_value_is_rejected_without_partial_changes`
- `test_component_change_updates_derived_parameters_in_current_step_and_inline_editor`
- `test_provenance_lists_every_step_setting_parameter_with_reason_and_manual_override`
- `test_provenance_includes_tuning_history_when_tuning_report_exists`
- `test_step_validation_reports_unknown_bitmask_bits_and_missing_change_reason`
- `test_step_validation_treats_preset_values_outside_choices_as_warning_only`
- `test_stdio_proxy_forwards_tool_calls_to_running_amc`
- `test_stdio_proxy_writes_only_json_rpc_to_stdout`
- `test_stdio_proxy_returns_clear_error_when_amc_is_not_running_and_recovers_when_it_starts`
- `test_stdio_proxy_reinitializes_session_after_amc_restart`
- `test_stdio_proxy_exits_cleanly_on_stdin_eof`
- `test_mcp_stdio_proxy_flag_does_not_start_gui_or_update_check`

Minimal mocking: real `ParameterEditor`/`ArduPilotParameter`/`UploadSelection`/`LocalFilesystem` where feasible; fake only
FC transport, dialogs and network.

---

## 9. Documentation deliverables

- `ARCHITECTURE_mcp_server.md`: purpose, layering diagram (§3.1), threading (§3.2), binding (§3.3), concurrency rules
  (§3.4), security (§3.5), tool catalog table with read-only/destructive classification, error codes, testing.
- `USERMANUAL_mcp.md`: enabling (CLI + settings), connecting VS Code / Claude Desktop (example configs), what the AI can
  and cannot do, confirmations, privacy note (log/parameter data is sent to the user's chosen LLM provider), troubleshooting
  (port busy, 401, NO_ACTIVE_EDITOR).
- Both files must be covered by `REUSE.toml` (root `*.md` glob covers root-level files; verify).

---

## 10. Acceptance criteria

1. With `--mcp-server`, VS Code Copilot connected via `.vscode/mcp.json` can: explain the current step with docs of all
   its parameters; change a value and reason; add and delete a parameter (with AMC confirmation); toggle upload and
   manual-override flags; read cached and live FC values of arbitrary parameters; list/download/upload/rename/delete FC
   files via MAVFTP (with confirmations); analyse a downloaded `.bin` and receive structured availability/analysis results;
   navigate steps; get a project overview; read and (with confirmation) edit vehicle components; get parameter
   provenance; validate the current step.
2. Every change is immediately visible in the AMC table; pressing Upload in AMC uploads exactly the parameters whose
   upload flags were set via MCP.
3. Without the flag/setting, no port is opened.
3a. A stdio-only client configured with `amc_mcp_proxy` (pip) or `ardupilot_methodic_configurator --mcp-stdio-proxy`
    (frozen, all three OSes) can use every tool of the running AMC, and gets a clear error when AMC is not running.
4. All existing tests pass; new tests pass; linters/type checkers clean; frozen builds pass `--validate-mcp`.

---

## 11. Maintainer decisions (final)

1. **Use the official `mcp` SDK** (2.x, `MCPServer`). Do not hand-write the protocol.
2. **Core dependency** in `pyproject.toml` `dependencies` (not an optional extra); bundled in all installers. The server
   stays disabled by default at runtime.
3. **Default port 8735** (`--mcp-port` / setting `mcp_server_port` can override).
4. **Provide a stdio proxy** for clients that only support stdio (§3.8).
5. Confirmation-policy defaults: use the defaults proposed in §3.5; users can change them in settings.
