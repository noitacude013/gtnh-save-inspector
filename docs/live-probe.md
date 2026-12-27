# Live probe

The live probe attaches to a **running GTNH client/server JVM** and samples machine state from
memory. It complements the offline inspector: offline answers "what is on disk", live answers "what
is in memory right now".

**v1.4.0** uses Agent 20 and protocol 21. [Command reference](../README_zh.md) · [GUI tutorial](../README_en.md#gui)

## Sampling budget and what gets sampled

`--max` limits the machines the JVM emits. The default filter uses the registered
multiblock IDs. An exact class filter skips other classes with the same ID before
counting rows. Auto mode also skips known registrations in a different category.
On a pinned pack, a conflicting class needs investigation and can produce
`identity_conflict`. The Python client checks the decoded category again.

The six category names work with `probe dump` and `probe watch`. For example,
`--machine "hatch,15410"` accepts hatches or the specified ID. Use `--all`,
`--machine all` or `--machine "*"` to select every category.

Prefer an ID or a registered name for repeatable checks. Other names match
the JVM's case-sensitive class prefix, class suffix or qualified name suffix.
For example, `MTE` and `EyeOfHarmony` match `MTEEyeOfHarmony`. Its package
prefix `tectech` and the middle fragment `EyeOf` do not match. A row saved
by `15410,tectech` can match only the ID. Replay uses `runtime_class` and
`runtime_full_class` to check each alternative. Recapture older snapshots
before asserting class fragments. A single ID may cover only part of a runtime
class. For example, both 15470 and 15473 can appear as MTEPipeData. Capture
the class directly or use an unrestricted sample before checking class-wide counts.

In protocol 21, `scope.class_id_prefilter` records that no extra instance of
the requested class's IDs was excluded. The reverse check uses
`scope.excluded_runtime_classes` to identify classes omitted by the JVM.
This list is absent at the row limit or above 512 distinct excluded classes.
Without sufficient coverage, a wider query returns 3 with `target_not_covered`.
Keep the original `--machine` when narrowing a capture. A row outside the
requested dimensions or in a reported missing dimension cannot trigger a watch.
Runtime class changes at a single position are visible in both CLI and GUI diffs.

Integer values retain their full precision. Use `--safe-integers` and
`integer_paths` in JavaScript. Protocol 21 represents Java `BigDecimal` as
`{"$decimal":"1.000000000000000001"}`. Compare the field directly, for example
`--until "extra.q>1"`. Missing fluid amounts and unreadable numbers make the
affected reading unavailable, including inside a truncated array. Recapture
older samples if the tool reports `legacy_number_unverified`.

When overriding `GTNH_PROBE_AGENT_JAR`, use the matching Agent 20 build.
The loader checks the manifest before attaching because older frames have
no reliable indication of the original numeric type.

Since protocol 19, the agent checks positions before filtering and capping emitted rows. It marks
conflicts with `duplicatePosition`. A saved entry carries `duplicate_position`.
These positions cannot prove a hit or a change. If a tile references an
unavailable optional class, the agent tries its inherited coordinates. If
those cannot be read, it logs the failure, marks the dimension incomplete
and continues with the other tiles.

If the tile ID, reflected ID or registered ID list disagree, the command
reports `identity_conflict`. The same applies when a known runtime class
contradicts the selected pack’s ID. Check the selected `--profile` and the raw sample.
The conflicting row cannot trigger a watch. A dump or a watch with no valid
witness returns 3 for this conflict. A valid witness can still prove a hit
elsewhere in a partial sample.

Each attach creates its own session inside the agent. Attaching again (a reconnect, or `probe te` /
`probe chunk` while a watch is running) invalidates the previous session, so a slow old sampler can
no longer append stale samples to the new output file or close it.

Fluid stacks are reported by `getName()` — the value Forge writes into a save — so a live fluid
matches the offline snapshot instead of differing only by `fluid.tile.` prefixes. Multiblocks that
keep their state in a small delegate object (`*Data`, `*Handler`, `*State`, ...) are expanded one
bounded level, so those machines have live fields at all; the expansion is namespace-gated and
capped, and can be turned off with `delegates=false` in the agent arguments.

## Requirements

- A **JDK 11+** `java` executable (the attach API lives in `jdk.attach`). The game itself may run on
  any supported Java version; GTNH 2.9.0 runs on Java 25.
- The attach helper tries the configured java first and then every other installed JDK 11+ (the
  full EXE bundles JDK 17), so a version mismatch on one runtime does not block the probe.
- The game must be running (ideally in a world; on the title screen there is no server and the probe
  reports `no-server`).

## Usage

To test the whole probe workflow without a game, run `python scripts/check_live_fixture.py`
from a checkout. Put both `javac` and `java` from a JDK 11+ on PATH. The script compiles
test doubles in a temporary folder, starts its own JVM and attaches the existing agent
only to that PID. It uses an anonymous save and checks that the sampler threads stop.

```bash
# one sample, then detach
gtnh-inspect probe dump --pid 12345 --machine MTEEyeOfHarmony

# stream samples every second until Ctrl+C
gtnh-inspect probe watch --pid 12345 --interval 1000 --timeout 0 --machine MTEEyeOfHarmony

# only print machines whose fields changed (with numeric deltas)
gtnh-inspect probe watch --pid 12345 --changes

# save a live snapshot and compare it with a backup
gtnh-inspect probe dump --pid 12345 --world saves/Horizon --save live.json
gtnh-inspect diff --a backup.json --b live.json

# what is loaded right now (per dimension, with machine-type counts)
gtnh-inspect probe worlds --pid 12345

# scope a sample to one dimension and raise/lower the machine cap
gtnh-inspect probe watch --pid 12345 --dim 180 --max 200 --changes

# include hatches/buses (fallback GTMachine entries)
gtnh-inspect probe dump --pid 12345 --dim 180 --all

# inspect a chunk or a single tile entity by coordinates
gtnh-inspect probe chunk --pid 12345 --dim 180 --x 104 --z 104
gtnh-inspect probe te --pid 12345 --dim 180 --pos 104,49,104

# stop watching when a filter matches (optionally save the matching machines as evidence)
gtnh-inspect probe watch --pid 12345 --dim 180 --machine MTEEyeOfHarmony --until "progress>30000" --save trigger.json
# (the saved snapshot keeps every field; --fields only trims console output)

# stop a probe that is still attached
gtnh-inspect probe stop --pid 12345
```

All probe commands accept `--java /path/to/jdk/bin/java` if the right JDK is not on `PATH`
(`JAVA_HOME` and `GTNH_PROBE_JAVA` are also consulted).

`probe worlds` prints loaded dimensions with tile-entity / GT machine counts and the most common
machine types — useful to find which dimension and machine class to watch. `probe dump` prints a
table (or `--json`); `probe watch` prints one table per sample and `--detail` gives the full field
block. `--dim <id>` (repeatable) limits sampling to those dimensions and `--max N` caps machines per
sample (default 500). `--machine` accepts numeric IDs, registered names and class filters.
For example, `--machine MTEPurificationUnit` selects waterline unit classes.
Both commands accept `--timeout` in seconds. Only `watch` accepts `--interval` in milliseconds.
`--world <save>` maps the JVM's numeric dimension ids to save folder names (otherwise entries use
`DIM_<id>`), and `--save <file>` writes the sample as a regular snapshot for `diff`.
`probe dump/watch` hide fallback `GTMachine` entries by default so live and offline `scan`
select the same machines; add `--all` to include hatches/buses.
`--where "progress>0"` filters entries by field (repeatable, AND) for `probe dump` and
`probe watch`. Both `--where` and `--until` require a field, one comparison
operator and a value. Quote a string inside the expression to match an empty
string or a value containing an operator, for example `--where 'label="A=B"'`.
The CLI checks filters and numeric limits before attaching. Keep the snapshot
path (`--save`) separate from the raw JSONL stream (`--out`) and its `.log` file.

