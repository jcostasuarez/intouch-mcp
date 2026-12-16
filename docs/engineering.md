# Engineering guide

Use the [quick start](../README.md#quick-start) to connect a local project. This guide covers how to review edits, decide when a native tool is needed and recover a working copy.

## Start with a saved application

1. Save the application and make sure its files are stable. Run `inspect_project` on a configured source folder. Check the detected release, window inventory, scripts and repository warnings.
2. Run `create_working_copy` with the source path. Save its `copy_id`. The active application lives under `copies/<copy_id>/app` in your workspace.
3. Check `get_capabilities`. If the client configuration includes `--offline-only`, native operations remain blocked even when `--wm-exe` points to a valid installation.
4. Export a window report or tag dictionary from the copy before planning edits that depend on those exports.

The server checks `app.ver`, `vers_res.inf`, `INTOUCH.INI` and the version record in saved windows. A conflicting version, duplicate window identity, missing file or inconsistent title can block edits. Save a consistent source in the appropriate InTouch version before creating a new copy.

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
| Update application settings | `read_configuration` → `update_configuration` | Use the returned integer ranges. Review changes first because the update writes directly to the copy. |

### Windows and navigation

A `replace` action rebuilds the window from the supplied screen specification. It can remove existing wizards, symbols, bitmaps, polygons or links absent from the new design. For a small edit, change the individual objects instead.

Plans track the number and identity of show/hide destinations, including buttons in groups. Remove links before deleting their destination. Renaming a window preserves links that identify it by number. Review startup settings, external references and scripts that use the old name. A missing literal target in a new script blocks the edit. Test computed destinations at runtime.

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

A tag patch must pass `test_tag_changes` for the same patch and working copy. A failed test invalidates an earlier pass. If the dictionary changes, export it again and prepare a new patch. Read-only queries return saved results. Poll `get_engineering_status` to advance a native verification.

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

Native report verification checks process completion, the application page, the index, window pages and PNGs. It recognizes the observed 17.3 print format, including database sections, trailing HTML line breaks and non-interlaced PNGs. After a restart, `native_verification.exit_confirmed` can be `false` when the exit code is unavailable. Review the output manually in that case.

## Prepare, apply and compare

Keep the workspace private and separate from every source project. The server rejects overlapping folders, redirected paths and filesystem links in copies. An operating system lock serializes writes from servers sharing a workspace. Leave enough space for a complete candidate application and prior versions.

Engineering plans store SHA-256 fingerprints of the plan and the working tree, including caches. If anything changes, prepare a fresh plan. Fingerprints help detect accidental changes. Anyone who can rewrite both files and fingerprints can defeat those checks.

For an offline patch, the server records `tasks/<task_id>/task.json`, edits a temporary candidate and verifies the result. It checks that unrelated files did not change and reports `changed_files`. Publication moves the old application into the task's `backup` folder and the verified candidate into `copies/<copy_id>/app`. A mismatch triggers recovery. Review the result with `compare_working_copy`.

`update_configuration` backs up `INTOUCH.INI` separately as `INTOUCH.INI.backup-*`. Restoring an earlier application backup can also undo later configuration edits.

## Native operations

Only enable native operations on an isolated Windows engineering system. Remove `--offline-only` from the client configuration, set `--wm-exe` if necessary and restart the server. Keep the workspace path short. Native application paths must fit the 114-character limit and use ASCII. Avoid commas, double quotes and `-l` in the path.

Close WindowMaker, WindowViewer, Application Manager, DBDump, DBLoad and the IDE before starting native tasks. Desktop automation requires an interactive session and registered controls. The UI driver is mapped only for WindowMaker 10.5. If elevation is needed, `allow_elevation=true` permits the normal Windows UAC dialog. The user must approve it.

- DBLoad writes tag changes to the working copy. DBDump verifies the result. These operations run without opening WindowMaker.
- Missing `tagname.x`, unsupported QuickScript, parameterized QuickFunctions and some XML imports can require native tools. Check the planned execution mode and `offline_create_reasons`. After XML import, inspect the report for missing objects and unresolved links.
- Native tasks edit the working copy directly after backup. The server must be able to redirect and reread `ApplicationDirectory` in Wonderware's `win.ini`. Keep other InTouch applications closed until polling finishes and the setting has been restored.

For an end-to-end native test, use a disposable test application on a prepared machine. This command can run DBLoad and request elevation.

```powershell
.\.venv\Scripts\python.exe scripts\engineering_smoke.py --project "C:\InTouch\Demo" --workspace "C:\MCP\native" --allow-elevation
```

## Recovery and cleanup

**Interrupted offline task.** The two directory renames during publication are separate. If `app` disappears, preserve the entire workspace. Use `list_working_copies` to find the copy and task, then call `get_engineering_status`. For `staging`, `publishing`, `restoring` or `rolling_back`, recovery checks the available copies and their fingerprints. Keep both directories for inspection if the result is ambiguous.

**Interrupted native task.** The server stores a recovery record in `%LOCALAPPDATA%\Wonderware\.windowmaker-mcp.json` before redirecting `win.ini`. While it is pending, other workspaces under that profile cannot start a native task. Close InTouch, enable native operations in the owning workspace and poll `get_engineering_status` or `get_import_status` for a legacy import. The server restores the prior path only if the task's copy is still selected. Keep the recovery record until the operation finishes. A DBLoad task marked `unknown_after_server_restart` requires restoration of the verified backup before further editing.

**Undo a completed task.** Work from newest to oldest. `restore_backup` checks the backup fingerprint and ownership record. If it returns `confirmation_required`, review the affected files with the user. After approval, repeat the call with the exact `expected_current_sha256` from the preview. The confirmation expires if the copy changes. The displaced copy remains in `replaced_app`. Older backups without ownership records need manual review.

**Damaged history.** Check `task_errors`, `incomplete_copies` and `free_mb` in `list_working_copies`. Missing or corrupt task records can block writes to the affected copy or the entire workspace if the owner is unknown. Preserve damaged folders for inspection. `discard_working_copy` also removes associated backups, patches and tasks. Confirm before discarding.

## Synthetic validation campaigns

With the test dependencies installed, run a short campaign from the repository root.

```powershell
.\.venv\Scripts\python.exe -B scripts\audit_campaign.py --cases 36 --hours 1
```

The default campaign runs up to 14,400 cases over six hours. It uses synthetic 10.5, 10.6 and 17.3 projects. Each case edits a working copy, rereads the result, checks the report, tests navigation protection and restores a backup. It never starts InTouch.

To replay one batch directly with pytest, set `INTOUCH_AUDIT_FIRST` to the first seed and `INTOUCH_AUDIT_SIZE` to the number of cases (1–100). Run `tests/test_report_campaign.py` and clear both variables when you finish. The campaign script sets them automatically for each batch.

Logs and `state.json` live in `work/mcp-audit/campaign/`. Create an empty `PAUSE` file there to stop between batches. Remove it and repeat the command to resume. Elapsed time accumulates across runs. Inspect `last_log` after a failure. The `versions` list records code fingerprints. If code changes during a batch, the batch remains pending for the next run.
