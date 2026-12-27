# GTNH Save Inspector v1.4.0

Read machine state from **GT New Horizons** saves, ZIP backups or a running game. Supports Minecraft 1.7.10 with bundled GTNH 2.8.4 and 2.9.0 profiles. The inspector leaves game saves unchanged.

[中文](README.md) · [GUI tutorial](#gui) · [AI and CLI](#ai) · [All commands](#commands) · [参数手册](README_zh.md)

## Try it

From the project root, use Python 3.9 or newer. Offline checks and the browser UI use the standard library.

```powershell
python -m gtnh_save_inspector --version
python -m gtnh_save_inspector --no-config check --world tests/fixtures/world --machine 15410 --expect-count 1 --require-field max --expect "progress>0" --json
```

The bundled world should give `PASS`. Look in `evidence.machines` for the Eye of Harmony at `1,49,1` with progress `29178/39850`.

For the short command, run `python -m pip install -e .`. You can also replace `gtnh-inspect` below with `python -m gtnh_save_inspector`.

<a id="gui"></a>

## GUI tutorial

Run `gtnh-inspect gui` or double-click `launch-gui.cmd` on Windows. Use `--browser` to open a browser. For a native window, install `python -m pip install -e ".[gui]"`. Switch languages using the top-right button.

### 1. Select a world

Under **Worlds**, enter a saves directory, instance, world or ZIP. Click **Scan**, then select a card. Try `tests/fixtures` and choose `world`.

Browsing leaves saved defaults unchanged. Use **Settings** to save a default world for future launches and CLI queries.

![Worlds tab with the bundled world selected](docs/images/gui-world-en.png)

### 2. Find a machine

Under **Machines**, enter `overworld` in **Dims** and `progress>0` in **Filter**. Click **Scan**. The example has three multiblocks.

- Separate dimensions with commas. Quote a name containing a comma, as in `"alpha,beta", DIM1`.
- Select a row for details. **Raw NBT** previews one chunk. Use `show --strict` to verify a unique position.
- Search by name, numeric ID, field path or coordinates. Try `15410` or `stored.fluid.hydrogen`. Click **PROGRESS** or **TOTALRUN** to sort the results.
- Check **Include machines/hatches/buses** to include single blocks and pipes.
- Click **Capture snapshot** for a later comparison. **Copy scan command** gives you a PowerShell command to share with an AI.
- If some chunks were skipped, turn off **Fast scan** and scan again before saving. Skipped chunks can affect positive counts too.

![Three machines with progress and shutdown details for the Eye of Harmony](docs/images/gui-scan-en.png)

### 3. Compare two snapshots

In **Snapshots & Diff**, paste the paths to [`examples/before.json`](examples/before.json) and [`examples/after.json`](examples/after.json). Click **Import** after each path. Select the older snapshot as A and the newer one as B. Use full paths if you launched from another directory.

Click **Diff**. Check coverage, then select a change to see both historical records. Reading current NBT fetches fresh data from the selected world. You can also import a CLI report to review a verdict. Import its snapshots separately.

A missing key and a present `null` have distinct labels. The table and copied summary show `["n.k"]` for a literal key and `n.k` for a nested value.

![Two changed machines with field paths, values and deltas](docs/images/gui-diff-en.png)

The demo shows two changed machines. The Eye of Harmony gained 200 progress ticks and 1000 hydrogen. Keep the dimensions and filters the same for your own comparisons.

### 4. Inspect a running game

Enter a world first. With JDK 11+ available, open **Live probe**, click **Find game** and confirm the PID. Enter the machine class and numeric dimension, then click **Connect**. Click **Stop** when done.

The probe sees loaded chunks only. Use block X and Z for **Inspect chunk**, or X, Y and Z for **Inspect TE**. Starting a new probe or inspecting a single point may take over a watch on the same PID.

Alerts retain the latest matching values and coordinates. Reconnect to apply a profile change.
Use `hatch,15410` to track hatches and machine ID 15410 together. Check `scope.missing_dims` for unloaded dimensions and `scope.failed_dims` for read failures.

![A live sample in dimension 180 showing progress 25/60](docs/images/gui-live-en.png)

This example uses the real probe with a simulated machine in an isolated JVM. Use your own PID and coordinates.

**Settings** controls paths, profile, language and theme. Preview workspace cleanup before removing temporary logs. Saved snapshots and CSV files are retained.

<a id="ai"></a>

## AI and CLI

Example task for an AI agent

> Use the CLI to check `tests/fixtures/world` at `1,49,1` in the overworld. Expect one machine with ID `15410`, positive `progress` and a recorded `max`. Save a snapshot and a verdict report. Return the observed values and file paths. Explain any missing evidence.

Start with the command description and the machine's fields. Use small summaries for discovery and save full snapshots for review.

```powershell
gtnh-inspect capabilities --command check --json
gtnh-inspect machines --query 15410 --profile 2.8.4 --schema --field progress,max --json
gtnh-inspect --no-config scan --world tests/fixtures/world --profile 2.8.4 --group-by machine --out before.json --strict --json
gtnh-inspect check --snapshot before.json --dim 0 --pos "1,49,1" --machine 15410 --expect-count 1 --require-field max --expect "progress>0" --report check.json --json
```

- Look in `capabilities` for each command's `output` and any option dependencies in `requires`.
- Pass an argument array. Supply a single-value option once, including aliases such as `--machine` and `--mte`. Repeat `--where`, `--expect` or `--dim` as needed.
- Use one decimal ID per offline `--machine`. Live sampling accepts comma-separated alternatives. A catalog entry marked `compatibility_only` has common fields only.
- Use `--no-config` to ignore saved defaults. Use `--profile auto` to detect the pack for this run.
- Select targets with `--where`. Test every target with `--expect`. Filtering on the expected value hides failing rows.
- For a bounded area use `--box "1,49,1,3,64,3"`. Use `--pos="-5,67,101"` for negative coordinates.
- Use `--count` or `--summary` for short replies. Start paging with `--offset 0 --limit 20` and follow `page.next_offset`. If `page.restart_offset` is present, discard the early result and restart at offset zero.
- To check counts, use `check --world` with `--machine ID` or `--all`. For `target_not_covered` or `unverified_chunks`, recapture the target with `scan --strict --out`.
- Browsing can skip chunks. Offline assertions and scans with `--strict`, `--report` or `--out` disable the GT marker prefilter and check placement across the selected dimensions. Caps still apply.
- Parse stdout and stderr separately as UTF-8. `--json` returns one document. `--jsonl` emits one record per line on `scan`, `diff` and `probe watch`. With `--safe-integers`, follow `integer_paths` in scan and diff results, groups, individual rows, point queries and reports. Only convert tagged strings. Snapshots saved with `--out` retain full integers.
- Use `--max-changes 0` to require zero changes. `--strict` requires comparable coverage. A machine entering or leaving a `--machine` selection at the same position counts as a change even when its fields stay equal.
- `fields.level` selects the business field `level`. Use `fields.fields.level` for the literal key `fields.level`. Omit underscores and thousands separators in numbers. Write exponents in full (`1e+3`) and quote numeric-looking text.
- For mixed data under `extra`, `raw`, `stored` or `storedEntries`, text equality matches only literal text. Byte arrays and objects keep their own types.
- Compare scalar values. Use `--pos "1,49,1"` for coordinates, `mID=15410` for an ID, and `inventory.itemCount>0` for an item count. Do not compare an entire list or object to a scalar.
- Supply one predicate per option. Repeat `--where` or `--expect` for AND. Use `true` and `false` for flags. A type mismatch cannot prove inequality or an empty selection.
- `chunk_modified` is row metadata. Use `fields.chunk_modified` to select or mask a machine field with the same name.
- A live match needs a valid row and a fresh sample. A later good sample can still prove a hit. A single hit does not establish complete coverage.
- Keep the original `--machine` when narrowing a capture. One ID may cover only part of a JVM class. A repeated name filter alone cannot establish coverage for another ID.
- `--dim 0` and `--dim overworld` address the root. Use `--dim ./0` or `--dim ./overworld` for literal children. Request nested folders explicitly, such as `--dim Mods/DIM1`. A predicate like `--where dim=DIM1` matches the exact label.
- Preserve both writer versions. The older one governs replay. Unknown versions cannot certify a pass. If `recorded_dims_only` appears, rescan the world for a total across all dimensions.
- If `scope.reasons` or `comparison.reasons` includes `legacy_*_unverified`, recapture the original inputs. Older files can lack evidence for filters, inventory, dimensions, byte arrays or numeric types.
- `preview_kinds` distinguishes truncation hints from real keys. `byte_paths` identifies byte arrays relative to a row’s `fields` or a check example’s `values`. For `--group-by`, paths start with `value` in the group object. A hex object can also be ordinary user data.
- `comparison.legacy_boolean_fields` compares recorded states only. Earlier writers saved several nonzero numbers as `true`. With `comparison.preview_equality=legacy-representation` a hidden `1.0` can differ from `1`. Recapture both inputs to check the original flags or compare hidden numbers by value.
- Grouping includes `preview_hashes`. Check for `unverified_members` on incomplete upgrade groups. If `comparison.preview_unverified` is positive, recapture both snapshots with the same version. Field masks for type and omission changes must resolve to the actual field.
- Check research completion with `computationRemaining=0`. For live decimal readings such as `{"$decimal":"1.000000000000000001"}`, use the numeric field directly in predicates. See the [live probe guide](docs/live-probe.md).
- Use distinct paths outside the game save for each run. Argument errors return 2 and `report_written: false` on the JSON error stream. Discard any earlier report at that path. Read `status`, `reason`, `scope` or `comparison`, and `evidence` from the current run.
- Wait for the process to exit. For assertions, require both exit 0 and a `PASS` verdict. A pipe can fail after stdout has delivered the verdict.

| Exit | Verdict | Action |
|---|---|---|
| 0 | `PASS` | Record which conditions passed |
| 1 | `FAIL` | Show the expected value and the failing sample |
| 2 | `ERROR` | Read stderr and correct the input or environment |
| 3 | `INCONCLUSIVE` | Check coverage and collect the missing evidence |

These verdicts apply to `check`, assertions on `diff` and `probe watch --require-match`. Queries can return zero rows. A normal `scan` or `diff` may return `PARTIAL` with exit 0. Use `--strict` or `--report` to require complete coverage. `probe find` returns 1 if no game is found.

### Compare saved state

```powershell
gtnh-inspect --no-config scan --world tests/fixtures/world --profile 2.8.4 --summary --out after.json --strict --json
gtnh-inspect diff --a before.json --b after.json --allow-field progress,totalRun --max-changes 2 --summary --report diff.json --json
```

Check `comparison.status` first. Incomplete coverage can leave rows in `unobserved`. A drop in progress can mean a recipe finished. Also check runtime, recipe and shutdown state.

### Wait for a live condition

Run `gtnh-inspect probe find --json` first. If `auto` reports `ambiguous_pid`,
match `candidate_pids` to the instance and pass the correct PID explicitly.

```powershell
gtnh-inspect probe watch --pid auto --dim 180 --machine MTEEyeOfHarmony --until "progress>0" --require-match --samples 10 --timeout 30 --jsonl --history samples.jsonl --save last.json --report watch.json
```

The CLI stops at a match. The last sample can also be saved when a condition is missed, so read the verdict. GUI alerts keep watching.

<a id="commands"></a>

## All commands

Prefix each command with `gtnh-inspect`. Append `--help` for options or use `capabilities --command "probe watch" --json`.

| Command | Purpose |
|---|---|
| `capabilities` | Discover arguments, formats and exit codes |
| `worlds` | List saves, backups and dimensions |
| `machines` | Look up machine IDs, names and fields |
| `show` | Read decoded fields at one position |
| `dump` | Preview raw NBT at one position |
| `scan` | Select, group, page or export machines |
| `check` | Assert counts, required fields and values on a world or snapshot |
| `diff` | Compare two snapshots and test allowed changes |
| `probe find` | Find game processes |
| `probe worlds` | List loaded worlds and machine counts |
| `probe dump` | Take one live sample |
| `probe watch` | Stream samples, log history or await a condition |
| `probe chunk` | Check a chunk's loaded state, dirty flag and entity count |
| `probe te` | Inspect a block entity, fields and inventory |
| `probe stop` | Request a probe stop for a PID |
| `gui` | Open the graphical interface |
| `config path` | Locate the settings file |
| `config show`, `config list` | Read saved settings |
| `config set` | Set a default |
| `config unset` | Remove one default |
| `extractors` | List extractors and installed profiles |

## Further reading

[Profiles and machine fields](docs/extractors.md) · [Live probe](docs/live-probe.md) · [GUI API](docs/gui.md) · [Plugins](docs/plugins.md) · [Privacy](docs/privacy.md) · [MIT license](LICENSE)

Run `python -m unittest discover -v` and `python scripts/ci_offline.py` for local checks.
With JDK 11+, use `python scripts/check_live_fixture.py` to test the probe on simulated machines without starting Minecraft.
