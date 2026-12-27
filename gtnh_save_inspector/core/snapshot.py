"""Snapshot model: capture machine states from a save and compare snapshots."""

from __future__ import annotations

import datetime
import gzip
import io
import json
import marshal
import math
import os
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional, Tuple

from .. import __version__
from ..dimensions import ambiguous_dimensions, dimension_key, resolve_dim
from ..machines import validate_offline_machine
from ..measurements import DecimalReading, difference
from .equality import same_value as _same_value
from .legacy import capture_version, comparison_uncertainty, legacy_folders, recorded_booleans
from ..filters import matches as entry_matches, normalize_measurements, resolve_field
from .preview import (
    SHADOWABLE_METADATA, ambiguous_path, mask_path as _mask_path, masked_plugin_gaps,
    note_preview_gaps, preview_changes, row_selector,
)
from .scope import Selection, assess_scope, compare_scopes, covers_snapshot_query, query_scope
from .world import ChunkNeedle, ScanCancelled, WorldSource, ensure_output_target, iter_scan_rows

SNAPSHOT_FORMAT = 1
SNAPSHOT_INTEGER_ROOTS = ("entries", "snapshot", "page", "stats", "profile_votes")
JS_SAFE_INTEGER = (1 << 53) - 1

# Saves without Forge metadata may have a long prefix before the first
# decisive machine. Keep this much of the replay data in memory at most.
_PROFILE_BUFFER_BYTES = 4 * 1024 * 1024


def _json_default(value):
    """Serialise values NBT can produce but JSON cannot."""
    if isinstance(value, (bytes, bytearray)):
        return {"hex": bytes(value).hex()}
    if isinstance(value, (set, tuple)):
        return list(value)
    return str(value)


def machine_id(entry):
    """A class may implement many distinct registered meta tile entities."""
    fields = entry.get("fields") or {}
    mid = fields.get("mID")
    if mid is None and isinstance(fields.get("raw"), dict):
        mid = fields["raw"].get("mID")
    return mid if type(mid) is int else None


def identity_changed(change):
    return bool(change.get("identity_changed") or change.get("selection_changed") or
                change.get("machine_before") != change.get("machine_after"))


def _without_paths(value, paths):
    """Copy just the branches being masked, using already resolved keys."""
    if not isinstance(value, (dict, list)) or isinstance(value, DecimalReading):
        return value
    result = value.copy()
    for path in paths:
        node = result
        for index, key in enumerate(path):
            if isinstance(node, list):
                if not isinstance(key, int) or key >= len(node):
                    break
            elif key not in node:
                break
            if index == len(path) - 1:
                if isinstance(node, list):
                    node[key] = None  # keep sibling indices stable
                else:
                    del node[key]
                break
            if not isinstance(node[key], (dict, list)) or isinstance(node[key], DecimalReading):
                break  # an earlier path already masked the parent
            node[key] = node[key].copy()
            node = node[key]
    return result


def _has_compound(entry, pack, name):
    """Only the schema extractor flattens scalar compound children into aliases."""
    from ..machines import registry

    if entry.get("extractor") or entry.get("machine") != (entry.get("fields") or {}).get("machineName"):
        return False
    catalog = registry()
    profile = catalog.profile_named(pack) if isinstance(pack, str) else None
    for candidate in ([profile] if profile else reversed(catalog.profiles)):
        machine = candidate.machine_for_id(machine_id(entry))
        if machine and machine.label == entry.get("machine"):
            return any(spec.name == name and spec.kind in ("tag", "list") and not spec.container
                       for spec in candidate.schema(machine))
    return False


def _mirrored_child(parent, name, before, after):
    """Check each emitted scalar against its own side of the compound.

    Missing compounds and compounds above the preview limit emit no
    aliases. Their absence must not detach the other side's real alias.
    """
    key = name[len(parent) + 1:]
    for fields in (before, after):
        if name not in fields:
            continue
        container = fields.get(parent)
        if not isinstance(container, dict) or key not in container:
            return False
        scalar = container.get(key)
        value = fields[name]
        if type(scalar) is not type(value) or isinstance(scalar, (dict, list)) or scalar != value:
            return False
    return name in before or name in after


class _FieldChanges(dict):
    """Keep the original lookup context out of the serialized diff.

    A literal key can shadow a nested value even if it did not change, or
    was already removed by --ignore before --allow-field is evaluated.
    """

    __slots__ = ("sources", "entries")

    def __init__(self, changes, sources, entries):
        super().__init__(changes)
        self.sources = sources
        self.entries = entries


def _row_selector(name, entries):
    """An unqualified selector must not grant access to two namespaces."""
    return any(row_selector(row, name) for row in entries)


def _payload_label(name, entries):
    # Escape the qualifier itself. A real plugin key "fields.x" is selected
    # with fields.fields.x even when x is not present on either machine.
    if name.startswith("fields.") or _row_selector(name, entries):
        return "fields." + name
    return name


