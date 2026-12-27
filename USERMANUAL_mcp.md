# Connecting an assistant to AMC

Use the Model Context Protocol (MCP) to inspect a project, prepare parameter changes,
transfer controller files and analyze binary flight logs. You decide when to upload parameters in AMC.
Your assistant may send project details and log findings to its provider.

## Start AMC

Choose one command and keep its window open. The server is off by default.

| Window | Command | Available tools |
| --- | --- | --- |
| Parameter editor | `ardupilot_methodic_configurator --mcp-server` | Editor, file transfer and log analysis |
| File browser | `amc_mavftp --mcp-server` | File transfer |
| Log report from a Python installation | `python -m ardupilot_methodic_configurator.frontend_tkinter_log_analysis --mcp-server flight.bin` | Log analysis |

On Windows, the optional **AMC with MCP** desktop shortcut starts the main application.
Open a vehicle project and advance to the parameter editor before asking the assistant to use a tool.
For transfers, connect a controller that supports MAVFTP.

The default port is 8735. Add `--mcp-port 8736` to run a second window on a different port.
Check the startup log for the listening address. If the port is occupied, the window can still open without MCP.

To enable the listener each time the main application starts, set `mcp_server_enabled` to `true`
in AMC's `settings.json`. Set `mcp_server_port` to change the default port for AMC and the proxy.
A command-line port takes precedence. The standalone windows still require `--mcp-server`.

In the parameter editor, select **MCP: listening** to view the connection settings.
The button shows the most recently requested tool. **Regenerate token** invalidates the previous
credential. **Stop MCP server** ends access for this run.

## Connect over stdio

Configure your client to launch the proxy. This example uses a client that accepts an `mcpServers` object.

```json
{
  "mcpServers": {
    "amc": {
      "command": "amc_mcp_proxy",
      "args": ["--mcp-port", "8735"]
    }
  }
}
```

For a packaged installation, use the absolute path to the AMC executable as the command and
`["--mcp-stdio-proxy", "--mcp-port", "8735"]` as the arguments.
On macOS, select the executable inside `Contents/MacOS`.
Run the proxy under the same user account as AMC and match the port.
The proxy reads the session token automatically. If AMC restarts, reconnect the client.
If the proxy cannot read the token, check the selected port and user account and confirm that
AMC started with `--mcp-server`. If AMC rejected the token, reconnect to refresh it.

**Codex** can also use the stdio proxy. The Windows installer provides proxy mode through
`ardupilot_methodic_configurator.exe`. After installing AMC, run this command in PowerShell.

```powershell
$amcExe = Join-Path $env:LOCALAPPDATA 'Programs\ardupilot_methodic_configurator\ardupilot_methodic_configurator.exe'
codex mcp add amc -- "$amcExe" --mcp-stdio-proxy
```

This uses the default per-user installation path. If you installed AMC elsewhere, set `$amcExe` to the full
executable path shown in the AMC shortcut's **Properties** under **Target**, without any arguments.
The proxy reads the per-port session token independently of VS Code.
Check the registration with `codex mcp list` and start a new Codex session.

On managed installations, `codex mcp list` may report that AMC is disabled by a requirements file.
For example, an administrator can add this entry to `C:\ProgramData\OpenAI\Codex\requirements.toml`.

```toml
[mcp_servers.amc.identity.command]
executable = 'C:\Users\YourName\AppData\Local\Programs\ardupilot_methodic_configurator\ardupilot_methodic_configurator.exe'
args = ["--mcp-stdio-proxy"]
```

Replace the example executable path with the full path used in the Codex registration.
The executable path and arguments must match the registration.
Restart Codex after the policy change and run `codex mcp list` again to check that AMC is enabled.

## Connect over HTTP

For a Streamable HTTP client, use `http://127.0.0.1:8735/mcp`.
Set the `Authorization` header to `Bearer <token>`, replacing the placeholder with the contents of
the token file identified in the startup log. Use the INFO log level to see the file path.
AMC generates a fresh token each time the server starts and removes the file on normal shutdown.
Keep the token private and out of shared configuration files.

For VS Code, copy the HTTP configuration from AMC into your private client settings.
If you use `.vscode/mcp.json`, keep the token out of version control.

```json
{
  "servers": {
    "amc": {
      "type": "http",
      "url": "http://127.0.0.1:8735/mcp",
      "headers": {"Authorization": "Bearer <token copied from AMC>"}
    }
  }
}
```

## Working in the editor

Try asking “Why is this step here?” or “Which parameters differ from the controller, and which steps set them?”
The assistant can read documentation, inspect components and the saved vehicle use case, check the current step, and prepare edits and change reasons.
`amc_get_vehicle_components` returns `usecase_fields` with the schema description for each field.
Use `amc_set_vehicle_usecase` to stage free-text changes after reviewing AMC's confirmation. Pass the current
`editor_session_id` and `expected_step`; set `save=true` to save the vehicle components file immediately, including
other pending component edits.
Review those edits in AMC. You decide when to save the step and press **Upload** to send the selected values.
In simple mode the GUI uploads the whole step. Downloaded controller values reflect the last read.
Ask for a live read to refresh them.

