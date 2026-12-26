# Extractor plugins

You can extend the inspector with your own machine extractors **without forking the tool**. A
plugin is a plain Python file that defines one or more subclasses of
`gtnh_save_inspector.extractors.base.Extractor`.

## Quick example

Create `my_plugin.py`:

```python
from gtnh_save_inspector.extractors.base import Extractor, reason_key, stored_fields


class MyMachineExtractor(Extractor):
    name = "MTEMyMachine"          # shown by scan / used by --machine
    priority = 50                  # lower runs first (EoH=10, generic=90)
    description = "My machine"

    def matches(self, te):
        return "mMyMachineField" in te

    def extract(self, te):
        return {
            "progress": te.get("mProgresstime"),
            "max": te.get("mMaxProgresstime"),
            "shutdown": reason_key(te.get("shutDownReason")),
            "stored": stored_fields(te),
        }
```

Load it:

```bash
# once per command
gtnh-inspect --plugin ./my_plugin.py scan --world saves/Horizon --dim 180

# or via environment variable (separator: ";" on Windows, ":" elsewhere)
GTNH_INSPECTOR_PLUGINS=./my_plugin.py gtnh-inspect scan --world saves/Horizon
```

Plugins are loaded before the subcommand runs and the registry is re-sorted by `priority`, so a
plugin can take precedence over built-ins (lower priority value wins).

With a plugin loaded, the scanner disables the GT-only chunk prefilter. Snapshots
record the ordered plugin names, priorities and source fingerprints. If these differ,
`diff` flags `plugins_mismatch`. Keep the same plugin version across captures.
For a GT machine, the scanner preserves the original numeric ID even if the plugin
returns only custom fields.

Keep the original `--machine` selector when checking a filtered snapshot.
A plugin can emit the same `machineName` for multiple registrations. Use
`scan --all --strict --out` for queries across those registrations.
Use `fields.level` to select `level` and `fields.fields.level` for the literal
key `fields.level`. Compact snapshots keep null keys that shadow a nested
path, an array element or row metadata.

## Rules

- `matches(te)` is called for every TileEntity, so keep it cheap and reliable.
- Return a dictionary with nonempty string keys and JSON-serialisable values.
  Reserve `_preview_hashes` and `_preview_invalid` for the built-in extractors.
  Use `fields.extractor`, `fields.source_identity` or `fields.byte_paths` to
  select plugin fields with the same names as metadata. Use string keys in nested objects too.
  Numeric keys become JSON strings before filtering. Mixed numeric and
  string keys in one object are rejected.
  Use `None` for missing fields. A plugin exception produces exit code 2 with
  `reason=plugin_error`. In JSON mode incidental plugin output is captured as a
  bounded diagnostic on stderr.
- Byte arrays from NBT can be converted with `nbt.sanitize()` or decoded manually.
  For a Java BigInteger check that the array is nonempty, then use
  `int.from_bytes(value, "big", signed=True)`.
- The plugin file must define at least one `Extractor` subclass, otherwise loading fails with an
  error.
- Your plugin's `name` is what appears in the `machine` column and what `--machine` selects, so give it
  the machine class name you want to type.
  A plugin may share a name with a built-in extractor. Replay uses `extractor`
  and `source_identity` to tell them apart. Keep the original `--machine` when
  narrowing by `machineName` since different IDs may share that name.
- For the **live probe**, the agent dumps Java field names and the pack profile maps them onto NBT
  keys, so a machine the profile knows needs no plugin work on the live side either.

## Optional: reuse the scanner's resolution

A scan resolves the machine profile once per tile entity and offers it to every extractor. If you
want that instead of resolving again, override the resolved variants:

```python
class MyMachineExtractor(Extractor):
    name = "MTEMyMachine"
    priority = 50

    def matches(self, te):
        return "mMyMachineField" in te

    def extract(self, te):
        ...  # fallback when no profile is available

    def matches_resolved(self, te, machine, profile):
        return machine is not None and machine.label == "MTEMyMachine"

    def extract_resolved(self, te, machine, profile):
        return {...}   # return None to fall back to extract()
```

`matches_resolved` defaults to `matches(te)`; `extract_resolved` defaults to returning `None`.

## How loading works

```text
gtnh-inspect [--plugin FILE ...] <command> ...
```

`PluginError` is reported on stderr and the command exits with code 2 if a plugin cannot be
imported or defines no extractors. Tests can register/unregister extractors programmatically via
`gtnh_save_inspector.extractors.plugins.register()` / `unregister()`.

## Identity during replay

An offline plugin entry records `extractor` and `source_identity` separately
from the plugin's `fields`. This keeps ID, category and class selection stable
when another process opens the snapshot without executing the plugin.
An exact registered machine name takes precedence over a plugin label or
custom alias. Use a distinct extractor name for direct CLI selection.