def remaining_fields(changes, ignored):
    """Apply the same field masks to diff display and allow-list assertions."""
    masks = set(ignored)
    if isinstance(changes, _FieldChanges):
        sources = changes.sources
        entries = changes.entries
    else:
        entries = ()
        sources = tuple({key.removeprefix("fields."): item.get(side)
                         for key, item in changes.items() if not item.get("row_metadata")}
                        for side in ("before", "after"))
    ignored = {key.removeprefix("fields.") for key in masks
               if key.startswith("fields.") or not _row_selector(key, entries)}
    nested = {}
    for key in ignored:
        if "." not in key and "[" not in key:
            continue
        alias = changes.get(_payload_label(key, entries), {}).get("alias_of")
        if alias:
            nested.setdefault(alias, []).append((key[len(alias) + 1:],))
            continue
        paths = {_mask_path(source, key) for source in sources}
        paths.discard(None)
        # A single selector must never authorize two different addresses.
        if len(paths) == 1:
            path = paths.pop()
            if len(path) > 1 and not any(ambiguous_path(entry, path, mask=True) for entry in entries):
                nested.setdefault(path[0], []).append(path[1:])
    result = _FieldChanges({}, sources, entries)
    for label, values in changes.items():
        if values.get("row_metadata"):
            if label not in masks:
                result[label] = values
            continue
        name = label.removeprefix("fields.")
        # Synthetic report labels can also be actual hidden NBT names.
        # Only a resolved data selector may authorize an evidence change.
        if (("preview_masks" not in values and name in ignored) or values.get("alias_of") in ignored
                or any(path in ignored for path in values.get("preview_masks", ()))):
            continue
        if name in nested:
            old = _without_paths(values.get("before"), nested[name])
            new = _without_paths(values.get("after"), nested[name])
            if _same_value(old, new):
                continue
            values = dict(values, before=old, after=new)
        result[label] = values
    return result


def changed_paths(fields):
    """Describe unexpected changes using the same dotted paths as queries."""
    def walk(name, old, new):
        if isinstance(old, DecimalReading) or isinstance(new, DecimalReading):
            yield name
        elif isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() | new.keys()):
                path = name + "." + key
                if key not in old or key not in new:
                    yield path
                elif not _same_value(old[key], new[key]):
                    yield from walk(path, old[key], new[key])
        else:
            yield name

    for name, values in fields.items():
        yield from walk(name, values.get("before"), values.get("after"))


def filter_diff_changes(changes, ignore_fields=None):
    """Drop ignored fields from ``changed`` entries; drop entries left with no fields."""
    ignored = set(ignore_fields or ())
    if not ignored:
        return changes
    result = []
    for change in changes:
        if change.get("status") != "changed":
            result.append(change)
            continue
        fields = remaining_fields(change.get("fields") or {}, ignored)
        if not fields and not identity_changed(change):
            continue
        filtered = dict(change)
        filtered["fields"] = fields
        result.append(filtered)
    return result


def _compact_entry(entry: dict) -> dict:
    fields = entry.get("fields")
    if not isinstance(fields, dict):
        return entry
    # A literal path can hide a nested key or array. Dropping a null that
    # shadows row metadata also changes the result of resolving a selector.
    compact = {key: value for key, value in fields.items()
               if value is not None or "." in key or "[" in key or key in entry}
    result = dict(entry)
    result["fields"] = compact
    return result


def _exposes_path(name, entry, fields):
    """Does removing a literal null reveal another address with that spelling?"""
    if name in SHADOWABLE_METADATA and name in entry:
        return True
    return ("." in name or "[" in name) and bool(_mask_path(fields, name))


class _CompactEntries(list):
    """List view for json.dump, compacting one entry at a time during writes."""

    def __init__(self, entries):
        self._entries = entries

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        return (_compact_entry(entry) for entry in self._entries)


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="microseconds")


def make_entry(dim: str, chunk, pos, machine: str, fields: dict) -> dict:
    return normalize_measurements({
        "dim": dim,
        "chunk": list(chunk) if chunk is not None else None,
        "pos": list(pos) if pos is not None else None,
        "machine": machine,
        "fields": fields,
    })


