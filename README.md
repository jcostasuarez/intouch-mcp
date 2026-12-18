# intouch-mcp

[![Windows x64](https://img.shields.io/badge/Download-Windows_x64-0078D6)](https://github.com/jcostasuarez/intouch-mcp/releases/latest/download/intouch-mcp.exe)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)](#requirements)
[![InTouch](https://img.shields.io/badge/InTouch-2012%20%7C%202017-0078D6)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-37%20tools-2ea44f)](#tool-catalog)
[![License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

A local **Model Context Protocol (MCP)** server for inspecting and editing **Wonderware InTouch 2012 and 2017** HMI applications. It runs over `stdio` and works directly with saved project files. You can inspect windows, preview graphics, edit objects and compile supported QuickScript without installing InTouch.

### What It Offers

- **Project inspection.** Inventory windows, scripts, tags, ArchestrA symbols and registered controls. Find references before renaming a window or changing a tag.
- **Screen design and editing.** Create classic windows and popups, preview them as SVG and edit individual objects in existing `.win` files. Reuse objects across windows or change the display resolution.
- **Offline QuickScript compilation.** Compile supported expressions, action scripts and script bodies using the local `tagname.x` dictionary. Tag substitutions check text against saved numeric references.
- **Reviewable changes.** Work on a separate copy, inspect a proposed patch, verify saved files, compare changes with the source and restore a task backup if needed.

> **Keep `--offline-only` in the client configuration.** Version 0.2.0 and later default to offline mode; earlier executables such as v0.1.0 require the explicit flag. Your MCP client still receives tool results, which can include file paths, scripts and tag names. Check how your client handles that data before connecting a confidential project.

---

## Quick Start

### 1. Download the Windows executable

[Download **intouch-mcp.exe** for Windows x64](https://github.com/jcostasuarez/intouch-mcp/releases/latest/download/intouch-mcp.exe) from the [latest release](https://github.com/jcostasuarez/intouch-mcp/releases/latest). The executable includes Python and the server dependencies. Save it in a permanent folder such as `C:\tools\intouch-mcp\`.

The MCP client starts the server and communicates over standard input and output. Double-clicking the executable will not open a graphical application.

### 2. Verify your download

Run these commands in PowerShell. Compare the hash with [intouch-mcp.exe.sha256](https://github.com/jcostasuarez/intouch-mcp/releases/latest/download/intouch-mcp.exe.sha256) from the same release.

```powershell
Get-FileHash C:\tools\intouch-mcp\intouch-mcp.exe -Algorithm SHA256
C:\tools\intouch-mcp\intouch-mcp.exe --version
```

<details>
<summary>Alternative installation from Python source</summary>

In PowerShell, clone the repository and create a Python environment.

```powershell
git clone https://github.com/jcostasuarez/intouch-mcp.git
cd intouch-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

```powershell
.\.venv\Scripts\intouch-mcp.exe --version
.\.venv\Scripts\intouch-mcp.exe --help
(Resolve-Path .\.venv\Scripts\intouch-mcp.exe).Path
```

The last command prints the absolute path to use in your client. If you are upgrading from an earlier package name, install in a fresh environment and update your client's `command` path.

</details>

### 3. Register in your MCP client

For clients that use `mcpServers`, adapt [`.mcp.example.json`](.mcp.example.json). Set `command` to the absolute path of your executable. Point `--project` at a saved InTouch application folder and choose a private `--workspace` outside both the project and this repository.

```json
{
  "mcpServers": {
    "intouch-mcp": {
      "type": "stdio",
      "command": "C:\\tools\\intouch-mcp\\intouch-mcp.exe",
      "args": [
        "--offline-only",
        "--workspace", "C:\\MCP\\workspace",
        "--project", "C:\\InTouch\\Demo"
      ]
    }
  }
}
```

Restart the client and ask it to call `get_capabilities`. Check that `offline_only` is `true`. To try screen design before connecting an application, omit `--project` and its value.

---

## Quick Examples

### Inspect a project without changing it

Try this prompt with the configured application.

> Inspect `C:\InTouch\Demo` and list its windows, resolutions and script types. Create a working copy, generate a window report and show me which windows contain ActiveX controls. Stop before making any edits.

The client can use `inspect_project`, `create_working_copy`, `read_window_resolutions` and `export_window_report`. Pass the report's `task_id` to `read_window_report`. Each offline report includes an HTML index, approximate SVG previews and structured window data.

### Create a screen and review the patch

The following JSON blocks contain the arguments for individual MCP tool calls. Replace the angle-bracket placeholders with IDs returned by earlier calls. Use an application that does not already have a window named `Pump Overview`.

**1.** Call `create_working_copy` with the configured source folder. Save the returned `copy_id`.

```json
{
  "source_project": "C:\\InTouch\\Demo"
}
```

**2.** Call `create_screen`. The result includes a `screen_id` and paths to the generated files. This example only draws a label and a status indicator.

```json
{
  "screen": {
    "title": "Pump Overview",
    "width": 800,
    "height": 600,
    "objects": [
      {
        "id": "indicator", "kind": "ellipse",
        "x": 32, "y": 32, "width": 32, "height": 32,
        "fill": "#94A3B8"
      },
      {
        "id": "label", "kind": "text",
        "x": 80, "y": 32, "width": 280, "height": 32,
        "text": "Pump 01 (unlinked)", "font_size": 16
      }
    ]
  }
}
```

**3.** Call `prepare_window_changes` and review the planned window list, execution mode and warnings.

```json
{
  "copy_id": "<copy_id>",
  "changes": [
    { "action": "create", "screen_id": "<screen_id>" }
  ]
}
```

**4.** After approving the plan, call `apply_window_changes` with the `patch_id` from step 3.

```json
{
  "copy_id": "<copy_id>",
  "patch_id": "<patch_id>"
}
```

Check the task status and run `compare_working_copy` with the same `copy_id`. The new window should appear in the copy. Keep the task ID if you want to restore the backup.

---

## Command-Line Options

| Option | Behavior |
|---|---|
| `--workspace PATH` | Required. Stores screen revisions, working copies, reports, patches, tasks and backups. |
| `--project PATH` | Allows a source project. Repeat for multiple applications. Source folders are read-only to the server. |
| `--offline-only` | Default in v0.2.0+. Blocks WindowMaker, DBLoad, DBDump, desktop automation, elevation and redirection of `win.ini`. Offline edits still write to working copies. |
| `--allow-native` | Explicitly enable native tools on an isolated engineering system. Mutually exclusive with `--offline-only`. Check `--help` for support in your build. |
| `--report-viewer-failure CODE_OR_FROZEN` | Local operator command. Record an external WindowViewer exit code or `frozen` to block native launches for this profile. Requires `--allow-native`. |
| `--recover-native INCIDENT_ID` | Local operator command. Requires `--allow-native`, `--confirm-lab-checks` and, for viewer incidents, `--alarm-proof PATH`. Follow the [recovery procedure](docs/engineering.md#native-incident-recovery) first. |
| `--wm-exe PATH` | Optional path to `wm.exe`. Defaults to `C:\Program Files (x86)\Wonderware\InTouch\wm.exe`. |
| `--version` | Print the installed version and exit. |
| `-h`, `--help` | Show usage and exit. |

## Requirements

- Windows x64 for the standalone executable. Source installations require Python 3.11 or newer. The offline suite has been tested with Python 3.12 on Windows.
- An MCP client that can launch a local `stdio` server.
- A saved application for project operations. Standalone screen design needs only a workspace.

| InTouch family | Application version | Window format | Offline editing | Native command files | Legacy UI driver |
|---|---|---|---|---|---|
| 2012 | 10.5 | 2020 | Yes | Yes | Yes |
| 2012 R2 | 10.6 | 2020 | Yes | Yes | No |
| 2017 | 17.x, including 17.3 | 2160 | Yes | Yes | No |

Native operations require Windows and the corresponding InTouch installation. Tag updates require `dbload.exe` and verification through `dbdump.exe`. Some unsupported screen or script edits require WindowMaker. Native operations are blocked for projects linked to Galaxy or managed by the IDE.

Starting with v0.2.0, the server blocks new native launches after an abnormal or unobserved exit. Check `get_capabilities.native_safety` in native mode. Poll the owning task and preserve its backup. Restarting the server or switching workspaces leaves the incident in place. Use a build that lists `--recover-native` in `--help`.

See the [engineering guide](docs/engineering.md) for the supported edits, native prerequisites and recovery procedures.

---

## Tool Catalog

The server registers **37 tools**. `--offline-only` restricts what they can execute. Use `get_capabilities` to check the current environment.

### Projects and working copies

| Tool | Purpose |
|---|---|
| `get_capabilities` | Check versions, available operations and native restrictions. |
| `inspect_project` | Inventory saved windows, script names, graphics, controls and repository metadata. |
| `create_working_copy` | Copy a configured source application into the workspace. |
| `list_working_copies` | Check space, task errors and incomplete copies. |
| `compare_working_copy` | Review window, script, configuration and dictionary differences. |
| `get_engineering_status` | Poll a task, advance native verification or recover an interrupted operation. |
| `restore_backup` | Restore the backup associated with a task after reviewing the impact. |
| `discard_working_copy` | Permanently remove a copy, its tasks, patches and backups. |

### Screen design

| Tool | Purpose |
|---|---|
| `create_screen` | Validate a screen and save its JSON, XML and SVG. |
| `create_pile_dashboard` | Generate a 1280 × 768 dashboard with 1–50 unlinked indicators. |
| `get_screen` | Read a generated screen revision. |
| `update_objects` | Add, replace or remove objects by ID in a new revision. |
| `repeat_object_grid` | Repeat a prototype in rows and columns with numbered labels. |
| `update_window_scripts` | Set the show, hide and periodic scripts on a new revision. |

The MCP resource `intouch://design-schema` describes the screen JSON accepted by `create_screen`.

### Windows, reports and objects

| Tool | Purpose |
|---|---|
| `preflight_window_report` | Check bounds, symbol mappings and known printing risks. |
| `export_window_report` | Generate a report from a working copy. |
| `read_window_report` | Browse windows or inspect one window's objects, links, scripts and tags. |
| `prepare_window_changes` | Plan creation, replacement, renaming, duplication, deletion or property edits. |
| `apply_window_changes` | Apply a reviewed window patch and verify the result. |
| `prepare_object_changes` | Plan edits using a fresh report from the same copy. |
| `apply_object_changes` | Apply the object patch and verify the changed windows. |
| `read_window_resolutions` | Read saved screen and window sizes. |
| `prepare_resolution_changes` | Preview scaling for all or selected windows. |
| `apply_resolution_changes` | Rescale windows and verify geometry and resolution metadata. |

### Tags, scripts and configuration

| Tool | Purpose |
|---|---|
| `export_tag_dictionary` | Produce a DBDump-compatible CSV from the copy. |
| `read_tag_dictionary` | Search the saved export by section and text. |
| `prepare_tag_changes` | Review tag, alarm, access name and group changes. |
| `test_tag_changes` | Validate the patch against the dictionary before applying it. |
| `apply_tag_changes` | Load a tested patch with native DBLoad and verify it through DBDump. |
| `read_scripts` | Search script source in a configured project or a working copy. |
| `prepare_script_changes` | Review edits to script bodies, metadata or references. |
| `apply_script_changes` | Apply the script patch with backup and verification. |
| `read_configuration` | List supported `INTOUCH.INI` values and allowed ranges. |
| `update_configuration` | Stage selected settings in a separate application, verify the result and retain a full task backup. |

### Legacy import

`prepare_import`, `execute_import` and `get_import_status` are deprecated. For new work, create a working copy and use the window patch tools.

---

## Verification and Safety

- Keep original applications and independent backups outside the workspace. Run the server under an account with read-only access to the originals.
- Allow space for a complete application per edit, including configuration changes. Check the task status and keep its ID. If recovery cannot verify the active files, preserve the entire workspace.
- Review each plan before applying it. If files have changed since preparation, generate a new plan. Review cross-reference warnings before renaming or deleting a window.
- `verified` means that automated checks passed. Validate visual appearance and runtime behavior in an isolated InTouch environment before deployment. SVG previews are approximate.
- This server has no tools for live PLC writes or deployment. Keep real applications, tag exports, reports and site configuration out of Git.

Read the [engineering guide](docs/engineering.md) before using native tools or restoring a backup. The [WindowViewer 2017 lab report](docs/windowviewer-recovery.md) covers alarm recovery and how to isolate a suspected MCP fault.

## Architecture and Building

The [`intouch_mcp` Python package](src/intouch_mcp) provides the `intouch-mcp` command. You can also run the server with `python -m intouch_mcp.server` using the same options.

| Modules | Responsibility |
|---|---|
| `server`, `workspace`, `engineering` | MCP interface, project access, working copies, plans, task history and recovery |
| `design`, `windows`, `objects`, `resolution` | Screen models, XML and SVG, edit planning and verification |
| `tlv`, `winfiles`, `winbuilder`, `winobjects` | Binary records, window files, graphics and object edits |
| `binscripts`, `scriptfiles`, `qscript`, `bytecode` | Script reading, editing, compilation and tag references |
| `tagdb`, `project_meta`, `xrefs`, `common` | Tag dictionary, version detection, cross-references and shared utilities |
| `report_audit`, `native_report`, `native`, `recovery`, `uidriver` | Report checks, native integration and incident recovery |

### Tests

Install the test dependencies and run the offline suite from the repository root. It uses temporary applications and simulated native processes.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest -q
```

To test an actual MCP connection, point the smoke script at a saved test application with `--project` or the `INTOUCH_PROJECT` environment variable. It starts the server with `--offline-only`.

```powershell
.\.venv\Scripts\python.exe scripts\smoke_mcp.py --project "C:\InTouch\Demo" --workspace "C:\MCP\smoke"
```

For longer runs, see [synthetic validation campaigns](docs/engineering.md#synthetic-validation-campaigns).

### Build the Windows executable

In a fresh 64-bit Python environment on Windows, run these commands from the repository root.

```powershell
.\.venv\Scripts\python.exe -m pip install -e . "pyinstaller==6.22.3"
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm scripts\intouch-mcp.spec
.\dist\intouch-mcp.exe --version
```

The build writes `dist/intouch-mcp.exe` and `dist/intouch-mcp.exe.sha256`. Keep the console subsystem enabled so MCP clients can use `stdio`.

### Build a wheel

```powershell
.\.venv\Scripts\python.exe -m pip wheel --no-deps --wheel-dir dist .
```

## License

[MIT](LICENSE) © 2026 intouch-mcp contributors.

This is an independent project. InTouch, WindowMaker and related vendor tools are separate products and are not distributed with this server.
