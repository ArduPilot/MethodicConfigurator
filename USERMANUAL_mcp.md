# Connecting an AI assistant to the parameter editor

Start AMC with the MCP server enabled, open your vehicle project, and select **MCP: listening** in the parameter editor.
The button opens the connection settings and shows which tool the assistant most recently used.

```sh
ardupilot_methodic_configurator --mcp-server
```

AMC listens on the local computer at port 8735. Use `--mcp-port 8736` to choose another port.
For a persistent setting, set `mcp_server_enabled` to `true` and `mcp_server_port` to the desired port in AMC's `settings.json`.

## Connect a client

**VS Code** users can copy the HTTP configuration from AMC into their workspace's `.vscode/mcp.json`.
Keep the bearer token private. Use a user-level configuration when the workspace is shared.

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

**Claude Desktop** and other stdio clients can launch the proxy. The proxy reads the current user's AMC settings.
Keep the AMC window open while using it.

```json
{
  "mcpServers": {
    "amc": {"command": "amc_mcp_proxy"}
  }
}
```

For a packaged installation, set `command` to the absolute path of the AMC executable and
`args` to `["--mcp-stdio-proxy"]`. For macOS, use the executable under `Contents/MacOS` inside the application bundle.
If you chose a different port on the command line, pass the same `--mcp-port` to the proxy.

**Codex** can also use the stdio proxy. The Windows installer provides proxy mode through
`ardupilot_methodic_configurator.exe`. After installing AMC, register it from PowerShell:

```powershell
$amcExe = Join-Path $env:LOCALAPPDATA 'Programs\ardupilot_methodic_configurator\ardupilot_methodic_configurator.exe'
codex mcp add amc -- "$amcExe" --mcp-stdio-proxy
```

This uses the default per-user installation path. If you installed AMC elsewhere, set `$amcExe` to the full
executable path shown in the AMC shortcut's **Properties** under **Target**, without any arguments.
The proxy reads the token from the current user's AMC settings;
the VS Code `.vscode/mcp.json` configuration is separate.
Check the registration with `codex mcp list` and start a new Codex session.

On managed installations, `codex mcp list` may report that AMC is disabled by a requirements file.
For example, an administrator can add the following to `C:\ProgramData\OpenAI\Codex\requirements.toml`:

```toml
[mcp_servers.amc.identity.command]
executable = 'C:\Users\YourName\AppData\Local\Programs\ardupilot_methodic_configurator\ardupilot_methodic_configurator.exe'
args = ["--mcp-stdio-proxy"]
```

Replace the example executable path with the full path used in the Codex registration.
The executable path and arguments must match the registration.
Restart Codex after the policy change and run `codex mcp list` again to check that AMC is enabled.

## Working in the editor

Try asking “Why is this step here?” or “Which parameters differ from the controller, and which steps set them?”
The assistant can read documentation, inspect components, check the current step, and prepare edits and change reasons.
Review those edits in AMC. You decide when to save the step and press **Upload** to send the selected values.
In simple mode the GUI uploads the whole step. Downloaded controller values reflect the last read.
Ask for a live read to refresh them.

The assistant can also navigate steps, transfer controller files using MAVFTP, analyze local binary flight logs,
and propose hardware component edits. Component changes can affect derived values across the project.
Watch AMC for confirmation dialogs showing the requested operation.
MAVFTP uploads and deletions act on the controller when confirmed.
Local downloads default to the project's `logs` subdirectory. Add trusted absolute directories to
`mcp_allowed_log_dirs` in settings to allow access to logs elsewhere. The default maximum log size is 2 GiB.
Set `mcp_max_log_size_bytes` to change it. Navigation waits up to 600 seconds for you to answer workflow dialogs.
Set `mcp_navigation_timeout_s` to change that duration.
If `amc_navigate` returns `step.presence_check_pending` as true, the rows and upload selections are provisional.
Call `amc_get_current_step` again after the controller check finishes.

The local connection gives your chosen client access to the data returned by each tool.
The client may send parameter values, hardware information and flight-log findings to its LLM provider.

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

## Connection problems

The HTTP 401 response gives the endpoint and token location.
On Windows the token is normally in `%APPDATA%\.ardupilot_methodic_configurator\mcp_token`.

| Symptom | Action |
| --- | --- |
| Port in use | Choose a free port in AMC and update the client's configuration. |
| HTTP 401 | Copy the current token or configuration from the MCP button. Restart a stdio proxy after rotating the token. |
| `NO_ACTIVE_EDITOR` | Open the parameter editor. The component editor and project selector have their own windows. |
| `EDITOR_CHANGED` | Ask the assistant to inspect the new editor and review the intended edit before retrying. |
| `STEP_CHANGED` | Ask the assistant to read the current step before retrying an edit. |
| `BUSY` | Finish the operation or close the controller file browser in AMC, then retry. |
| Proxy reports AMC unavailable | Start AMC with MCP enabled and check that both processes use the same local port. |

Use **Regenerate token** to invalidate the previous credential or **Stop MCP server** to end access for this run.