@dataclass
class Snapshot:
    source: str
    world_name: str = ""
    entries: List[dict] = field(default_factory=list)
    captured: str = field(default_factory=now_iso)
    tool_version: str = __version__
    meta: dict = field(default_factory=dict)

    def to_dict(self, compact: bool = False) -> dict:
        entries = self.entries
        if compact:
            entries = [_compact_entry(entry) for entry in entries]
        return {
            "format": SNAPSHOT_FORMAT,
            "tool": "gtnh-save-inspector",
            "tool_version": self.tool_version,
            "snapshot": {
                "captured": self.captured,
                "source": self.source,
                "world": self.world_name,
                "meta": self.meta,
            },
            "entries": entries,
        }

    def save(self, path: str, compress=None, compact: bool = False) -> None:
        path = os.path.abspath(path)
        ensure_output_target(path)
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        if compress is None:
            compress = str(path).lower().endswith(".gz")
        payload = self.to_dict()
        if compact:
            payload["entries"] = _CompactEntries(self.entries)
        fd, temporary = tempfile.mkstemp(prefix=".snapshot-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as raw:
                stream = gzip.GzipFile(filename="", mode="wb", fileobj=raw) if compress else raw
                with io.TextIOWrapper(stream, encoding="utf-8", newline="\n") as handle:
                    try:
                        json.dump(payload, handle, indent=1, ensure_ascii=False,
                                  allow_nan=False, default=_json_default)
                    except ValueError as exc:
                        raise ValueError("cannot encode snapshot %s as JSON: %s" % (path, exc)) from exc
                    handle.write("\n")
            # Never truncate a working snapshot on encoding, compression or I/O errors.
            ensure_output_target(path)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def _restore_integer_paths(payload, *, roots=SNAPSHOT_INTEGER_ROOTS, label="snapshot"):
    """Reverse --safe-integers only at explicitly tagged data locations."""
    paths = payload.pop("integer_paths", [])
    if not isinstance(paths, list):
        raise ValueError("%s integer_paths must be an array" % label)
    for path in paths:
        if not isinstance(path, list) or len(path) < 2 or path[0] not in roots:
            raise ValueError("invalid %s integer path" % label)
        node = payload
        for key in path:
            if ((isinstance(node, dict) and isinstance(key, str) and key in node)
                    or (isinstance(node, list) and type(key) is int and 0 <= key < len(node))):
                parent, node = node, node[key]
            else:
                raise ValueError("invalid %s integer path" % label)
        if not isinstance(node, str) or not node.removeprefix("-").isdecimal():
            raise ValueError("invalid encoded %s integer" % label)
        number = int(node)
        if str(number) != node or abs(number) <= JS_SAFE_INTEGER:
            raise ValueError("invalid encoded %s integer" % label)
        parent[key] = number


def json_read_options(path):
    """Decode saved files and live frames with identical key and number checks."""
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("%s contains a duplicate JSON key" % path)
        return result

    def finite_number(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("%s contains a non-finite JSON number" % path)
        exact = Decimal(text)
        if exact != Decimal(str(value)):
            if exact == exact.to_integral_value():
                return int(exact)
            raise ValueError("%s contains a JSON number that would lose precision: %s" % (path, text))
        return value

    return dict(parse_constant=finite_number, parse_float=finite_number, object_pairs_hook=unique_object)


def load_json(path: str):
    """Read a JSON document without losing a duplicate key or rounding a number."""
    with open(path, "rb") as probe:
        gzipped = probe.read(2) == b"\x1f\x8b"
    opener = gzip.open if gzipped else open
    # Binary input lets json.load recognize UTF-8 BOM and Windows PowerShell
    # UTF-16 redirects as well as the native UTF-8 snapshot writer.
    with opener(path, "rb") as handle:
        return json.load(handle, **json_read_options(path))


def load(path: str) -> dict:
    payload = load_json(path)
    if not isinstance(payload, dict) or "entries" not in payload:
        raise ValueError("%s does not look like a gtnh-save-inspector snapshot" % path)
    _restore_integer_paths(payload)
    return payload


def _valid_position(dim, position):
    if (not isinstance(dim, str) or not dim.strip() or dim == "DIM_unknown"
            or not isinstance(position, (tuple, list)) or len(position) != 3
            or any(type(v) is not int and not (type(v) is float and v.is_integer())
                   for v in position)):
        return False
    return True


def _physical_dims(meta):
    """Keep separate folders distinct only when their numeric IDs collide."""
    scope = meta.get("scope") if isinstance(meta, dict) else None
    if isinstance(scope, dict) and scope.get("kind") == "offline":
        labels = scope.get("dimension_aliases")
        if isinstance(labels, list) and all(isinstance(label, str) for label in labels):
            return frozenset(labels)
    return frozenset()


def _entry_key(entry: dict, physical=()) -> Optional[Tuple]:
    dim = entry.get("dim")
    position = entry.get("pos")
    if not _valid_position(dim, position):
        return None
    key = dimension_key(dim, physical)
    return key, tuple(position)


def snapshot_entry(payload, dim, pos):
    """Look up one unambiguous position using the same key as diff."""
    meta = (payload.get("snapshot") or {}).get("meta") or {}
    scope = meta.get("scope")
    physical = _physical_dims(meta) | legacy_folders(scope, payload.get("tool_version"))
    if dim is not None and isinstance(scope, dict) and scope.get("kind") == "offline":
        if str(dim) in ("0", "./0"):
            dim = resolve_dim(str(dim), physical)
    if ambiguous_dimensions([str(dim)], physical):
        raise ValueError("ambiguous dimension %s, specify a folder" % dim)
    key = _entry_key({"dim": str(dim) if dim is not None else None, "pos": pos}, physical)
    if key is None:
        raise ValueError("invalid dimension or coordinates")
    match = None
    for entry in payload.get("entries", ()):
        if _entry_key(entry, physical) == key:
            if match is not None or entry.get("duplicate_position"):
                raise ValueError("duplicate snapshot position: %s %s" % (dim, pos))
            match = entry
    return match


def _index_entries(entries, physical=()):
    index = {}
    duplicate = set()
    invalid = 0
    for entry in entries:
        key = _entry_key(entry, physical)
        if key is None:
            invalid += 1
        else:
            # A live selector may have removed the other record at this
            # coordinate. Do not reinstate it as a unique point on replay.
            if key in index or entry.get("duplicate_position"):
                duplicate.add(key)
            index.setdefault(key, entry)
    return index, duplicate, invalid


def position_issues(entries, *, ordered=False, physical=()):
    if not ordered:
        _, duplicate, invalid = _index_entries(entries, physical)
        return len(duplicate), invalid
    # collect already puts aliases of a coordinate next to each other. Avoid
    # constructing a second full position index for large offline saves.
    previous = None
    repeated = False
    duplicates = invalid = 0
    for entry in entries:
        key = _entry_key(entry, physical)
        if key is None:
            invalid += 1
        elif key != previous:
            previous, repeated = key, bool(entry.get("duplicate_position"))
            duplicates += int(repeated)
        elif not repeated:
            duplicates += 1
            repeated = True
    return duplicates, invalid


class _CandidatePositions:
    """Remember identities before filtering, without retaining every decoded row."""

    def __init__(self):
        self.seen = {}
        self.repeated = set()
        self.invalid = 0

    def observe(self, dim, te, target):
        position = te.get("x"), te.get("y"), te.get("z")
        if not _valid_position(dim, position):
            self.invalid += int(target)
            return False
        # Offline enumeration already uses the resolved physical folder.
        key = dim, position
        if key in self.seen:
            self.repeated.add(key)
        self.seen[key] = target or self.seen.get(key, False)
        return True

    def issues(self, other):
        # Replayable and permanent candidates are disjoint except for actual
        # overlaps. Never materialise the union of all positions in the world.
        conflicts = self.repeated | other.repeated | (self.seen.keys() & other.seen.keys())
        duplicates = sum(bool(self.seen.get(key) or other.seen.get(key)) for key in conflicts)
        return duplicates, self.invalid + other.invalid


def assess_snapshot(payload):
    """Check scope and coordinate coverage without copying the entry list."""
    entries = payload.get("entries", [])
    meta = (payload.get("snapshot") or {}).get("meta") or {}
    physical = _physical_dims(meta) | legacy_folders(meta.get("scope"), payload.get("tool_version"))
    duplicates, invalid = position_issues(entries, physical=physical)
    return assess_scope(meta, len(entries), duplicates, invalid, entries=entries,
                        version=payload.get("tool_version"), payload=payload)


def diff(a: dict, b: dict, *, machine=None, allow_partial=False, preserve_legacy=True,
         masks=(), ignored=()) -> dict:
    """Compare two snapshots and return a list of changes per machine field.

    Existing in-memory callers (including consecutive JVM samples) pass two
    unscoped lists. File comparisons opt out of their legacy set semantics.
    """
    a_meta = (a.get("snapshot") or {}).get("meta") or {}
    b_meta = (b.get("snapshot") or {}).get("meta") or {}
    a_entries, b_entries = a.get("entries", []), b.get("entries", [])
    # If either side lacks spelling evidence, use the same exact key on
    # both sides. Even a partial diff must not pair two different folders.
    exact = (legacy_folders(a_meta.get("scope"), a.get("tool_version"))
             | legacy_folders(b_meta.get("scope"), b.get("tool_version")))
    amap, a_duplicates, a_invalid = _index_entries(a_entries, _physical_dims(a_meta) | exact)
    bmap, b_duplicates, b_invalid = _index_entries(b_entries, _physical_dims(b_meta) | exact)
    # Ambiguous positions cannot safely be compared even in explicit raw mode.
    positions = amap.keys() | bmap.keys()
    positions.difference_update(a_duplicates, b_duplicates)
    membership_changes = {}
    if machine:
        if any((meta.get("scope") or {}).get("kind") != "live" for meta in (a_meta, b_meta)):
            validate_offline_machine(machine)

        def selected(row, meta):
            scope = meta.get("scope")
            live = isinstance(scope, dict) and scope.get("kind") == "live"
            return matches_machine(row, machine, meta.get("profile"), live=live)

        keys = []
        for key in positions:
            left = selected(amap.get(key), a_meta)
            right = selected(bmap.get(key), b_meta)
            if left or right:
                keys.append(key)
            if left != right and key in amap and key in bmap:
                membership_changes[key] = (left, right)
        keys.sort()
    else:
        keys = sorted(positions)
    del positions
    versions = tuple(capture_version(meta.get("scope"), data.get("tool_version"))
                     for meta, data in ((a_meta, a), (b_meta, b)))
    comparison = compare_scopes(
        a_meta, b_meta, counts=(len(a_entries), len(b_entries)), selected=len(keys), machine=machine,
        rows=(a_entries, b_entries), versions=versions, payloads=(a, b),
        one_sided=any(key not in amap or key not in bmap for key in keys),
        duplicates={"a": len(a_duplicates), "b": len(b_duplicates)},
        invalid={"a": a_invalid, "b": b_invalid}, allow_partial=allow_partial,
    )
    reasons = comparison["reasons"]
    if comparison["status"] == "comparable":
        # Within the same old writer and channel, different stored values
        # are proof of a change. Across --out and stdout even that was lost.
        same_writer = versions[0] == versions[1] and ("page" in a) == ("page" in b)
        flags = set()
        for rows, other, version, meta in ((amap, bmap, versions[0], a_meta),
                                           (bmap, amap, versions[1], b_meta)):
            flags.update(recorded_booleans(rows, keys, version, meta["scope"]))
            reason = comparison_uncertainty(keys, rows, version, meta["scope"],
                                            peers=other if same_writer else None)
            if reason and reason not in reasons:
                comparison["status"] = "partial"
                reasons.append(reason)
        if flags:
            comparison["legacy_boolean_fields"] = sorted(flags)
    if machine and comparison["status"] == "comparable":
        if not all(covers_snapshot_query(query_scope(meta["scope"], rows, version), machine, (), (),
                                         spatial=False, found=bool(keys))
                   for meta, rows, version in ((a_meta, a_entries, versions[0]), (b_meta, b_entries, versions[1]))):
            comparison["status"] = "partial"
            reasons.append("target_not_covered")
    # Two legacy snapshots retain their v1.2 set diff, marked unknown. A known
    # conflict (including a legacy dimension mismatch) still suppresses it.
    legacy = preserve_legacy and comparison["legacy"] and reasons == ["missing_scope"]
    uncertain = comparison["status"] != "comparable"
    common_fields = bool(set(reasons) & {
        "projection", "field_mismatch", "source_mismatch", "profile_mismatch", "invalid_scope",
    })
    comparison["unobserved_fields"] = 0
    projected = comparison["projected_fields"]
    visible_roots = set(projected or ())
    visible_roots.update(name.split(".", 1)[0] for name in projected or ())
    changes = []
    for key in keys:
        before = amap.get(key)
        after = bmap.get(key)
        display = after or before or {}
        record = {
            "dim": display.get("dim"),
            "pos": list(display.get("pos") or ()),
            "chunk": display.get("chunk"),
        }
        if before is None or after is None:
            if uncertain:
                comparison["unobserved"]["b_only" if before is None else "a_only"] += 1
                if not (legacy or allow_partial):
                    continue
                record["uncertain"] = True
            record["status"] = "added" if before is None else "removed"
            record["machine"] = display.get("machine")
            changes.append(record)
            continue
        comparison["compared"] += 1
        field_changes = {}
        before_fields = before.get("fields") or {}
        after_fields = after.get("fields") or {}
        if projected is not None:
            # Compare the selected paths, not their containing dictionaries:
            # projecting stored.fluid must not look like the loss of stored.items.
            comparison["unobserved_fields"] += len(
                (before_fields.keys() | after_fields.keys()) - visible_roots
            )
            names = projected
        elif common_fields:
            names = before_fields.keys() & after_fields.keys()
            comparison["unobserved_fields"] += len(before_fields.keys() ^ after_fields.keys())
        else:
            field_changes, before_fields, after_fields = preview_changes(
                before, after, comparison,
                versions=versions,
            )
            # A real NBT key can be named "__omitted__". Keep its selector
            # independent from a synthetic change to the hidden parent data.
            for name in tuple(field_changes):
                candidate = name
                while ((candidate != name and candidate in field_changes)
                       or _mask_path(before_fields, candidate) or _mask_path(after_fields, candidate)):
                    candidate += ".__omitted__"
                if candidate != name:
                    field_changes[candidate] = field_changes.pop(name)
            names = before_fields.keys() | after_fields.keys()
        for name in sorted(names):
            if projected is None:
                old = before_fields.get(name)
                new = after_fields.get(name)
            else:
                selector = name if name.startswith("fields.") else "fields." + name
                old = resolve_field(before, selector)
                new = resolve_field(after, selector)
                if old is None or new is None:
                    comparison["unobserved_fields"] += int(old != new)
                    continue
            if _same_value(old, new):
                if projected is None and old is None and (name in before_fields) != (name in after_fields):
                    source, fields = (after, after_fields) if name in before_fields else (before, before_fields)
                    if _exposes_path(name, source, fields):
                        field_changes[name] = {"before": None, "after": None, "delta": None,
                                               "before_present": name in before_fields,
                                               "after_present": name in after_fields}
                continue
            delta = None
            if type(old) in (int, float) and type(new) in (int, float):
                delta = difference(new, old)
            field_changes[name] = {"before": old, "after": new, "delta": delta}
        for name, values in field_changes.items():
            parent = name.rpartition(".")[0]
            while parent:
                if (_mirrored_child(parent, name, before_fields, after_fields)
                        and _has_compound(before, a_meta.get("profile"), parent)
                        and _has_compound(after, b_meta.get("profile"), parent)):
                    values["alias_of"] = parent
                    break
                parent = parent.rpartition(".")[0]
        # Preserve both values when a plugin and the row share a key. The
        # qualified selector names the payload, never the row metadata.
        entries = (before, after)
        qualified = any(name.startswith("fields.") or _row_selector(name, entries)
                        for name in field_changes)
        if qualified:
            field_changes = {_payload_label(name, entries): values for name, values in field_changes.items()}
        old_dirty = before.get("chunk_modified")
        new_dirty = after.get("chunk_modified")
        if type(old_dirty) is bool and type(new_dirty) is bool:
            if old_dirty != new_dirty:
                field_changes["chunk_modified"] = {"before": old_dirty, "after": new_dirty, "delta": None,
                                                   "row_metadata": True}
        elif (old_dirty is not None or new_dirty is not None) and "chunk_modified" not in ignored:
            # --allow-field still counts changes toward --max-changes. Only
            # --ignore can remove this unavailable measurement from the count.
            comparison["unobserved_fields"] += 1
            if comparison["status"] == "comparable":
                comparison["status"] = "partial"
            if "unverified_chunk_modified" not in reasons:
                reasons.append("unverified_chunk_modified")
        old_id, new_id = machine_id(before), machine_id(after)
        id_changed = old_id is not None and new_id is not None and old_id != new_id
        old_class, new_class = before.get("runtime_full_class"), after.get("runtime_full_class")
        # A bridge may supply only the simple class. Compare binary names
        # when both are qualified, otherwise require distinct simple names.
        class_changed = (isinstance(old_class, str) and isinstance(new_class, str)
                         and old_class != new_class and (
                             (old_class != before.get("runtime_class") and new_class != after.get("runtime_class"))
                             or before.get("runtime_class") != after.get("runtime_class")))
        machine_changed = id_changed or class_changed or before.get("machine") != after.get("machine")
        if field_changes or machine_changed or key in membership_changes:
            record["status"] = "changed"
            record["machine"] = after.get("machine")
            if key in membership_changes:
                # The source alias can change independently of the fields
                # exposed by a plugin. This is a change in the selected set.
                left, right = membership_changes[key]
                record.update(selection_changed=True, matched_before=left, matched_after=right)
            # Unchanged literal keys and legacy preview order can affect
            # the meaning of a mask even when only one subtree changed.
            if qualified or any("preview_masks" in value or isinstance(value[side], (dict, list))
                                for value in field_changes.values() for side in ("before", "after")):
                field_changes = _FieldChanges(field_changes, (before_fields, after_fields),
                                              entries)
            record["fields"] = field_changes
            if masks and not machine_changed and key not in membership_changes:
                gaps = masked_plugin_gaps(before, after, masks)
                if gaps and not remaining_fields(field_changes, masks):
                    note_preview_gaps(comparison, gaps)
            if machine_changed:
                record["identity_changed"] = True
                record["machine_before"] = before.get("machine")
                record["machine_after"] = after.get("machine")
                if class_changed:
                    record.update(runtime_class_before=old_class, runtime_class_after=new_class)
                if id_changed:
                    record.update(machine_id_before=old_id, machine_id_after=new_id)
            changes.append(record)
    meta_diff = {
        key: {"a": a_meta.get(key), "b": b_meta.get(key)}
        for key in sorted(set(a_meta) | set(b_meta))
        if key != "scope" and a_meta.get(key) != b_meta.get(key)
    }
    return {
        "a": {
            "source": a.get("snapshot", {}).get("source"),
            "captured": a.get("snapshot", {}).get("captured"),
            "meta": a_meta,
        },
        "b": {
            "source": b.get("snapshot", {}).get("source"),
            "captured": b.get("snapshot", {}).get("captured"),
            "meta": b_meta,
        },
        "meta_diff": meta_diff,
        "comparison": comparison,
        "changes": changes,
    }


def preserve_machine_identity(fields, te, machine, extractor):
    """Keep the plugin payload and the original numeric selector, even outside GT."""
    if getattr(extractor, "builtin", False) or type(te.get("mID")) is not int:
        return fields
    fields = dict(fields, mID=te["mID"])
    if machine is not None:
        fields.update(machineCategory=machine.category, machineClass=machine.class_name)
    return fields


def _legacy_alias(te):
    """A custom name must not impersonate a different registered machine."""
    name = te.get("machineName")
    if not isinstance(name, str) or not name.strip():
        return None
    from ..machines import registry
    if name.strip().casefold() in registry().exact_names:
        return None
    return name


def _registered_aliases(machine):
    return (machine.label, machine.class_name, machine.class_name.rsplit(".", 1)[-1],
            machine.category, machine.display, machine.display_zh)


class _SelectorExceptions:
    """Remember when the catalog alone cannot describe the excluded machines.

    A pipe host can reuse a controller's ID, and signature matching can find
    a known controller under a new ID. Never export custom names or NBT from
    the filtered-out records. A compact overflow flag blocks further inference.
    """

    def __init__(self):
        self.excluded = set()
        self.custom_aliases = False
        self.overflow = False

    def observe(self, te, machine, profile):
        if self.overflow:
            return
        if _legacy_alias(te):
            self.custom_aliases = True
        mid = te.get("mID")
        if machine is not None and profile is not None and profile.machine_for_id(mid) is machine:
            return
        if type(mid) is int:
            self.excluded.add(str(mid))
        if machine is not None:
            self.excluded.update(name.casefold() for name in _registered_aliases(machine) if name)
        self.custom_aliases = True
        if len(self.excluded) > 256:
            self.overflow = True

    def summary(self, pending):
        names = self.excluded | pending.excluded
        overflow = self.overflow or pending.overflow or len(names) > 256
        return {"excluded": [] if overflow else sorted(names), "overflow": overflow,
                "custom_aliases": self.custom_aliases or pending.custom_aliases}


def remember_selector(entry, te, machine, extractor, profile=None):
    """Retain selector input which the extractor's normalized fields can lose."""
    from ..machines import invalid_gt_id, registry
    if extractor is not None and not getattr(extractor, "builtin", False):
        # Plugin payloads may have their own unrelated 'machineName', 'raw'
        # or 'machineClass'. Save the selector inputs separately, without
        # copying unrelated NBT or depending on the plugin at replay time.
        entry["extractor"] = extractor.name
        source = {}
        if type(te.get("mID")) is int:
            source["mID"] = te["mID"]
        alias = _legacy_alias(te)
        if alias:
            source["machineName"] = alias
        if machine is not None:
            source["aliases"] = list(dict.fromkeys(a for a in _registered_aliases(machine) if a))
            source["machineCategory"] = machine.category
        entry["source_identity"] = source
    else:
        from .observations import validate_entry

        validate_entry(entry, profile=profile, machine=machine)
        if machine is not None and machine.label in registry().ambiguous_classes:
            entry["fields"]["machineClass"] = machine.class_name
        alias = _legacy_alias(te)
        if alias and alias != entry["fields"].get("machineName"):
            entry["machine_alias"] = alias
    if invalid_gt_id(te):
        entry["invalid_fields"] = sorted(set(entry.get("invalid_fields", ())) | {"mID"})
    return entry


def _matches_machine_filter(text: str, machine, extractor_name: str, te: dict, aliases=(), *,
                            plugin=False, raw_tile=False) -> bool:
    from ..machines import canonical_machine_name, registry
    wanted = canonical_machine_name(text)
    if not wanted or wanted in ("all", "*"):
        return True

    def normalise(value):
        return "".join(ch for ch in str(value).lower() if ch.isalnum())

    if wanted.removeprefix("-").isdecimal():
        return type(te.get("mID")) is int and te["mID"] == int(wanted)
    if wanted in ("multiblock", "machine", "hatch", "pipe", "storage", "other"):
        if machine is None and (raw_tile or (plugin and not aliases)):
            # NBT can contain arbitrary keys named like registration metadata.
            return False
        category = machine.category if machine is not None else te.get("machineCategory")
        return category == wanted
    # A registered selector always means that machine, even when a plugin
    # happens to use the same name for a different source.
    registered = wanted.casefold() in registry().exact_names
    if plugin and registered:
        extractor_name = ""
    if wanted.casefold() in registry().ambiguous_names:
        if machine is not None:
            return wanted in (machine.label, machine.class_name, machine.class_name.rsplit(".", 1)[-1])
        if plugin:
            return wanted in aliases
        return wanted == extractor_name or (not raw_tile and wanted == te.get("machineClass"))
    candidates = {extractor_name.casefold()}
    candidates.update(alias.casefold() for alias in aliases if isinstance(alias, str))
    if machine is not None:
        candidates.update(name.casefold() for name in _registered_aliases(machine) if name)
    legacy = _legacy_alias(te)
    if legacy and not (plugin and registered):
        candidates.add(legacy.casefold())
    mte_id = te.get("mID")
    if isinstance(mte_id, int):
        candidates.add(str(mte_id))
    if wanted in candidates:
        return True
    if registered:
        return False
    # Accept the historical short names too: "QuantumComputer" should select
    # MTEQuantumComputer, and "turbine" every turbine class.
    needle = normalise(wanted)
    if not needle:
        return False
    return any(needle in normalise(candidate) for candidate in candidates)


def matches_machine(entry, wanted, profile=None, *, live=False):
    """Apply scan's ID, label, class, translation and short-name matching to a saved row."""
    if not entry:
        return False
    if live:
        from ..live.convert import matches_live_machine
        return matches_live_machine(entry, wanted, profile)
    validate_offline_machine(wanted)
    fields = entry.get("fields") or {}
    label = entry.get("machine") or ""
    identity = entry.get("source_identity")
    if isinstance(identity, dict) and entry.get("extractor"):
        return _matches_machine_filter(wanted, None, entry["extractor"], identity,
                                       identity.get("aliases", ()), plugin=True)
    if "mID" not in fields and isinstance(fields.get("raw"), dict):
        fields = {**fields, "mID": fields["raw"].get("mID")}
    if not wanted or wanted.strip().removeprefix("-").isdecimal():
        return _matches_machine_filter(wanted, None, label, fields)

    from ..machines import registry
    from .identity import offline_registration
    catalog = registry()
    if isinstance(profile, str):
        profile = catalog.profile_named(profile)
    elif not hasattr(profile, "machine_for_id"):
        profile = None
    aliases = [fields.get(key) for key in (
        "machineDisplay", "machineDisplayZh", "machineCategory", "machineClass",
    )]
    resolved = offline_registration(label, fields, [profile] if profile else reversed(catalog.profiles))
    # A plugin can keep the registered ID and class but owns its own selector.
    # Older snapshots have no extractor tag. Infer a built-in only if its
    # saved label actually agrees with the registration, not from class alone.
    extractor = entry.get("extractor")
    if isinstance(extractor, str) and extractor:
        aliases.append(extractor)
    elif ((resolved is not None and label in (resolved.label, resolved.class_name))
          or (label == "GTMetaPipe" and fields.get("machineCategory") == "pipe")):
        aliases.append("GTMachineProfile")
    alias = entry.get("machine_alias")
    if not alias and isinstance(fields.get("extra"), dict):
        alias = fields["extra"].get("machineName")
    if isinstance(alias, str):
        aliases.append(_legacy_alias({"machineName": alias}))
    return _matches_machine_filter(wanted, resolved, label, fields, aliases)


def collect(
    world: WorldSource,
    dims: List[str],
    extractor_for,
    machine_filter: Optional[str] = None,
    limit: Optional[int] = None,
    needle: ChunkNeedle = None,
    jobs: int = 1,
    filter_rules=None,
    include_fallback: bool = False,
    stats=None,
    cancel=None,
    progress=None,
    report: dict = None,
    dimension_progress=None,
    bounds=None,
    verify_coverage=False,
) -> Snapshot:
    """Walk a world and collect every tile entity matched by an extractor.

    ``include_fallback=False`` keeps only real multiblocks; single machines and
    hatches are available with ``--all``.

    Resolve a machine once and pass the result to its extractor. If a save
    lacks version metadata, earlier candidates may need re-evaluation when
    machine evidence selects a profile. Never pre-read a later region just
    to infer the version of a limited result.
    """
    from ..machines import (
        canonical_machine_name, finish_profile_detection, gt_identity, invalid_gt_id, prepare_scan_profile,
        registry, resolve_machine, scan_report, scan_scope,
    )

    snapshot = Snapshot(source=str(world.path), world_name=world.name)
    validate_offline_machine(machine_filter)
    wanted = canonical_machine_name(machine_filter)
    names = [rule[0] for rule in (filter_rules or ())]
    selection = Selection(names, filter_rules)
    provisional = Selection(names, filter_rules)
    tentative_ids = set()
    positions = _CandidatePositions()
    pending_positions = _CandidatePositions()
    exceptions = _SelectorExceptions()
    pending_exceptions = _SelectorExceptions()
    # An explicit --mte/--machine filter is the user saying "I want this one",
    # so it overrides the default multiblocks-only gate (otherwise asking for a
    # hatch silently returns nothing).
    explicit = bool(wanted and wanted.lower() not in ("all", "*"))

    def rows():
        # A capped walk must not enqueue the remaining regions speculatively.
        options = dict(needle=needle, jobs=1 if limit else jobs, stats=stats, cancel=cancel)
        # Browsing can restrict I/O to physical slots. A verdict cannot:
        # a misplaced entity may claim this position from a different slot.
        if bounds is not None and not detecting and not verify_coverage:
            options["bounds"] = bounds
            if report is not None:
                report["position_pruned"] = True
        if dimension_progress is None:
            yield from iter_scan_rows(world, dims, progress=progress, **options)
            return
        for index, dim in enumerate(dims):
            def update(done, total, index=index, dim=dim):
                fraction = (index + done / max(1, total)) / len(dims)
                dimension_progress(fraction, dim, len(snapshot.entries))

            yield from iter_scan_rows(world, [dim], progress=update, **options)
            update(1, 1)

    def possibly_inside(te):
        # Known coordinates can rule a row out. Unknown ones must still
        # reach the target and position audit before dropping the row.
        for index, axis in enumerate(("x", "y", "z")):
            value = te.get(axis)
            if (type(value) is int or type(value) is float and value.is_integer()) and not (
                    bounds[index] <= value <= bounds[index + 3]):
                return False
        return True

    def entry_for(row, machine, profile, *, replayable=False):
        dim, chunk_x, chunk_z, te = row
        try:
            extractor = extractor_for(te, machine, profile)
        except TypeError:
            # Third-party callable that only accepts the tile entity.
            extractor = extractor_for(te)
        target = extractor is not None and (
            not wanted or _matches_machine_filter(wanted, machine, extractor.name, te, raw_tile=True,
                                                  plugin=not getattr(extractor, "builtin", False)))
        if target and not include_fallback and not explicit:
            if machine is not None and machine.category != "multiblock":
                target = False
            if machine is None and getattr(extractor, "builtin", False) and extractor.name == "GTMachine":
                target = False
        if report is not None:
            valid = (pending_positions if replayable else positions).observe(dim, te, target)
        elif bounds is not None:
            valid = _valid_position(dim, (te.get("x"), te.get("y"), te.get("z")))
        if not target:
            # A selector or a missing extractor can hide the row before
            # Selection.observe sees it. Record this unresolved identity here.
            if report is not None and invalid_gt_id(te):
                selection.invalid_fields.add("mID")
            if report is not None and extractor is not None:
                (pending_exceptions if replayable else exceptions).observe(te, machine, profile)
            return None
        if bounds is not None and not valid:
            return None
        label = (machine.label if machine is not None and getattr(extractor, "builtin", False)
                 else extractor.name)
        fields = extractor.extract_resolved(te, machine, profile)
        if fields is None:
            fields = extractor.extract(te)
        fields = preserve_machine_identity(fields, te, machine, extractor)
        entry = make_entry(dim, (chunk_x, chunk_z), (te.get("x"), te.get("y"), te.get("z")),
                           label, fields)
        remember_selector(entry, te, machine, extractor, profile)
        if report is not None:
            (provisional if replayable else selection).observe(entry)
        if filter_rules and not entry_matches(entry, filter_rules):
            return None
        return entry

    with scan_scope(), tempfile.SpooledTemporaryFile(max_size=_PROFILE_BUFFER_BYTES) as history:
        detecting = prepare_scan_profile(world)
        pending = []
        for row, can_vote in rows():
            te = row[3]
            selected = bounds is None or possibly_inside(te)
            if not selected and not detecting:
                continue
            machine, profile = resolve_machine(te, vote=can_vote)
            candidate = detecting and type(te.get("mID")) is int and gt_identity(te)
            if candidate:
                if report is not None and selected:
                    tentative_ids.add(te["mID"])
                # Include earlier filter misses too. A name may change when
                # evidence from another dimension pins the pack. Only the
                # primitive NBT rows we encode here are ever unmarshalled.
                if selected:
                    pending.append(history.write(marshal.dumps(row)))
                if finish_profile_detection():
                    detecting = False
                    snapshot.entries.clear()
                    # Replay can change both the label and the available fields.
                    # Keep non-GT plugin observations, discard provisional GT ones.
                    provisional = Selection(names, filter_rules)
                    pending_positions = _CandidatePositions()
                    pending_exceptions = _SelectorExceptions()
                    history.seek(0)
                    for item in pending:
                        if cancel is not None and cancel.is_set():
                            raise ScanCancelled()
                        if isinstance(item, int):
                            original = marshal.loads(history.read(item))
                            entry = entry_for(original, *resolve_machine(original[3]))
                        else:
                            entry = item
                        if entry is not None:
                            snapshot.entries.append(entry)
                        if limit and len(snapshot.entries) >= limit:
                            break
                    pending.clear()
                    history.close()
                    if limit and len(snapshot.entries) >= limit:
                        break
                    continue
            if not selected:
                continue
            entry = entry_for(row, machine, profile, replayable=candidate)
            if entry is not None:
                if detecting and not candidate:
                    # Preserve non-GT plugin results without calling them twice.
                    pending.append(entry)
                snapshot.entries.append(entry)
            if limit and len(snapshot.entries) >= limit:
                break
        # Captured before the scope closes: end_scan() clears the auto-detection
        # state, so reading the report afterwards would always be empty.
        if report is not None:
            report.update(scan_report())
            report["selection"] = selection.summary(provisional)
            report["identity_observed"] = selection.identity_observed or provisional.identity_observed
            report["selector_exceptions"] = exceptions.summary(pending_exceptions)
            # An ID common to several versions need not be ambiguous: only
            # different identities make a tie consequential for selection.
            ambiguous_ids = []
            if detecting and report.get("ambiguous"):
                profiles = registry().profiles
                for mid in tentative_ids:
                    variants = {(machine.class_name, machine.label) for pack in profiles
                                if (machine := pack.machine_for_id(mid)) is not None}
                    if len(variants) > 1:
                        ambiguous_ids.append(mid)
            report["ambiguous_ids"] = sorted(ambiguous_ids)
            report["resolved"] = int(report.get("resolved") or 0) + len(snapshot.entries)
    snapshot.entries.sort(key=_entry_sort_key)
    if report is not None:
        report["duplicates"], report["invalid"] = positions.issues(pending_positions)
    return snapshot


def _entry_sort_key(entry):
    """Stable ordering that tolerates missing/mistyped coordinates."""
    position = entry.get("pos") or ()
    parts = []
    for value in position:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parts.append((0, value))
        else:
            parts.append((1, str(value)))
    return dimension_key(entry.get("dim")), tuple(parts)
