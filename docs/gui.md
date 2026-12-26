# GUI

[中文图解](../README.md#gui) · [Illustrated tutorial](../README_en.md#gui) · [CLI reference](../README_zh.md)

On Windows, `gtnh-inspector-launcher.pyw` (or the desktop shortcut) provides a small
launcher with native/browser modes, a log view and a clean stop button; `launch-gui.cmd`
is the same thing with a visible console. Both use `.venv` when present.

`gtnh-inspect gui` starts a local HTTP server (127.0.0.1 by default, random port, per-run token)
and opens the interface. If `pywebview` is installed it opens a native window (WebView2 on
Windows, other platform backends elsewhere); otherwise it falls back to the default browser.

```bash
gtnh-inspect gui                 # native window if pywebview is installed, else browser
gtnh-inspect gui --browser       # force the browser
gtnh-inspect gui --port 8765     # fixed port
gtnh-inspect gui --browser --no-open   # only print the URL (browser mode)
```

Use `gui --profile 2.8.4` to pin this session or `gui --profile auto` to detect the pack.
Settings saved while an override is active apply on the next launch.
With `gui --no-config` preferences last for this session. Manual exports remain in the
persistent workspace unless you choose a different export directory.

## Optional native window

The browser mode has **no extra dependencies**. A native window needs the optional extra:

```bash
pip install -e ".[gui]"          # pywebview (+ pythonnet on Windows), uses WebView2
```

Windows 11 ships the WebView2 runtime; on older systems install the Evergreen runtime from
Microsoft. If pywebview/WebView2 fails, the tool automatically falls back to the browser.

## Tabs

| Tab | What it does |
|---|---|
| Worlds | scan a saves/instance directory, list worlds and backup `.zip` files |
| Machines | scan, search, sort, page through results, read raw NBT, export CSV or a snapshot |
| Snapshots & Diff | import snapshots or CLI reports, compare coverage and values, review both historical records |
| Live probe | find a PID, stream samples or changes, set alerts, save a frame and inspect a chunk or TE |
| Settings | default world/saves/pid/java, machine profile, language (zh/en), theme, config path |

On Machines, click `PROGRESS` or `TOTALRUN` to cycle through sort orders.
Search and sorting apply across result pages. Changing a table filter leaves the
scan and its exports intact. Copy a command to repeat the underlying operation in PowerShell.
The clipboard form accounts for native argument quoting on Windows PowerShell
5.1 and PowerShell 7. Programmatic callers should pass an argument array directly.
Search includes numeric machine IDs and nested field paths. A duplicate position
blocks a raw NBT lookup because the selected row is ambiguous.

Snapshots are ordered by capture time. A defaults to the older capture and B to
the newer one. Check these choices for legacy captures with identical timestamps.
The GUI uses file modification times as a fallback. Changing comparison inputs
clears stale results. A late response cannot replace a newer comparison.
The GUI requires two distinct files. If a selected file disappears, select a
replacement before comparing again. Exporting a scan later keeps its capture time.

Select a change to review field paths, values and numeric deltas. For a partial
comparison, single-sided observations are hidden by default. A current NBT or
live TE lookup reads a new observation. The A and B panels remain historical.
Importing a CLI report displays its verdict. Import referenced snapshots separately.

## API

For automated tests, use the CLI and its exit codes. The GUI exposes these local endpoints.

```
GET  /api/version                 GET  /api/worlds?dir=&preferred=
GET  /api/config                  POST /api/config
GET  /api/machines?profile=        (machine catalog + installed profiles)
POST /api/jobs/scan               GET  /api/jobs/{id}
POST /api/jobs/{id}/cancel        GET  /api/entry?world&dim&pos
POST /api/export                  GET  /api/snapshots
POST /api/snapshots/import        POST /api/diff
GET  /api/snapshots/entry?path=&dim=&pos=&revision=
GET  /api/workspace               POST /api/workspace/clean
GET  /api/download?name=          GET  /api/download?path=&revision=
GET  /api/probe/find              POST /api/probe/connect
GET  /api/probe/state             POST /api/probe/stop
POST /api/probe/save              POST /api/probe/chunk
POST /api/probe/te
```

Use the launch URL token in `X-GTNH-Token` or `?token=`. Keep it private.
`/api/download?name=` serves workspace files. `/api/download?path=` accepts registered
snapshots and supported files in configured export directories.

`POST /api/snapshots/import` takes a JSON object with `path`. Pass registered paths
as `a` and `b` to `POST /api/diff`. Its `revisions` identify the compared files.
Supply the corresponding `revision` on each historical entry request, with `dim`
and `pos=x,y,z`. Send the same revision when downloading a snapshot. A changed
file returns 409. Refresh and compare again. The GUI sets `require_distinct`
on comparison requests to prevent accidental self-comparison.

Snapshot and CSV export folders can be configured in Settings. A blank value uses the
persistent GUI workspace. Choose a folder outside the world directory.

"Include machines/hatches/buses" also lists single machines, hatches, buses and pipes. By
default only multiblock controllers are shown, because a save contains hundreds of pipes and
cables that are rarely interesting.

Settings -> "Machine profile" pins a pack version (`2.8.4`, `2.9.0`, ...). Leave it on
"Auto (detect from save)" to try the exact GregTech version in Forge's mod list and
then the saved machine fields (see [profiles](extractors.md)). The detail
pane reuses the scan's decision, even if a limited scan ended before a pack could
be selected. `GET /api/entry` accepts a pack in `profile` or `profile=unresolved`
for that per-machine fallback. The machine selector
lists every machine of the installed profiles, with its category, so `MTEEyeOfHarmony` or a
display name can be typed directly.

The live connection keeps its original profile until you reconnect. An alert
retains the most recent hit, including values and coordinates, while monitoring
continues. The CLI equivalent with `--until` stops on a match. Saving a live frame
checks its identity. After stopping, the last frame can still be saved.

The GUI is monochrome by default (light: white/black, dark: black/white). The online probe
machine-class field is an editable datalist: built-in common classes plus classes seen in scans
and live samples; free text is accepted, and an unmatched value is allowed (the watch simply
shows zero rows). Changing a live parameter takes effect only after clicking Connect again;
the running watch is not auto-restarted.

When a stop is slow, the live tab keeps polling and shows `stopping` until the
sampler acknowledges the request or the game exits. If file locking prevents
a one-shot inspection from sending its stop request, polling retries the
write. Connecting or inspecting during this interval returns HTTP 409. An
interrupted inspection also returns 409 if a newer probe took over, leaving
the new sampler in control.

Switching saves or starting a new scan clears the previous selection.
Results that arrive late from an older scan or detail request are discarded.
Cancellation also works while the server is still creating the scan job.

Use Settings to save default paths. Scanning and browsing change only the
current selection. A saved default world can live outside the saves directory.
The GUI binds to `127.0.0.1` by default. Exposing it with `--host` still requires the token.

## Workspace

The default workspace is `gui-workspace` beside the configuration file. Startup
keeps the 100 most recent eligible temporary probe files and logs. Saved snapshots,
CSV exports and active sessions are excluded from cleanup. Refresh scans the
workspace and the selected snapshot directory for saved snapshots.

Open Settings to preview cleanup. The API sequence is `GET /api/workspace`
followed by `POST /api/workspace/clean` with `{"keep":0,"revision":"…"}`.
Use the revision from the preview. A changed candidate list returns 409.

## Tests

```bash
python -m unittest discover -v      # includes tests/test_gui_api.py
python scripts/gui_smoke.py        # headless API smoke, CI-safe
```

The native window path is verified manually with `pywebview` (page load, worlds, scan, detail,
snapshot/download, diff, settings/theme). `tests/frontend_smoke.mjs` runs a headless jsdom
smoke test (world → scan → detail → language switch → theme) in CI.
