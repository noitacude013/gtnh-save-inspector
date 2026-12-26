# How machine fields are extracted

The inspector does not keep a hand-written table of machines. It reads a **machine profile** that
is generated from the mod jars of one GTNH version, and uses it to turn a tile entity's NBT into
named fields.

```
mods/*.jar ──scripts/build_gtnh_schema.py──► data/profiles/gtnh-<version>.json
                                                     │
save chunk (NBT) ──► machine lookup by mID ──────────┤
                                                     ▼
                                   schema fields + machine decoders ──► entry["fields"]
live probe (Java fields) ──► machine lookup by class ─┘ (same schema)
```

## Why a generated profile

GregTech's meta tile entities are Java classes; what they persist is defined by their
`saveNBTData`/`loadNBTData` bytecode. Parsing that bytecode gives, for every class:

- the exact NBT key, value type and the Java field it came from
- dynamic keys built at runtime, either ``"mOutputItem" + i`` (prefix) or
  ``i + "itemStack"`` / ``jvmdowngrader$concat$…`` (suffix)
- keys written by helper objects such as ``ForgeOfGodsData.serializeNBT(nbt)``
- the class hierarchy, so inherited keys are known
- the `mID` -> class mapping, including cable and pipe builders, material
  frames, tier arrays and the enabled variants of add-on registrations
- constant NBT keys read from static string fields, including the miner whitelist
- the display name, from the pack's language file

That is what makes offline and live extraction agree: the offline key `mEUt` and the live Java
field `mEUT` are two sides of one schema entry.

Regenerate a profile after a pack update:

```bash
python scripts/build_gtnh_schema.py \
    --mods "/path/to/instance/mods" \
    --pack 2.9.0 \
    --version-root "/path/to/instance" \
    --out gtnh_save_inspector/data/profiles/gtnh-2.9.0.json \
    --report build/profiles/gtnh-2.9.0-report.txt
```

Then check it against a real save:

```bash
python scripts/validate_profile.py --world "/path/to/saves/Horizon" --pack 2.9.0
```

The validator separates class matches from registration names. Name-only hits do
not contribute to class-specific key coverage. A run with no GT samples fails
and reports `n/a`. Use `--strict-ids` to fail on unregistered IDs, including those
that happen to match a class signature. Increase `--max-chunks` beyond the default
200 for more than a sample of a large world. Check uncovered keys against the
mod's write paths before shipping a profile.

## Machine identity

`gtnh_save_inspector/machines.py` resolves a tile entity in this order:

1. live probe: the fully qualified Java class name — except for *factory* classes, where the meta
   id is consulted first because one class covers hundreds of machines
2. offline: `mID` in the profile
3. unknown `mID`: NBT signature keys that only one machine writes
4. `mID` known only by name (tier loops, add-on pipes): the generated registration name table

Explicitly foreign tile IDs are excluded even when their suffix resembles a GT host.
An explicit GT pipe host accepts only pipe classes. Shared GT hosts also support
machine classes. A legacy compound with no host or ID can use the generic multiblock
extractor when it has integer progress and maximum progress and no single-machine markers.

An explicit profile takes priority. In auto mode the scanner first tries the exact
GregTech version in Forge's `level.dat` mod list. Otherwise it collects evidence
while traversing the requested regions. When two decisive observations agree, the
scanner rechecks earlier candidates with that profile. It keeps up to 4 MiB of
serialized candidates in memory and spills larger prefixes to a private temporary
file. Ties are counted in the scan report (`ambiguous`). A capped scan stops as
soon as it has enough matches, without reading later regions for evidence.

Some add-on pipes create a concrete GT parent at runtime. The registration ID
distinguishes those variants for live filtering and conversion. A pipe entry's
`machineIds` contains its own ID. The catalog lists the entire class family.

Categories (`multiblock`, `machine`, `hatch`, `pipe`, `storage`, `other`) decide what a default
`scan` shows: only multiblocks, unless `--all` (CLI) or "include machines/hatches/buses" (GUI).

A machine's schema only folds in the tile-entity host keys that apply to it: `BaseMetaTileEntity`
(and `CommonBaseMetaTileEntity`) for machines, `BaseMetaPipeEntity` for pipes. Both inherit
`CoverableTileEntity`, which carries the cover keys.

The scanner resolves each tile entity once and hands the result to the extractor
(`matches_resolved` / `extract_resolved`), so a schema lookup is not repeated per extractor.

## Adding machine-specific decoding

Some values are opaque even with the schema: Forge `FluidStack`/`ItemStack` compounds, TecTech's
prefixed Eye-of-Harmony fields, nested research counters. These are handled by small functions in
`gtnh_save_inspector/machine_decoders.py`, registered by class name (or an abstract base):

```python
from .machine_decoders import decoder


@decoder("MTEMyMachine")
def _my_machine(fields, te, machine, profile, live):
    fields["myFriendlyName"] = fields.pop("mObscureField", None)
```

`apply_decoders()` first normalises Forge item/fluid compounds everywhere, then runs the decoder
whose class name matches the machine (walking up the hierarchy for family decoders such as
`MTEPurificationUnitBase`).

## Writing a full extractor (plugins)

The plugin API is unchanged: subclass `Extractor`, implement `matches(te)` and `extract(te)`, and
register it (see [plugins.md](plugins.md)). Plugins run by priority and can pre-empt the built-in
`SchemaExtractor` (priority 40). Use this for experimental or private machines; prefer a profile
regeneration for anything that ships.