### Automated checks

```bash
gtnh-inspect probe watch --pid 12345 --machine 15410 --dim 180 --until "progress>0" --require-match --samples 10 --timeout 30 --jsonl --save hit.json --history frames.jsonl --report verdict.json
```

With `--require-match`, one unambiguous witness must satisfy every `--until` rule
in the same frame. The matched frame is emitted before exit. A timeout with too few
requested samples, absent targets, or an interrupted watch can leave the test inconclusive.

| Exit | Verdict | Meaning |
|---|---|---|
| 0 | PASS | A valid target met the condition |
| 1 | FAIL | Adequate observations, condition never met |
| 2 | ERROR | Invalid input, attachment or execution error |
| 3 | INCONCLUSIVE | The evidence cannot decide the test |

`--save` writes a snapshot of the last selected machines or the matched witnesses.
Check the report before treating a file as a hit. `--history` appends complete sampled
frames before `--where` and `--fields`. `--out` appends the raw agent stream. Use
separate file paths. `--jsonl` includes frames with zero changes.

Without `--require-match`, `--until` controls when to stop. A timeout or external stop
with no frames or fewer than requested returns 1. An observed data gap can return 3.
`--timeout 0` disables the watch time limit. The watch window starts when
the JVM sampler thread begins. It uses a monotonic clock, so a slow attach
helper cannot extend the window. With a deadline, the reader also freezes
the byte range available at expiry and requests a stop even during a slow save.
Complete frames written inside the window can still be processed afterwards.
Finishing a file write may delay command exit without extending the window.
An explicit stop and a newer session can both produce `stopped_or_superseded`.

