# WindowViewer restart results and fault isolation

**InTouch 2017 Update 3 (17.3.000) · 17 December 2026 · One isolated Windows VM**

All four timed restarts produced correct **new** alarm cycles. None of the eight pending occurrence IDs appeared in the local history snapshots after reopening. A separate trial with Alarm DB Logger running produced frozen alarm flags. The available comparisons do not establish a defect in either the MCP or InTouch.

Keep three questions separate when investigating a restart.

| Question | Evidence to check |
|---|---|
| Did the saved application change? | Compare the application immediately after the forced exit with the same directory after a normal shutdown. Inspect each changed file. Check the original template and the user profile separately. |
| Is the alarm engine processing new conditions? | Match live input values and independent `Alarm`, `Ack` and `UnAck` flags to new native history events for each occurrence. |
| What happened to earlier occurrences? | Follow the pre-exit IDs in each store. An empty local snapshot cannot establish acknowledgment, return to normal or deletion from a persistent store. |

## What ran

The lab used disposable copies of a single five-tag memory application. The MCP had invoked WindowMaker through `apply_window_changes` to create the panel. During the four timing trials a separate Python controller reserved the profile with `native.pin_application`, started `view.exe` directly and restored the profile after exit. The server exposes no WindowViewer launch tool. The template and profile handling still involved MCP code, so these trials lack a fully independent native control.

The [native launcher](../src/intouch_mcp/native.py) can record an incident when its viewer wrapper observes a nonzero exit. The timing trials started the process outside that wrapper. The [recovery validator](../src/intouch_mcp/recovery.py) checks operator-supplied evidence. Neither the deliberate termination nor the controller's file comparison was a decision by that validator.

For each delay the controller started from a fresh copy, verified two pending alarms, closed the history reader and deliberately terminated only the identified lab viewer. It preserved a copy of the interrupted files and reopened the same directory with its caches intact. No Alarm DB Logger or SQL connection participated in the timing trials. The controller checked the profile separately from the application's `intouch.ini`.

### Timed restarts

Windows process exit and creation times define the restart interval. The first sample delay starts at the second process creation and includes manual panel selection. Each row represents one completed trial.

| Target | Measured interval | First sample after launch | Matching cycle samples | Matching history events | Old IDs seen |
|---:|---:|---:|---:|---:|---:|
| 30 s | 30.002451 s | 555.98 s | 96/96 | 144/144 | 0/2 |
| 60 s | 60.002478 s | 9.37 s | 96/96 | 144/144 | 0/2 |
| 120 s | 120.001820 s | 11.34 s | 96/96 | 144/144 | 0/2 |
| 300 s | 300.001812 s | 8.18 s | 96/96 | 144/144 | 0/2 |

In the 30-second case, selection took longer than the controller's eight-minute wait. A second observer finished sampling the same viewer process. An earlier 300-second attempt stopped before relaunch and is excluded. The completed five-minute trial used a fresh copy and a new forced exit. These measurements cannot identify a minimum safe delay or establish when the alarm engine first became ready.

Before termination, `LabValue` was 170 (high limit 120, priority 325) and `LabControl` was on (priority 450). Both occurrences were `UNACK_ALM`. Each reopened panel started at 25 and off with normal flags. The initial local query returned zero records. The reader queried `\InTouch!$System` at priorities 325–450 using the vendor history client. The lab checked query, snapshot and disconnect results as well as record counts.

For each of 24 cycles per trial, the panel sampled both tags every 500 ms. The expected bits below apply to **each** tag. Check the flags independently of the input expression.

| Phase | LabValue | LabControl | Alarm | Ack | UnAck | New event per tag |
|---|---:|---:|---:|---:|---:|---|
| Normal | 25 | 0 | 0 | 1 | 0 | None |
| Active and pending | 150 | 1 | 1 | 0 | 1 | `ALM` |
| Acknowledged while active | 150 | 1 | 1 | 1 | 0 | `ACK` |
| Returned | 25 | 0 | 0 | 1 | 0 | `RTN` |

The four trials yielded 384 matching cycle samples and 576 transitions for 192 distinct new occurrences. The check grouped events by tag and occurrence ID and verified order, timestamps, states, raw values, limits and priorities. Each reopened viewer exited with code 0. The lab restored the original profile bytes and verified the source template.

### The five-minute file difference

The strict **lab controller** check failed after the viewer closed and the profile was restored. It compared the entire application INI to a fixed reference. Of 32 application files, 31 matched the preserved post-fault copy byte for byte, including saved windows, tags and caches. Only `intouch.ini` differed.

| Setting | After forced exit | After normal exit |
|---|---:|---:|
| `WinFullScreen` | 1 | 0 |
| `WinLeft` | -8 | 78 |
| `WinTop` | -8 | 78 |
| `WinWidth` | 2570 | 1916 |
| `WinHeight` | 1244 | 900 |

Substituting only these five lines in memory reproduced every byte of the final file. The difference is consistent with saving window geometry. File hashes alone cannot identify the writer. Keep the original failure visible and investigate unexpected changes individually. The other three post-fault application trees matched their respective final trees.