A plugin may also implement `matches_resolved(te, machine, profile)` and
`extract_resolved(te, machine, profile)` to reuse the profile the scanner already resolved (return
`None` from `extract_resolved` to fall back to `extract`). A plugin's own `name` is what appears in
the `machine` column of its entries, so `--machine <plugin name>` selects them. Built-in extractors keep
the profile's machine label.

The built-in chain is:

| Priority | Extractor | Purpose |
| --- | --- | --- |
| 40 | `GTMachineProfile` | Profile-driven extraction for every known machine |
| 90 | `GTMultiblock` | Fallback for unknown packs: progress pair, without claiming basic machines |
| 1000 | `GTMachine` | Last resort for any GT tile entity |

Pipes and cables (`MetaPipeEntity`) are part of the profile too; they are
category `pipe` and therefore hidden by a default scan (`--all` shows them).
Basic single-block machines share one factory class, so the profile maps each
meta id to its registration name (`ALLOY_SMELTER_LV`, ...) while still using the
factory class's NBT schema.

GTNH 2.9.0's flagship multiblocks have dedicated decoders for values that are
nested, delegated or written as raw arrays: PCB factory chamber coordinates,
Forge of God's stored upgrades, the power substation's averages, BEC condensate
nodes, the nanochip complex, the Exo Foundry modules, the drone centre and the
advanced assembly line's progress array. They are registered by class name in
`machine_decoders.py`, so a profile regeneration alone never loses them.

## Finding fields in a real save

`dump` prints the raw NBT of one tile entity:

```bash
gtnh-inspect dump --world "/path/to/saves/Horizon" --dim PERSONAL_DIM_180 --pos 104,49,104
```

`machines --json` lists every machine a profile knows, including its meta ids and category, which
is the quickest way to find the right `--machine` value. The `--mte` alias still works
on `scan`, `check` and `diff`.

For a smaller response, query a single machine and its fields.

```bash
gtnh-inspect machines --profile 2.8.4 --query 15410 --schema --field progress,max --json
```

The merged catalog exposes `ids_by_pack`. A numeric lookup, a schema query or
`--group-by pack` uses each version's registrations. Exact class spelling matters
when two labels differ only in case. Category keywords compare the stored category.

Long values use bounded previews. `preview_hashes` identifies omitted content.
From 1.3.2, `preview_count` records how many fingerprints to expect. A change
to hidden data appears as `.__omitted__` in a diff. Missing or incompatible
fingerprints increase `comparison.preview_unverified` and block a strict pass.
Recapture both sides with the same version when older data cannot be verified.
Use `dump` with an appropriate `--max-items` to inspect raw values.

Version 1.3.4 adds `preview_kinds` at each truncated path. Generated size
hints are excluded from queries and diffs. A literal `...` remains a normal
key. Hidden values from two releases may use different naming rules.
When their fingerprints cannot be compared, strict checks return 3.

Version 1.3.5 tracks individual upgrade items and counts before merging them.
Only real members enter the value. A group with an unverifiable member lists
it in `unverified_members` and blocks a strict pass. Group keys include the
fingerprints of hidden tails. The `.__omitted__` and `.__type__` markers describe
changes. A field mask must identify a real field to cover those changes.

`historySize` counts the full source sequence. Use `computationRemaining=0`
to test research completion. The capacitor keeps its scalar `stored` and
exposes additional storage keys in `storedEntries`. Spinmatron keeps
`inventoryData` alongside the standard `inventory` summary. Purification
units expose `controllerDetails` alongside the three `controller` coordinates.

Byte arrays use the same hex view on stdout and in snapshot files.
`byte_paths` lists their paths relative to the row's `fields`, with a
string per literal key and an integer per list index. `byte_count` records
the number of paths. For example, `[["stored", "fluid.a", 0]]` identifies
the first array element under the literal key `fluid.a`. In `check`
examples the paths start in `values`. A change to a compound with identical
hex data is visible as `.__type__`.

Version 1.3.3 resolves Eye of Harmony output keys before truncation and
preserves both source keys if removing the prefix would merge them.
The `stored` map keeps its entries even if a key is named `id`. Field masks
can select a list element such as `items[0]` or the complete parent. A
literal key takes precedence over a nested path, including an array index.

An unreadable inventory stack makes the total item count and occupied slot
count unavailable. A finite, nonnegative integral `Count` in the Java long
range is accepted. Counter deltas and comparisons use exact integral doubles
in the signed long range and the displayed decimal value of other doubles.
Duplicate keys make the affected NBT compound unreadable. A signed zero
BigInteger needs at least one byte. An empty byte array cannot prove zero.
For offline inventories, the original `Inventory` list takes precedence
over a lowercase summary. Old snapshots may not identify which one was read.

From 1.3.1, compound keys are ordered before taking a preview. Lists retain
their original order. Literal `%`, `.`, `[`, `]` and `,` in a key become `%25`,
`%2E`, `%5B`, `%5D` and `%2C` in its fingerprint path. Thus `box%2Esub`
is distinct from `box.sub`. Field selectors still prefer the actual literal
key. If a hidden literal key could shadow a nested field, the selector
returns an unknown value. Ignoring a parent includes its list descendants. A 1.3 fingerprint
shared by two visible preview paths is ambiguous and cannot prove equality.