Protocol 19 marks unreadable inventory totals with `inventory.incomplete`.
If any stack size is unknown, both `itemCount` and `slotsUsed` are null.
The CLI lists them under `invalid_fields`. Recapture old inventories before
testing totals because an unreadable stack could previously look empty.

Each new outage emits `no-server`, even after a brief recovery. An outage
after sampling starts marks subsequent saved scopes with `incomplete_sample`.
Waiting for the first server at startup does not count as an interruption.

Since protocol 18 the agent accepts an optional `timeoutNanos` budget. Bounded machine
samples include `elapsedMs` in the raw stream and `scope.elapsed_ms` in the
CLI. On expiry the agent sends `{"status":"stopped","timedOut":true}`.
For older agents, the reader can only compare the timestamps of received
records and enforce its own deadline.

The probe sees loaded chunks only. Use an offline scan to verify absence.
The agent reports unloaded requested dimensions in `missingDims` and failed
reads in `failedDims`. Reports use `scope.missing_dims` and `scope.failed_dims`.
A mixed loaded/unloaded dump returns visible rows and exits 3. An entirely
unloaded request keeps the no-target exit code 1 for `dump` and 3 for
`watch --require-match`. A missed condition after a read failure or a server interruption
is inconclusive. A valid observed match can still prove that a condition occurred.

When a sample reaches the cap, changes are compared only at reliable shared
positions. A row containing an unreadable measurement cannot trigger a hit. A healthy row in the same frame or a later valid frame can. When the sampler supplies `elapsedMs`, repeated or decreasing values in one session make the frame unusable. A wall-clock adjustment alone does not invalidate a sample.

`--min-delta` affects numbers. Boolean switches remain visible.

## What it samples

For every GregTech `BaseMetaTileEntity` in the loaded worlds:

- machines **and** pipes (`BaseMetaTileEntity` / `BaseMetaPipeEntity`)
- numeric meta tile id (`getMetaTileID`), simple **and** fully qualified class name
- dimension id, block position, chunk coordinates, `chunkModified`
- primitive/enum/String/BigInteger/primitive-array fields from **both** the meta tile entity and
  its backing tile entity, so `mActive`, `mWorks`, `mStoredEnergy`, `mOwnerName`, `mFacing`, `mMuffler` and the
  shutdown reason are present (they live on `BaseMetaTileEntity`, not on the MTE)
