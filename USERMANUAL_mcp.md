# Connecting an assistant to AMC

Use the Model Context Protocol (MCP) to transfer controller files and analyze binary flight logs.
An assistant can report suggested parameter changes. You decide whether to apply them in AMC.

## Start AMC

Choose one command and keep its window open. The server is off by default.

| Window | Command | Available tools |
| --- | --- | --- |
| Parameter editor | `ardupilot_methodic_configurator --mcp-server` | File transfer and log analysis |
| File browser | `amc_mavftp --mcp-server` | File transfer |
| Log report from a Python installation | `python -m ardupilot_methodic_configurator.frontend_tkinter_log_analysis --mcp-server flight.bin` | Log analysis |

On Windows, the optional **AMC with MCP** desktop shortcut starts the main application.
Open a vehicle project and advance to the parameter editor before asking the assistant to use a tool.
For transfers, connect a controller that supports MAVFTP.

The default port is 8735. Add `--mcp-port 8736` to run a second window on a different port.
Check the startup log for the listening address. If the port is occupied, the window can still open without MCP.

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

## Connect over HTTP

For a Streamable HTTP client, use `http://127.0.0.1:8735/mcp`.
Set the `Authorization` header to `Bearer <token>`, replacing the placeholder with the contents of
the token file identified in the startup log. Use the INFO log level to see the file path.
AMC generates a fresh token each time the server starts and removes the file on normal shutdown.
Keep the token private and out of shared configuration files.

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

While the editor shows the motor-test step, MCP tools return `BUSY` so the test and its emergency
stop shortcuts remain under local control. Controller tools also return `BUSY` during control-surface
setup to preserve pending endpoint edits.

Analysis accepts local `.bin` files up to 2 GiB. If the vehicle type or firmware differs, check the selected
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