Start with `amc_get_status` and `amc_get_current_step`. Pass the current `editor_session_id`
and `expected_step` when editing or navigating. If AMC returns `EDITOR_CHANGED` or `STEP_CHANGED`,
inspect the active project and step again before retrying.
By default AMC asks before deleting parameters, accepting out-of-range values or changing components.
Component changes can affect derived values across the project. Choosing `save=true` also saves
other pending component changes. Review the confirmation before proceeding.

Use `amc_navigate` to move between steps. AMC waits up to 600 seconds for you to answer workflow
dialogs. Set `mcp_navigation_timeout_s` to change that duration.
If `step.presence_check_pending` is true, the rows and upload selections are provisional.
Call `amc_get_current_step` again after the controller check finishes.

## Audit a project without changing steps

Call `amc_get_step_diffs` with these arguments to find undocumented changes across the project.

```json
{"missing_reason_only": true}
```

Omit the filter to see all differences with their reasons. Each occurrence includes its step, `name`, proposed `value`,
nullable `reason`, `source`, `is_calibration`, `fc_value` and `differs_from_fc`.
AMC compares each step independently against cached controller values from the last download or subsequent reads.
These may be stale. AMC uses the editor's comparison rules, including numeric tolerance.
An unknown controller value gives a null difference and is excluded from the diff list.
An empty controller cache causes the diff and preview tools to return `FC_NOT_CONNECTED`.

- Use `amc_get_steps` for all rows with validation findings. Both step tools accept inclusive numeric bounds
  such as `{"from_step": 7, "to_step": 12}`. The active step includes staged edits and runs current-step validation.
  For other steps, AMC checks saved values against parameter metadata and applicable derived rules.
  A `DERIVED_MISMATCH` means the saved value differs from the calculated value. The audit leaves the files unchanged.
- Use `amc_get_param_info` with `{"name": "FLTMODE5"}` for local firmware choices, units, limits and defaults
  where available. Use `amc_get_parameter_documentation` for multiple names or patterns.
- Use `amc_get_upload_preview` for selected current-step changes and unknown controller values.
  It uses the GUI selection and performs no upload, save, navigation or live read.

The two step tools and preview accept `offset` and `limit` (default 50, maximum 200).
Pass `next_offset` as the next offset with the same filters until it is null.
Pages count matching parameters. In `amc_get_steps`, an empty step counts once and a step can span pages.
Restart paging if the project or controller cache changes.

The source describes what AMC can verify. Active rows can be `forced`, `derived`, `editor` or `manual_override`.
Saved values use `step_file` unless a rule identifies a persisted manual override.
Saved files do not reliably distinguish original template values from later edits or calibration results.

## Download and analyze a flight log

1. In the parameter editor, ask the assistant to call `amc_ftp_download_last_log`.
   It saves a new file under `logs` in the vehicle directory.
2. Ask it to pass the returned `local_path` as `path` to `amc_analyze_bin_log`.
   Set `show_report_in_gui` to `true` to open the report in AMC.
3. If the summary is truncated, pass its `analysis_id` and a key from `analysis_keys` as
   `analysis_key` to `amc_get_log_analysis_details`. Pass the same `analysis_id` on each page and
   use `next_offset` as `offset` until `next_offset` is `null`. If another analysis supersedes it
   in that window, analyze the log again to obtain a new ID.

The status counts warnings and critical findings across the entire analysis, even in a shortened report.
AMC prioritizes critical findings and warnings in the summary. Start detail requests at offset zero
to read the findings in their original order.

While the editor shows the motor-test step, tools other than status return `BUSY` so the test and its emergency
stop shortcuts remain under local control. Controller tools also return `BUSY` during control-surface
setup to preserve pending endpoint edits.

Analysis accepts local `.bin` files up to 2 GiB by default. Set `mcp_max_log_size_bytes` to change this limit.
If the vehicle type or firmware differs, check the selected
project before using `allow_vehicle_mismatch`. That option can download matching parameter metadata.
For a different vehicle type, AMC analyzes the log without the project's components or configuration steps.
In the standalone report, use the absolute path to the selected log for the first analysis request.

## File access and confirmations

Relative paths start in the vehicle directory. AMC rejects UNC and Windows device paths supplied by clients.
The standalone tools default to the current working directory.
Use `--vehicle-dir` to select the project. Additional absolute directories listed in `mcp_allowed_log_dirs`
in AMC's `settings.json` also allow transfers, including uploads and downloads.
Only grant access to directories you want the assistant to use.

- Use `amc_ftp_list` to inspect a remote directory and `amc_ftp_download` for up to 50 files per request.
  To continue a directory listing, pass its `next_offset` as `offset` for the same directory until
  `next_offset` is `null`. If the directory changes between pages, start again with offset zero.
  New files can be written without a prompt. Replacing a file requires `overwrite=true` and your approval.
  If the approved file changes during the download, AMC reports an error for that file.
  Downloads that target any configuration step loaded by the editor require a different destination.
- Use `amc_ftp_verify` to compare checksums. A null result means verification was unavailable.
- AMC asks before `amc_ftp_upload`, `amc_ftp_mkdir`, `amc_ftp_rename` or `amc_ftp_delete`.
  Check both paths before approving a transfer. Uploads can create missing parent directories.
  Renames stay in one directory and deletion is non-recursive.

If AMC returns `BUSY`, finish the current operation or close the dialog and try again.
For `NO_ACTIVE_EDITOR`, open the appropriate window. After a timeout, check the files before retrying.