An offline replay used the actual stdio server and a temporary copy of the preserved application. `compare_working_copy` reported equality initially, exactly these five configuration changes after the test supplied the final INI, and equality after the test put the original back. File hashes on both sides were unchanged across each comparison. This checks the comparison tool's behavior independently of the origin of the INI change.

### Separate observations with Alarm DB Logger

An earlier experiment used a private, disposable SQL database. The outcomes below come from saved evidence and are outside the timing table.

* After a **normal exit**, the new local snapshot was empty. All 146 SQL detail rows survived, including both unacknowledged activations. The empty snapshot also occurred without a forced exit.
* After a **forced exit**, a launch at about 23.8 seconds reported an already running viewer. A subsequent launch at about 95.84 seconds opened the panel. All 96 input samples matched, but both sets of flags stayed pending, giving 72 divergent samples. The other 24 samples coincided with the expected pending phase. The native query succeeded with zero new events. The 148 existing SQL detail rows were unchanged. There is no evidence that SQL received and discarded 144 events.
* A later control produced 144 matching events. The application copy, client startup order, elapsed time and connection setup varied. These differences prevent attributing the failure to the logger, the server or a particular vendor component.

## How to isolate the cause

**Proposed controls, still to be run.** Use an isolated snapshot, disposable local memory tags and no plant connections. Keep SQL and the logger out of the first comparison. Never terminate a production process or bypass a pending incident. Follow the [incident recovery procedure](engineering.md#native-incident-recovery) for any actual failure.

1. **Define one symptom.** Pick a file change, missing old ID, frozen flags, absent new transitions, abnormal exit or incorrect MCP result. Record the expected behavior and the first point where observation differs. Use a normal shutdown as the baseline for each symptom.
2. **Establish a native control.** Build a minimal equivalent application directly in WindowMaker, including the two alarm definitions and sampling sequence. Check the alarm settings and acknowledgment model with a native DBDump. Save a clean VM snapshot before starting any MCP process. Open the application manually in WindowViewer with no MCP server, Python launcher, MCP profile helper or MCP-generated files. Use a separate native observer for history and record the panel flags. First test a normal close, then use a separate disposable clone for the forced-exit case.
3. **Change one factor per comparison.** Restore the same VM baseline for each run. Hold everything except the selected factor fixed, including build, application path, user, display mode, startup order, reader, sampling times, cache policy and alarm stimulus. Use the same restart delay within each pair. Repeat in reversed order. Preserve each run's evidence before restoring the snapshot.

| Factor to test | Control | Change in the paired run |
|---|---|---|
| Copy operation | Ordinary file copy of the closed native template | Use `create_working_copy` offline. Verify identical relative paths and hashes before opening. Close the server and use the same manual launch. |
| Generated application | Panel and scripts authored in WindowMaker | Apply one equivalent change through the MCP. Compare the exported tag settings, saved scripts, object links and intended differences before the same manual launch. |
| Launch and profile | Same closed application and direct viewer launch | Use the same test launcher with only MCP profile reservation added. Test the process wrapper separately. Respect any recorded incident. |
| Window geometry | Close normally without changing the viewer layout | Change only window size or maximization. Record which process writes the application INI with a local file activity trace, if available. |
| Reader or logger | Check the panel against a native history display with the same local query | Compare a second reader under the same conditions. Test logger presence separately only in an isolated logging lab. |

### How to interpret a difference

Record the build and source revision, VM snapshot, operator actions, process times, exit codes and relevant Windows events. Capture file hashes before and after the operation, before opening the viewer, after interruption and after shutdown. Record the selected profile, tag values, flags, query status, priorities, occurrence IDs and timestamps. Keep raw traces, profiles and applications private.

| First divergence | Next check |
|---|---|
| The native control reproduces the symptom | The MCP is unnecessary for that reproduction. Check the native application, configuration and environment before assigning a vendor defect. |
| The MCP changes an unrelated file before the viewer runs | Repeat with a single operation on a fresh copy. Compare against the approved change list and record the first writer. A reproducible unintended edit isolated to the MCP operation warrants an MCP bug report. |
| Only the MCP-prepared application fails in the same manual launch | Revert one generated difference and retest. Reintroduce it on a fresh copy. If the symptom follows that change, inspect the generated artifact and reproduce it in WindowMaker. |
| The flags stay pending while values change | Check a native display and a second reader. If both show no progress, investigate the live alarm path. A successful query with zero records and a failed query are distinct outcomes. |
| Native events are correct but the MCP accepts inconsistent proof or rejects valid proof | Replay the exact sanitized evidence with the matching incident ID and all other recovery checks satisfied in an isolated test. Investigate the validator independently of the viewer. |

### Repeatable offline checks

From a development checkout with test dependencies installed, run the following in PowerShell.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_2017_lab_regressions.py::test_viewer_geometry_comparison_is_read_only tests/test_native_recovery.py::test_live_alarm_recovery_rejects_false_health
```

The first test injects the observed five settings into a synthetic 17.3 copy and checks that comparison preserves both trees. The second checks rejection of inconsistent recovery evidence, including frozen flags and missing history. Both run without a live InTouch application. Keep the [live alarm check](engineering.md#windowviewer-and-live-alarm-evidence) separate from these software tests. Never clear a native incident on elapsed time alone.