- `shutDownReason` (from `lastShutDownReason` too) / `checkRecipeResult` as `{"key": ...}`
- TecTech `Parameters$Group$ParameterOut` values (e.g. the quantum computer's available computation)
- stored fluids from `validFluidMap` as `stored.<fluid>`
- `mInventory` summary (`slots`, `slotsUsed`, `itemCount`, first items) and FluidStack fields

The Python side resolves the machine from the same profile the offline path uses and runs the same
schema extractor, so a live sample and a save scan produce identical field names
(`gtnh_save_inspector/live/convert.py`).

## How it works

1. `gtnh-inspect probe …` locates the included agent (`live/agent/live-probe-20.jar`) and attach helper
   (`live/agent/attach/AttachMain.class`).
2. It runs `java --add-modules jdk.attach -cp <attach dir> AttachMain <pid> <agent.jar> <args>`.
   Long or non-ASCII options travel in a temporary UTF-8 file. The `file64=`
   argument contains its encoded path. The agent reads the file during attach.
   If Windows holds the file open, cleanup retries for up to two seconds.
3. The agent starts a daemon thread: finds every loaded copy of `MinecraftServer` through
   `Instrumentation#getAllLoadedClasses()` (never `Class.forName`, which breaks under modded class
   loaders; GTNH 2.9.0's `RfbSystemClassLoader` can expose more than one), walks the loaded worlds
   and tile entities by reflection, and appends one JSON line per sample to the output file.
4. Readers consume complete UTF-8 lines. Each attach has a unique stop flag.
   Raw JSONL records carry an internal `_session` tag derived from that flag. A
   reader starts at the original file size and uses only its own session, so
   successive clients can append to the same `--out` log. An active session
   ignores untagged records, including stop acknowledgements. The tag is
   removed from the CLI and GUI results.
5. The sampler writes a terminal `done` or `stopped` record even when another
   client takes over. It closes its streams and removes its stop flag. A slow
   stop leaves the request in place. The GUI continues polling until it sees
   confirmation or the JVM exits. A superseded inspection leaves the newer
   watch running. The standalone `probe stop` command uses the shared
   `probe-<pid>.stop` file.

If you **rebuild the agent while the game is running**, the JVM keeps the previously loaded
`LiveProbeAgent` class; restarting the game is required to load a new build (or use a new agent
class name for testing). Every attach resets the agent options, so a later `probe dump` does not
inherit a previous `--machine`/`--samples` filter.

Agent arguments are a semicolon-separated list:

```text
out=<jsonl path>;stop=<stop flag path>;interval=<ms>;timeoutNanos=<ns>;filter=<class>[,<class>...];samples=<n>;log=<path>;maxfields=<n>
```

## Safety

- The probe **never writes to the world save** and never retransforms classes.
- The agent reads live data and writes local sample, log and session files. It leaves world data unchanged.
- If a future experiment needs to modify state (e.g. forcing `Chunk.isModified`), it must live in a
  separate, clearly marked build with an explicit opt-in flag.

## Limitations

- Without `--world`, live entries use `DIM_<id>`. `diff` normalises `PERSONAL_DIM_180`,
  `DIM180` and `DIM_180` to the same numeric ID. An offline/live comparison has
  different coverage. Compare shared coordinates and check `comparison.reasons`.
- Sampling covers GregTech meta tile entities in loaded chunks. A missing row alone
  cannot prove a block was removed.
- With no machine filter, the default is multiblocks. Use `--all` to include single
  machines, hatches, buses and pipes.
- Sampling walks loaded tile entity lists, so on very large bases the cost is proportional to the
  number of loaded tile entities (one walk per interval). The list is copied defensively and the
  copy is retried when the server thread mutates it, instead of dropping the whole world's sample.
- The per-object field cap is 400 (`maxfields=`); complex multiblocks such as the Eye of Harmony
  exceed 120. If a machine exceeds the cap the log records it, and the profile-driven extractor
  still reports every persisted field offline.

## Agent class versioning

The agent class and jar are versioned (`LiveProbeAgent20` / `live-probe-20.jar`). A running
game keeps the first class it loaded, so bumping the version is what lets a fixed agent load
without restarting Minecraft. Bump both names in `agents/java/`, `agents/build.ps1`,
`agents/build.sh` and `gtnh_save_inspector/live/attach.py` when changing the agent.
