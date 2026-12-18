# Engineering guide

Use the [quick start](../README.md#quick-start) to connect a local project. This guide covers how to review edits, decide when a native tool is needed and recover a working copy.

## Start with a saved application

1. Save the application and make sure its files are stable. Run `inspect_project` on a configured source folder. Check the detected release, window inventory, scripts and repository warnings.
2. Run `create_working_copy` with the source path. Save its `copy_id`. The active application lives under `copies/<copy_id>/app` in your workspace.
3. Check `get_capabilities`. Starting with v0.2.0, the server starts offline even when `--wm-exe` points to a valid installation. Keep `--offline-only` explicit for compatibility with older executables. Programmatic callers must pass `offline_only=False` to `Workspace` to enable native operations.
4. Export a window report or tag dictionary from the copy before planning edits that depend on those exports.

The server checks `app.ver`, `vers_res.inf`, `INTOUCH.INI` and the version record in saved windows. A conflicting version, duplicate window identity, missing file or inconsistent title can block edits. Save a consistent source in the appropriate InTouch version before creating a new copy.

Some 2017 applications contain plain description text between numbered `AppDesc` entries in the `[InTouch]` section. The configuration reader skips those fragments when parsing settings. Updating a setting preserves the original description bytes. Malformed entries outside this pattern still cause a parsing error.

**Modern applications and Galaxy.** A project with `RepositoryName` or an active `IDEManagedApp` setting can still reference a shared repository after copying the application folder. Native operations, including legacy import, are blocked in this case. Supported offline operations remain available. Keep a separate vendor backup that includes the repository. A folder copy only captures local files.

## Choose the operation

| Goal | Workflow | Limits |
|---|---|---|
| Create a classic window | `create_screen` → `prepare_window_changes` → `apply_window_changes` | Offline generation supports graphics, verified links and supported window scripts. Keep the generated screen ID. |
| Edit a saved window | Prepare a `rename`, `duplicate`, `update_properties` or `delete` action | Review the cross-reference warnings. The offline path supports CP1252 titles. Native command files require ASCII. |
| Edit a specific graphic | `export_window_report` → `read_window_report` → `prepare_object_changes` → `apply_object_changes` | Use the object index and report task ID from a complete, current report of this copy. |
| Change resolution | `read_window_resolutions` → `prepare_resolution_changes` → `apply_resolution_changes` | Supply both target dimensions, or omit both to use the current screen size. Without a window list, the plan selects all windows that need conversion. |
| Change script source | `read_scripts` → `prepare_script_changes` → `apply_script_changes` | Use the path of the working copy to read its current source. Offline compilation requires `tagname.x`. |
| Update dictionary entries | `export_tag_dictionary` → `read_tag_dictionary` → `prepare_tag_changes` → `test_tag_changes` → `apply_tag_changes` | Export and validation can run offline. Applying changes requires native DBLoad and DBDump. |
| Update application settings | `read_configuration` → `update_configuration` | Use the returned integer ranges. Review changes before calling the update. Check for `verified` and retain the task ID for undo. |

### Windows and navigation

A `replace` action rebuilds the window from the supplied screen specification. It can remove existing wizards, symbols, bitmaps, polygons or links absent from the new design. For a small edit, change the individual objects instead.

Plans track the number and identity of show/hide destinations, including buttons in groups. Remove links before deleting their destination. Renaming a window preserves links that identify it by number. Review startup settings, external references and scripts that use the old name. A missing literal target in a new script blocks the edit. Test computed destinations at runtime.

On Windows, the offline writer measures new InTouch 2017 text objects with GDI at 96 DPI. WindowMaker uses the saved text height to interpret the point size. The supplied width and alignment position the measured text, so the saved bounds can differ from the layout box. Check for overlap and clipping with the intended fonts installed on the target machine. Existing windows and button captions are unaffected by this measurement.

### Objects and controls

The object planner accepts the following twelve actions.

| Change | Actions |
|---|---|
| Placement and appearance | `move_resize_object`, `style_object`, `set_tooltip` |
| Reuse and removal | `duplicate_object`, `copy_object`, `delete_object` |
| Text and tag references | `substitute_strings`, `substitute_tags` |
| Behavior | `set_link_expression`, `set_action_script` |
| Symbols and trends | `set_archestra_properties`, `set_trend_pens` |

The editor preserves unrelated records, including bitmap data and opaque control payloads. Offline ArchestrA edits are limited to recognized structures in existing symbols. When copying supported symbols, the editor assigns distinct qualified names and updates `MappingTable.aaMap` in the same transaction. Window duplication is blocked if a second ActiveX or OCXGOT instance would require registration. Use vendor tools for new symbol designs and control registration.

`set_trend_pens` handles pens 1–4 on RealTimeTrend objects. Classic HistTrend and wizard trend controls use different layouts. The compiler supports selected HistoryTrend functions and fields, which is separate from changing pen definitions.

### Scripts and dictionary changes

`read_scripts` can filter application, condition, data change, key, QuickFunction, ActiveX event and window scripts. Supported offline operations include `set_body`, `create` for condition and data change scripts, `update_metadata`, `duplicate`, `delete` and `substitute_tags`. Available actions vary by script type. For tag substitutions inside windows, use an object patch.

The compiler writes tokenized source and runtime P-code. Substitutions check the order of numeric tag references in both streams, as well as direct link and data change trigger pairs. A `tag binding` error means the source and stored identifiers disagree for an affected edit. Inspect the expression and its dictionary before retrying.

A tag patch must pass `test_tag_changes` for the same patch and working copy. A failed test invalidates an earlier pass. If the dictionary changes, export it again and prepare a new patch. Read-only queries return saved results. Poll `get_engineering_status` until the native task reaches a final state.

DBLoad verification compares the native DBDump records before and after the load. A plan based on a partial offline export needs an additional DBDump before UPDATE. The task can remain `running` across multiple polls. Missing or unexpected records, changes of type and changes to unrequested fields in existing rows trigger rollback. New records may receive vendor defaults. Verification covers the data visible to DBDump. Validate runtime behavior separately.

### Alarm checks on an isolated InTouch 2017 machine

See [WindowViewer restart results and fault isolation](windowviewer-recovery.md) for the 17.3 timing measurements, the frozen alarm case and a controlled comparison of native and MCP workflows.

Use a disposable application with local memory tags. Check priorities, limits, enable flags and acknowledgement models in a fresh native DBDump. A verified offline export from `tagname.x` can leave analog alarm fields blank and omit `AlarmAckModel`. Treat these values as unknown. A blank high limit can correspond to an enabled alarm with a configured limit.

1. Observe the native alarm state independently of any color or visibility expression that compares a value to a constant. Test below, at and above the configured limit, then return to normal.
2. Trigger two alarms together. Acknowledge just one lab tag and check that the other is still pending. Verify the active, acknowledged and unacknowledged states independently. Repeat with the return to normal before acknowledgement and compare the result with the configured model.
3. For local history, use a fresh Alarm Printer session with printing disabled, the local InTouch provider and an empty, dedicated file logging directory. Start the query before the test. Compare the recorded alarm, acknowledgement and return events with the tag states after closing the log. A file log and SQL alarm history require separate checks.
4. Stop the test applications and verify the original source and saved windows. Undo edits newest first and compare the restored working tree with its initial fingerprint.

### Resolution conversion

The plan records which bytes may change in each window and `vers_res.inf`. Conversion rescales geometry and font dimensions. It preserves the native dimension records of type 24 ArchestrA symbols. When a control's internal `RECT16` matched its original bounds, both are updated. A previously different internal rectangle is preserved. Inspect those controls in InTouch after conversion.

## Read and verify reports

`preflight_window_report` checks saved geometry, links to local symbol mappings and known native print risks. Supply `reference_copy_id` to compare symbol slots with another working copy. Preflight does not contact Galaxy or prove that WindowMaker can render every symbol.

- Check `scan_complete` and `errors` first. `counts` summarizes findings. Each `walk_index` includes nested objects and can help locate a finding. Use report object indices for edits.
- `outside_canvas` and `clipped` flag objects outside the drawing area. Check whether the position is intentional.
- `unresolved_symbol` indicates a problem in the local map. `reference_mismatch` indicates a difference from the reference copy.
- `native_print_risk_windows` flags certain alarm viewer and checkbox patterns associated with WindowMaker 17.3 crashes. The server blocks native printing and edits that depend on reprinting affected windows. Detection covers known patterns only.

An indexed project normally produces an offline report with HTML, SVG previews, `appinfo.txt`, `report.json` and a JSON file for each window. Schema 2 stores summaries in `windows` and relative filenames in `windows_by_title`. `read_window_report` can also read older reports. The report is for inspection and cannot reconstruct a binary window.

A `partial` report is useful for diagnostics. Only a complete, verified report can authorize object edits. Regenerate reports after changes to the windows or symbol map, or when a previous server version produced the report.

Native report verification checks process completion, the application page, the index, window pages and PNGs. It recognizes the observed 17.3 print format, including database sections, trailing HTML line breaks and non-interlaced PNGs. A new export requires an observed successful exit. If the server loses the process handle, retain the files for diagnostics and repeat the export on a fresh copy after recovery.

## Prepare, apply and compare

Keep the workspace private and separate from every source project. The server rejects overlapping folders, redirected paths and filesystem links in copies. An operating system lock serializes writes from servers sharing a workspace. Leave enough space for a complete candidate application and prior versions.

Engineering plans store SHA-256 fingerprints of the plan and the working tree, including caches. If anything changes, prepare a fresh plan. Fingerprints help detect accidental changes. Anyone who can rewrite both files and fingerprints can defeat those checks.

For an offline patch, the server records `tasks/<task_id>/task.json`, edits a temporary candidate and verifies the result. It checks that unrelated files did not change and reports `changed_files`. Publication moves the old application into the task's `backup` folder and the verified candidate into `copies/<copy_id>/app`. A mismatch triggers recovery. Review the result with `compare_working_copy`.

The final publication check compares expected file contents against the same hashes used to publish the candidate. A later step in a batch cannot silently replace an earlier window edit. `update_configuration` uses the same transaction and retains the complete previous application. Its `backup` field points to the original `INTOUCH.INI` inside that task backup. Undo configuration tasks in reverse order along with other changes. Older copies may contain `INTOUCH.INI.backup-*` files.

## Native operations

Only enable native operations on an isolated Windows engineering system. Check that your build lists `--allow-native` in `--help`. Replace `--offline-only` with `--allow-native`, set `--wm-exe` if necessary and restart the server. Keep the workspace path short. Native application paths must fit the 114-character limit and use ASCII. Avoid commas, double quotes and `-l` in the path.

Close WindowMaker, WindowViewer, Application Manager, DBDump, DBLoad and the IDE before starting native tasks. Desktop automation requires an interactive session and registered controls. The UI driver is mapped only for WindowMaker 10.5. If elevation is needed, `allow_elevation=true` permits the normal Windows UAC dialog. The user must approve it.

- DBLoad writes tag changes to the working copy. DBDump verifies the result. These operations run without opening WindowMaker.
- Missing `tagname.x`, unsupported QuickScript, parameterized QuickFunctions and some XML imports can require native tools. Check the planned execution mode and `offline_create_reasons`. After XML import, inspect the report for missing objects and unresolved links.
- Native tasks edit the working copy directly after backup. The server must be able to redirect and reread `ApplicationDirectory` in Wonderware's `win.ini`. Keep other InTouch applications closed until polling finishes and the setting has been restored.
- DBDump and DBLoad also remember `ApplicationDirectory` and `CsvFile` in their own profile sections. The server saves the prior path entries in the temporary profile recovery record and restores each only while it still points to the task's application or CSV. An unrelated selection or setting is preserved. Other vendor preferences, including changes made by a separate WindowViewer session, are outside this recovery scope.
- Native window changes require a successful WindowMaker exit, the expected window index and a check of saved window structure, object counts, header settings and script source. Review imported graphics and links in the isolated editor. If WindowMaker outlives the UI driver, close it and keep polling. The profile remains reserved until the server can recover the task.

For an end-to-end native test, use a disposable test application on a prepared machine. This command can run DBLoad and request elevation.

```powershell
.\.venv\Scripts\python.exe scripts\engineering_smoke.py --project "C:\InTouch\Demo" --workspace "C:\MCP\native" --allow-elevation
```

## Recovery and cleanup

**Interrupted offline task.** The two directory renames during publication are separate. If `app` disappears, preserve the entire workspace. Use `list_working_copies` to find the copy and task, then call `get_engineering_status`. For `staging`, `publishing`, `restoring` or `rolling_back`, recovery checks the available copies and their fingerprints. An unexpected active copy keeps the task pending and blocks edits and disposal. Preserve all directories for manual inspection. Start a separate copy from a known good source if necessary.

**Interrupted native task.** The server stores a recovery record in `%LOCALAPPDATA%\Wonderware\.windowmaker-mcp.json` before redirecting `win.ini`. While it is pending, other workspaces under that profile cannot start a native task. Close InTouch, enable native operations in the owning workspace and poll `get_engineering_status` or `get_import_status` for a legacy import. The server restores the prior path only if the task's copy is still selected. Keep the recovery record until the operation finishes. A native edit marked `unknown_after_server_restart` requires restoration of the verified backup before further editing. This includes native window changes whose process exit code was lost.

**Undo a completed task.** Work from newest to oldest. `restore_backup` checks the backup fingerprint and ownership record. If it returns `confirmation_required`, review the affected files with the user. After approval, repeat the call with the exact `expected_current_sha256` from the preview. The confirmation expires if the copy changes. The displaced copy remains in `replaced_app`. Older backups without ownership records need manual review.

**Damaged history.** Check `task_errors`, `incomplete_copies` and `free_mb` in `list_working_copies`. Missing or corrupt task records can block writes to the affected copy or the entire workspace if the owner is unknown. Preserve damaged folders for inspection. `discard_working_copy` also removes associated backups, patches and tasks. Confirm before discarding.

### Native incident recovery

Use v0.2.0 or later (a build that lists `--recover-native` in `--help`). With `--allow-native` and an installed WindowMaker, inspect `native_safety` in `get_capabilities`. A pending profile reservation protects an active task. A recorded incident blocks subsequent native launches across workspaces sharing that Windows profile, even after the reservation ends. The default offline mode skips profile inspection. Older builds and independently opened vendor applications cannot enforce this block.

WindowMaker must exit with code 0. The database utilities use codes 0 and 1. DBLoad accepts a file with 1, and DBDump also needs a fresh, parseable export. Other codes, including Windows exceptions and failed process waits, invalidate even complete-looking output. The server also treats a lost handle, a remaining edit lock or a WindowMaker process that outlives its driver as unsafe. It never retries the crashed editor or removes the lock to open it again.

1. Stop launching native applications. Preserve the task, failed tree, backup and both profile records. Close the lab clients normally. Check any pending alarm cache before stopping the lab logger. Keep production systems out of this procedure.
2. Poll the owning status tool until the profile is released. Resolve ownership of any edit lock before continuing. If a native edit reports `unknown_after_server_restart`, use `restore_backup` as described above. Keep the restored copy unchanged pending review. An affected export or test copy without a backup remains ineligible for native reuse. Start a fresh copy after recovery.
3. Review the recorded `program`, `reason`, `exit_hex` and the vendor diagnostics. Check the original application selection and resolve the cause on the isolated system. Verify correct operation on a known-good disposable application. A clean exit, elapsed time or changing input values alone cannot prove that the alarm engine recovered.
4. Use the local command below from the owning workspace after completing the checks. The 37 MCP tools cannot clear incidents. The command checks the incident ID, profile reservation, previous `ApplicationDirectory`, running clients including Alarm DB Logger and its manager, and any required task ownership, restored application and backup hashes. A failed check keeps the block in place. Preserve an unreadable `%LOCALAPPDATA%\Wonderware\.windowmaker-mcp-incident.json` for manual diagnosis.

For a non-viewer incident, replace the placeholder with the current incident ID.

```powershell
intouch-mcp --workspace C:\MCP\lab --allow-native --recover-native INCIDENT_ID --confirm-lab-checks
```

#### WindowViewer and live alarm evidence

The MCP tools do not start WindowViewer or watch unrelated processes. Lab programs that launch `view.exe` through `native.launch` must poll the returned process until it exits. A nonzero polled exit records a viewer incident. For a viewer started separately, record the observed exit code (for example `0xC000041D`) or the symptom `frozen` after settling any pending native task.

```powershell
intouch-mcp --workspace C:\MCP\lab --allow-native --report-viewer-failure frozen
```

Use a fresh disposable, memory-only application in an isolated lab. Observe one inactive alarm, trigger it, acknowledge it while active and return it to normal. Capture the three native history entries for that occurrence. Close the lab applications and verify the profile selection. Supply a local JSON file with the current `incident_id` and the following fields.

| Field | Required observation |
|---|---|
| `samples` | Four rows in observation order. Each row contains four integer bits in order, `[condition active, Alarm, Ack, UnAck]`. Read the flags independently from the live tag. |
| `history` | Three objects with `alarm_id` and `event` copied from native history. The occurrence ID must match across the `ALM`, `ACK` and `RTN` events in that order. |

```powershell
intouch-mcp --workspace C:\MCP\lab --allow-native --recover-native INCIDENT_ID --confirm-lab-checks --alarm-proof C:\MCP\lab\cycle.json
```

These are operator-supplied observations. The command checks their consistency and incident ID. It cannot authenticate their origin, independently observe the live system, or establish that every alarm works. It never queries SQL or restarts services. In a 17.3 lab run after a forced viewer exit, both inputs followed their intended sequence while alarm flags remained frozen. A successful restart and intact historical data were insufficient evidence of recovery.

Before assigning a cause, [compare the same operation with and without the MCP](windowviewer-recovery.md#how-to-isolate-the-cause). Keep the incident open while evidence is incomplete. A restart interval is never a clearance criterion.

## Synthetic validation campaigns

Run the focused integrity tests from the repository root with the test dependencies installed.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_integrity.py tests/test_reliability.py tests/test_transaction_safety.py tests/test_session_integrity.py tests/test_native_recovery.py
```

These tests use temporary applications, a temporary profile for native simulations and a real stdio session. A subprocess exits abruptly before and after each directory rename during application and undo. Other cases inject disk-full errors, truncated files, late changes, invalid task states, delayed WindowMaker shutdown and incomplete tag exports. They check the final application fingerprints and whether further edits are blocked when recovery is ambiguous.

These checks cover process interruption on a running operating system. Storage failure, power loss and vendor runtime compatibility require separate validation. Keep independent backups. On an isolated test installation, check that a saved window of each type opens with the intended behavior. The offline writer uses the same type codes as the existing header editor and reader. Older builds could interchange `Overlay` and `Replace` when creating windows. Review existing windows before relying on their behavior. The server does not migrate them automatically.

With the test dependencies installed, run a short campaign from the repository root.

```powershell
.\.venv\Scripts\python.exe -B scripts\audit_campaign.py --cases 36 --hours 1
```

The default campaign runs up to 14,400 cases over six hours. It uses synthetic 10.5, 10.6 and 17.3 projects. Each case edits a working copy, rereads the result, checks the report, tests navigation protection and restores a backup. It never starts InTouch.

To replay one batch directly with pytest, set `INTOUCH_AUDIT_FIRST` to the first seed and `INTOUCH_AUDIT_SIZE` to the number of cases (1–100). Run `tests/test_report_campaign.py` and clear both variables when you finish. The campaign script sets them automatically for each batch.

Logs and `state.json` live in `work/mcp-audit/campaign/`. Create an empty `PAUSE` file there to stop between batches. Remove it and repeat the command to resume. Elapsed time accumulates across runs. Inspect `last_log` after a failure. The `versions` list records code fingerprints. If code changes during a batch, the batch remains pending for the next run.
