# Local MCP server

The [user guide](USERMANUAL_mcp.md) describes the two transports and the tools available in each window.
Both transports reach the same HTTP listener and the same confirmation dialogs.

## Startup and discovery

Each entry point declares its tool families once with `McpWindow`.
`EDITOR_MCP` reserves both tool families, `BROWSER_MCP` reserves file transfers and `REPORT_MCP` reserves log analysis.
`McpWindow.session` uses the reservation keys to select the entries from `TOOLS` that `AmcMcpServer` registers.
It returns a binding function that resolves and validates the callbacks for each new window.
The listener survives editor replacements. When MCP is disabled or startup fails, binding skips context creation
and leaves the normal Tk event loop in charge.
Each entry binds a public name, policy and method. The server passes that entry to the Tk bridge,
which invokes the registered method on the current request's operations object.
At registration, `Tool.public_signature` checks that the first parameter is the operations receiver
and that client arguments accept keywords. `Tool.prepare_handler` combines the operation's arguments
and docstring with the SDK handler's reserved `context` parameter and return type.
Method signatures and docstrings on `AmcMcpOperations` supply the SDK schemas and descriptions.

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
   An unbound window returns `NO_ACTIVE_EDITOR`. A full queue returns `BUSY`.
2. The Tk event loop takes one request at a time. The bridge acquires the reservation for the requested tool family.
   Each reservation yields a boolean and releases its locks when the operation exits, even on failure.
   The editor locks navigation, the browser disables controls, and the standalone report defers closing.
   The bridge translates a failed reservation to `BUSY` and runs confirmations on the Tk thread.
   The standalone report takes a project snapshot directly from its filesystem and requires no
   parameter editor or flight controller.
3. Workers perform controller I/O and log analysis while Tk processes events.
   The window supplies the extraction, metadata and analysis functions through `LogAnalysisPipeline`.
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
The validator starts an ephemeral listener, checks tool discovery and calls one tool per family
over HTTP and through a child stdio proxy. Both calls must report the missing window.
The script also checks that the offline proxy returns a JSON-RPC error on stdout.
