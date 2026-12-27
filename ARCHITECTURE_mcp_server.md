# Local MCP server

The [user guide](USERMANUAL_mcp.md) describes the two transports and the tools available in each window.
Both transports reach the same HTTP listener and the same confirmation dialogs.

## Startup and discovery

Each entry point declares its tool families once with `McpWindow`.
`EDITOR_MCP` exposes editor tools, file transfers and log analysis.
`BROWSER_MCP` exposes file transfers and `REPORT_MCP` exposes log analysis.
`McpWindow.session` uses the editor session factory and the reservation keys
to select the entries from `TOOLS` that `AmcMcpServer` registers.
It returns a binding function that resolves and validates the callbacks for each new window.
The listener survives editor replacements. When MCP is disabled or startup fails, binding skips context creation
and leaves the normal Tk event loop in charge.
Each entry binds a public name, policy and method. The server passes that entry to the Tk bridge,
which invokes the registered method on the current request's operations object.
At registration, `Tool.public_signature` checks that the first parameter is the operations receiver
and that client arguments accept keywords. `Tool.prepare_handler` combines the operation's arguments
and docstring with the SDK handler's reserved `context` parameter and return type.
Method signatures and docstrings on `EditorOperations` and `AmcMcpOperations` supply the SDK schemas
and descriptions. For editor changes the handler adds a required `editor_session_id` argument.
The bridge validates that argument before passing the remaining arguments to the registered method.

The listener binds to IPv4 loopback. The server and proxy share the default port and credential
convention in `backend_mcp_session`. After binding, `SessionToken.issue` publishes a random credential in
`mcp_token_<port>` in the user's configuration directory. The port comes from the bound socket,
including when the caller requests port zero. The proxy reads the current token on every reconnect.
Shutdown removes the listener's credential. A stale token object leaves a replacement credential in place.
`LocalAuthorization` checks the Host header, any supplied Origin and the bearer token before SDK dispatch.

The stdio entry point starts before GUI imports. It supplies client streams and a session factory to
`forward_messages`. The `backend_mcp_proxy_transport` adapter reads the current token on each connection
and isolates SDK stream types, HTTP headers, cancellation identifiers and session errors.
`ProxyConnection` forwards progress and cancellation while calls are pending.
The adapter identifies session rejection from the HTTP status, session header and response envelope
before the SDK assigns a request ID. The proxy uses typed failure reasons, independent of message wording.
After a lost session it replays initialization and retries the rejected request once.
Other pending requests receive errors because their completion is unknown.
The proxy tests use in-memory streams to exercise these cases without a running GUI.

## Request lifetime

1. The HTTP thread submits a request to the bounded queue in `TkMcpBridge`.
   A full queue returns `BUSY`. Before the editor opens and between editor sessions, `amc_get_status`
   reports `editor_active: false` and other tools return `NO_ACTIVE_EDITOR`.
2. The Tk event loop takes one request at a time. The next poll waits for the current handler
   to return, including when a confirmation starts a nested Tk loop.
   The bridge acquires the window reservation for file transfers and log analysis.
   Each reservation yields a boolean and releases its locks when the operation exits, even on failure.
   The editor locks navigation, the browser disables controls, and the standalone report defers closing.
   The bridge translates a failed reservation to `BUSY` and runs confirmations on the Tk thread.
   The standalone report takes a project snapshot directly from its filesystem and requires no
   parameter editor or flight controller.
3. Workers perform controller I/O and log analysis while Tk processes events.
   The shared `LogAnalysisWorkflow` uses the project's analysis inputs and the MCP mismatch policy.
   The worker installs a `StageRunner` with `cancellable_stages` for the duration of one analysis.
   A Python context variable lets synchronous nested calls check the same request before and after each stage,
   including each candidate metadata URL and subsystem check. The scope restores the previous runner on exit.
   Other callers use a default runner with no cancellation check. Tk checks the request again before publishing the report.
   Controller transfers use `notify_progress` to report progress without interrupting MAVFTP.
   Cancellation during a download lets the current controller transfer finish, then discards its
   temporary file before publication or the next transfer.
   Log extraction uses `cancellable_progress` to check cancellation at every update.
   Analysis checks deadlines and cancellation
   before and after metadata retrieval and between subsystems. The HTTP downloader can finish its internal retries
   for the current metadata URL before the next cancellation check.
   An operation already sent to the controller can still complete after a timeout.
4. Both the Tk bridge and the HTTP handler use `WireResult.from_exception` to preserve expected errors and
   log unexpected exceptions locally. Only the detached result crosses the thread boundary.
   Unbinding rejects queued requests. The analysis cache belongs to the window context and expires with it.

## Editor sessions

