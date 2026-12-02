# MCP control of the parameter editor

AMC exposes one running parameter editor through the official MCP Python SDK. The HTTP server and the stdio proxy
are separate processes when a stdio client connects. A direct HTTP client connects to the same editor without the proxy.

```text
stdio client → amc_mcp_proxy ─┐
direct HTTP client ───────────┴→ loopback HTTP → SDK tool handler → Tk request queue
                                                                        ↓
                                                          ParameterEditor and UploadSelection
                                                                        ↓
                                                         controller / filesystem / log analysis
```

## Lifecycle and request execution

Application startup enables the listener only on request. The application binds the bridge each time it opens a
parameter editor and unbinds it when the editor exits. Without an active editor, the status tool reports
`editor_active: false`. Other tools report `NO_ACTIVE_EDITOR`.

The SDK validates arguments on the HTTP thread. A queued request carries a completion future and deadline.
Each editor binding receives a new `editor_session_id`. Tk polls the queue and checks the editor session, requested step,
and navigation lock before applying changes.
The next poll is scheduled after the current handler returns, including when a confirmation starts a nested Tk loop.
Controller transfers and log parsing use a worker while Tk processes events.
Controller operations pause the active plugin receiver and hold the navigation lock until the worker finishes.
Edits use the editor's existing parameter APIs and refresh the table. The GUI retains control of parameter upload.

A live parameter read rebuilds the step after any controller reply, even if a recent download already updated the cache.
The editor keeps a re-added row's staged value and reason while a conditional rule temporarily locks it.
The response includes new step messages in `step_errors` and `step_infos` as title and message pairs.
Stopping the server during a read lets the editor commit focused text and redraw the table before the bridge unbinds.

## Tool catalog

| Operations (all names use the `amc_` prefix) | Effects |
| --- | --- |
| `get_status`, `get_current_step`, `get_step_parameters`, `get_parameter_documentation`, `search_parameters` | Read editor state and documentation |
| `get_project_overview`, `get_parameter_provenance`, `validate_current_step`, `get_vehicle_components` | Read project state |
| `get_steps`, `get_step_diffs`, `get_param_info`, `get_upload_preview` | Read step values, validation, cached differences and local metadata |
| `get_fc_parameters` | Read cached data or refresh values from the connected controller |
| `set_parameter_values`, `set_change_reasons`, `add_parameters`, `set_upload_flags`, `set_manual_override` | Stage editor changes |
| `delete_parameters` | Remove staged parameters after confirmation |
| `set_vehicle_component_values` | Validate a copy, confirm, update the project and optionally save |
| `navigate` | Run the editor's normal step-change workflow, including its save prompts |
| `ftp_list`, `ftp_verify` | Inspect controller files |
| `ftp_download`, `ftp_download_last_log` | Write local files under an allowed root |
| `ftp_upload`, `ftp_delete`, `ftp_rename`, `ftp_mkdir` | Change the controller filesystem after confirmation |
| `analyze_bin_log`, `get_log_analysis_details` | Read a local log and inspect structured findings |

## Security and errors

The server binds an IPv4 loopback socket. Its ASGI middleware checks the Host, optional Origin, and bearer token
before dispatching the HTTP request. The SDK enforces its request-size limit. The installation token lives alongside
program settings and uses owner-only permissions on POSIX. The proxy derives its endpoint from the local port.
Resolved local paths must remain within the active project or an allowed log directory.

Mutations require `expected_step` and the `editor_session_id` returned by the active editor.
An `EDITOR_CHANGED` response means the client must inspect the editor again before proposing an edit.
Stable error codes also distinguish stale steps, unavailable hardware, path errors, declined confirmations and validation failures.
Batch tools return a status for each item.
The SDK also marks request-level failures with `isError`.

## Verification

Run the MCP editor tests under Xvfb on Linux. They cover the model, SDK tool registration, loopback authentication,
the stdio subprocess, and file boundaries. The packaging check `--validate-mcp` starts the HTTP listener on an ephemeral
loopback port, calls `amc_get_status` over HTTP and through the stdio proxy using a temporary bearer token,
and verifies that the editor is inactive.
See the [connection and usage guide](USERMANUAL_mcp.md).