`McpWindow.bind` creates an `EditorSession` with a fresh ID for each parameter window.
The ID changes when the user returns from the standalone component editor, even on the same step.
Edits and navigation require both `editor_session_id` and `expected_step`. The bridge checks these
guards again after confirmation dialogs. `EDITOR_CHANGED` or `STEP_CHANGED` tells the client to
inspect the new state before proposing an edit.

`AmcMcpServices` inspects saved steps and works with the active editor for staged changes.
`EditorOperations` adds navigation and formats live controller reads. Tk holds the controller
reservation while a worker reads the requested names, commits focused text before reconciliation,
and repaints the same step at its existing scroll position afterward. The editor model applies
replies received before cancellation and rebuilds the step, preserving staged values and reasons.
Recovery and full downloads share the model's refresh for complete controller snapshots.
The MCP response includes new step messages in `step_errors` and `step_infos`.
`StepNavigation` keeps the save prompt and the deferred presence check tied to the same transition.
The GUI retains control of parameter upload.

The editor's MCP button shows connection settings for the bound port. Rotating the token replaces
that port's credential and updates the listener. Stopping the server rejects queued requests
and signals cancellation to the active operation. An in-flight controller call can still complete.

## Tool catalog

| Operations (all names use the `amc_` prefix) | Effects |
| --- | --- |
| `get_status`, `get_current_step`, `get_step_parameters`, `get_parameter_documentation`, `search_parameters` | Read editor state and documentation |
| `get_project_overview`, `get_parameter_provenance`, `validate_current_step`, `validate_step`, `get_vehicle_components` | Read project state, including usecase values and field descriptions |
| `get_steps`, `get_step_diffs`, `get_param_info`, `get_firmware_defaults`, `get_upload_preview` | Read step values, validation, cached differences and local metadata |
| `get_fc_parameters` | Read cached data or refresh values from the connected controller |
| `set_parameter_values`, `set_change_reasons`, `add_parameters`, `set_upload_flags`, `set_manual_override` | Stage editor changes |
| `delete_parameters` | Remove staged parameters after confirmation |
| `set_vehicle_component_values` | Validate a copy, confirm, update the project and optionally save |
| `set_vehicle_usecase` | Confirm and stage usecase text changes, optionally save the vehicle components file |
| `navigate` | Run the editor's normal step-change workflow, including its save prompts |
| `ftp_list`, `ftp_verify` | Inspect controller files |
| `ftp_download`, `ftp_download_last_log` | Write local files under an allowed root |
| `ftp_upload`, `ftp_delete`, `ftp_rename`, `ftp_mkdir` | Change the controller filesystem after confirmation |
| `analyze_bin_log`, `get_log_analysis_details` | Read a local log and inspect structured findings |

## Files and reports

`LocalPathPolicy` rejects UNC and device paths before filesystem resolution, then checks resolved
paths against the vehicle directory and configured roots.
The standalone log window also allows its selected file. The policy snapshots configured directories
when the window binds and checks each request against the current project directory.
`WindowContext` owns this policy and the window's report cache. Each call gets a new `OperationContext`
with its own confirmation, cancellation, progress and worker callbacks.
`backend_mcp_files` handles file checks, download staging and publication, and temporary metadata directories.
`amc_ftp_download` shows both paths before an overwrite and checks CRC when requested and available.
The backend checks that the approved destination is unchanged and protects new files from competing writers.
`amc_ftp_download_last_log` saves the latest log under a unique filename without checking CRC.
Analysis uses a snapshot of the project and the existing binary log reader.
The analysis tool advertises `openWorldHint` because a vehicle mismatch can trigger a metadata download.
`data_model_mcp_log_report` projects findings and suggested changes into report fields and applies
summary and size limits to the projection, preserving cached outcomes.
The status counts warnings and critical findings before truncation, alongside availability issues and failed steps.
Shortened reports prioritize critical findings, then warnings, and retain the original order of the selected findings.
`WireResult` builds success and failure envelopes, normalizes values and supplies matching JSON text
and structured content to the server.
Detail pages include the source path and analysis ID, and fit the same byte budget as the report.
The zero-based `next_offset` points to the first omitted outcome and is `null` on the last page.
Detail requests check the analysis ID and the cached file's identity, size and modification time
before returning subsystem outcomes.

## Packaging checks

All three PyInstaller specs collect the MCP SDK and Uvicorn modules.
`scripts/verify_packaged_mcp.py` runs the frozen executable with `--validate-mcp`.
The validator starts an ephemeral listener and checks tool discovery over HTTP and through a child
stdio proxy. It verifies inactive editor status and expects `NO_ACTIVE_EDITOR` from a step query,
a file listing and log analysis.
The script also checks that the offline proxy returns a JSON-RPC error on stdout.
