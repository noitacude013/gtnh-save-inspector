"""Track the omitted part of bounded NBT previews, separately from visible fields."""

from __future__ import annotations

import hashlib
import math
import re
from urllib.parse import unquote

from .byte_values import byte_type_changes
from .equality import number_token, same_value
from ..measurements import DecimalReading, INVALID_READING

# The writer and the evidence verifier use the same display limits.
CONTAINER_LIMIT = 8
DYNAMIC_LIMIT = 16
EXTRA_LIMIT = 32
BYTE_LIMIT = 32
# Plugins could define these business fields before row metadata used the names.
SHADOWABLE_METADATA = frozenset(("extractor", "source_identity", "preview_count",
                                 "preview_kinds", "preview_equality", "byte_paths", "byte_count"))
_STEP = re.compile(r"\.|\[([0-9]+)\]")
_NUMERIC = "numeric-v1"


def shadows_child(name, values):
    """A literal key can shadow either a named child or an array element."""
    # In "slot[0].energy" the parent may be the literal key "slot[0]",
    # even when no key named "slot" exists.
    return any(name[:step.start()] in values for step in _STEP.finditer(name))


def child_path(parent, key):
    """Encode literal key delimiters, leaving ordinary dotted paths unchanged."""
    key = (str(key).replace("%", "%25").replace(".", "%2E").replace("[", "%5B")
           .replace("]", "%5D").replace(",", "%2C"))
    return parent + "." + key if parent else key


class PreviewHashes(dict):
    """Collect evidence and note invalid hidden readings during the same walk."""

    def __init__(self):
        super().__init__()
        self.invalid = set()
        self.kinds = {}
        self.legacy = {}

    def record(self, path, tail, kind, *, original=None):
        self[path], changed = _digest(tail, invalid=self.invalid, path=path)
        # Only make a second pass if numeric normalization changed the
        # spelling. Ordinary integer counters and byte arrays take one pass.
        if changed or original is not None:
            prior = _digest(tail if original is None else original, representation=True)[0]
            if prior != self[path]:
                self.legacy[path] = prior
        self.kinds[path] = kind

    def merge(self, name, parts, source):
        """Rename individual paths and combine many-to-one aliases identically."""
        def combine(values):
            return next(iter(values.values())) if len(values) == 1 else fingerprint(values)

        self[name] = combine(parts)
        if not source.legacy.keys().isdisjoint(parts):
            self.legacy[name] = combine({key: source.legacy.get(key, value)
                                         for key, value in parts.items()})

    def equality_info(self):
        # Associate the two tables with one another. This detects accidental
        # omissions or mixed metadata, not intentional edits to a save.
        return {"mode": _NUMERIC, "legacy": self.legacy,
                "checksum": fingerprint([_NUMERIC, self, self.kinds, self.legacy])}

    def clip_map(self, path, visible, tail, *, original=None):
        """A user key named '...' must not be mistaken for our size hint."""
        self.record(path, tail, "literal" if "..." in visible else "map", original=original)
        visible.setdefault("...", "%d more" % len(tail))


def fingerprint(value, *, invalid=None, path=None):
    """Hash typed values without materialising a JSON copy of a large inventory."""
    return _digest(value, invalid=invalid, path=path)[0]


def _digest(value, *, invalid=None, path=None, representation=False):
    digest = hashlib.sha256()
    changed = False

    def emit(item):
        nonlocal changed
        if isinstance(item, dict) and (representation or not isinstance(item, DecimalReading)):
            digest.update(b"{")
            for key in sorted(item):
                emit(key)
                emit(item[key])
            digest.update(b"}")
        elif isinstance(item, (list, tuple)):
            digest.update(b"[")
            for element in item:
                emit(element)
            digest.update(b"]")
        else:
            if item is INVALID_READING:
                if invalid is not None:
                    invalid.add(path)
                tag, data = b"?", b""
            elif isinstance(item, (bytes, bytearray, memoryview)):
                tag, data = b"b", item
            elif isinstance(item, str):
                tag, data = b"s", item.encode("utf-8", "surrogatepass")
            elif type(item) is float and not math.isfinite(item):
                if invalid is not None:
                    invalid.add(path)
                tag, data = b"v", repr(item).encode("ascii")
            elif not representation and (type(item) in (int, float) or isinstance(item, DecimalReading)):
                token = number_token(item)
                changed |= type(item) is not int or "e" in token
                tag, data = b"v", token.encode("ascii")
            else:
                tag, data = b"v", repr(item).encode("ascii")
            digest.update(tag + len(data).to_bytes(8, "big"))
            digest.update(data)

    emit(value)
    return digest.hexdigest(), changed


def has_preview_marker(value):
    """Older captures only recorded size markers on the displayed value."""
    if isinstance(value, dict):
        if isinstance(value.get("..."), str) and re.fullmatch(r"[1-9][0-9]* more", value["..."]):
            return True
        return (type(value.get("length")) is int and isinstance(value.get("hex"), str)
                and value["length"] * 2 > len(value["hex"]))
    return (isinstance(value, list) and bool(value) and isinstance(value[-1], str)
            and bool(re.fullmatch(r"\.\.\. [1-9][0-9]* more", value[-1])))


_EOH_MAPS = ("itemOutput", "fluidOutput")
_PREFIX_WRITERS = ("1.2", "1.3", "1.3.0", "1.3.1", "1.3.2")
PREVIEW_KINDS = ("map", "literal", "list", "bytes", "stack", "merged", "upgrades")


class _LegacyHashes(dict):
    """Remember pre-1.3.3 key ordering without adding fields to snapshot JSON."""


class _LegacyPluginFields(dict):
    """Old compact snapshots could drop a null literal hiding a nested key."""


class _LegacyOutput(dict):
    """Keys possibly merged by stripping the old Eye of Harmony prefix."""

    def __init__(self, value, uncertain):
        super().__init__(value)
        self.uncertain = uncertain


def _lost_output_keys(root, value, hashes):
    # Eight distinct visible keys plus the size hint prove that no
    # visible pair merged. Even a child with its own digest might have
    # overwritten a second spelling before the old preview was saved.
    if root in hashes and len(value) == CONTAINER_LIMIT + 1 and has_preview_marker(value):
        return set()
    return set(value)


def decoder_paths(family, path):
    """Map a root-renamed evidence path to each decoded value it describes."""
    if family == "MTEBECStorage" and (path == "condensate" or path.startswith(("condensate.", "condensate["))):
        return path, "condensateStacks" + path[len("condensate"):]
    if family == "MTEForgeOfGods" and path.startswith("upgrades."):
        from ..machine_decoders import UPGRADE_SUFFIXES

        # The source key is already escaped. Keep literal dots, brackets
        # and percent signs encoded, including those in the upgrade index.
        raw = path[len("upgrades."):]
        step = _STEP.search(raw)
        key = raw[:step.start()] if step else raw
        for suffix, member in UPGRADE_SUFFIXES.items():
            if key.endswith(suffix):
                return ("upgrades." + key.removesuffix(suffix) + "." + member + raw[len(key):],)
    return (path,)


def _legacy_upgrade_hints(entry, kinds, invalid):
    upgrades = entry.get("fields", {}).get("upgrades")
    if not isinstance(upgrades, dict) or not isinstance(upgrades.get("..."), dict):
        return
    hint = upgrades["..."]
    # A full group plus an extra entry is definitive. With fewer
    # entries the hint may have overwritten a real reading at '...'.
    counts = {member: sum(isinstance(v, dict) and member in v for v in upgrades.values())
              for member in ("item", "count")}
    for member, visible in counts.items():
        value = hint.get(member)
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]* more", value):
            continue
        if visible != DYNAMIC_LIMIT + 1:
            if kinds.get("upgrades") == "map" and DYNAMIC_LIMIT + 1 in counts.values():
                # The other member accounts for the sole truncated
                # group. This literal reading only resembles a hint.
                continue
            invalid.add("upgrades.%2E%2E%2E." + member)
        del hint[member]
    if not hint:
        del upgrades["..."]
    if "upgrades" in kinds:
        kinds["upgrades"] = "merged"


def _legacy_decoder_paths(entry):
    family = entry.get("machine")
    if family not in ("MTEBECStorage", "MTEForgeOfGods") or entry.get("extractor"):
        return
    hashes = entry.get("preview_hashes", {})
    kinds = entry.get("preview_kinds", {})
    invalid = set(entry.get("invalid_fields", ()))
    if family == "MTEForgeOfGods" and "upgrades" in hashes:
        _legacy_upgrade_hints(entry, kinds, invalid)
    # Only repair complete metadata. Preserve count mismatches and
    # contradictory aliases as evidence of an unverified snapshot.
    if (hashes and entry.get("preview_count") == len(hashes)
            and ("preview_kinds" not in entry or kinds.keys() == hashes.keys())):
        for table in (hashes, kinds):
            migrated = {}
            for path, value in table.items():
                for public in decoder_paths(family, path):
                    if public in migrated and migrated[public] != value:
                        invalid.add(public)
                    migrated[public] = value
            table.clear()
            table.update(migrated)
        entry["preview_count"] = len(hashes)
    if invalid:
        entry["invalid_fields"] = sorted({p for name in invalid for p in decoder_paths(family, name)})


def mark_legacy_previews(data, version):
    """Translate EOH paths and remember potentially lossy key selection."""
    from ..machine_decoders import EOH_PREFIX

    if version not in (*_PREFIX_WRITERS, "1.3.3", "1.3.4"):
        return
    for entry in data["entries"]:
        _legacy_decoder_paths(entry)
        if version not in _PREFIX_WRITERS:
            continue
        if entry.get("extractor"):
            fields = entry.get("fields")
            if isinstance(fields, dict) and all(value is not None for value in fields.values()):
                entry["fields"] = _LegacyPluginFields(fields)
            continue
        hashes = entry.get("preview_hashes")
        if entry.get("machine") != "MTEEyeOfHarmony":
            if hashes:
                entry["preview_hashes"] = _LegacyHashes(hashes)
            continue
        if isinstance(hashes, _LegacyHashes):
            continue
        migrated = _LegacyHashes()
        for name, digest in (hashes or {}).items():
            root, _, suffix = name.partition(".")
            if root in _EOH_MAPS and suffix.startswith(EOH_PREFIX):
                name = root + "." + suffix.removeprefix(EOH_PREFIX)
            if name in migrated:
                # The two source names collapsed to the same displayed key.
                entry["invalid_fields"] = sorted(set(entry.get("invalid_fields", ())) | {name})
            migrated[name] = digest
        if hashes:
            entry["preview_hashes"] = migrated
        fields = entry.get("fields", {})
        for root in _EOH_MAPS:
            value = fields.get(root)
            if isinstance(value, dict):
                uncertain = _lost_output_keys(root, value, migrated)
                if uncertain:
                    fields[root] = _LegacyOutput(value, uncertain)


def row_selector(entry, field):
    """Choose a single namespace for queries, masks and group evidence."""
    return (field in entry and not field.startswith("fields.")
            and not (field in SHADOWABLE_METADATA and field in (entry.get("fields") or {})))


def ambiguous_metadata(entry, field):
    """A removed plugin null can expose identically named row metadata."""
    fields = entry.get("fields")
    return (field in SHADOWABLE_METADATA
            and isinstance(fields, _LegacyPluginFields) and field in entry and field not in fields)


def ambiguous_path(entry, path, *, mask=False):
    """An older truncated dict may have hidden a preferred literal key."""
    node = entry.get("fields")
    if len(path) > 1 and isinstance(node, _LegacyPluginFields):
        return True
    if len(path) > 1 and isinstance(node, dict):
        output = node.get(path[0])
        if isinstance(output, _LegacyOutput) and path[1] in output.uncertain:
            # A changed child digest identifies the entire public child
            # for masking. It cannot establish any individual reading.
            return not (mask and len(path) == 2 and encoded_path(path) in entry.get("preview_hashes", {}))
        if ("..." in path[1:] or (mask and "$decimal" in path[1:])) and not entry.get("extractor"):
            parent = ""
            value = node
            for key in path:
                # A wire marker inside a verified number is not a field.
                # Ordinary dictionaries may still have this literal key.
                if isinstance(value, DecimalReading):
                    return True
                if key == "..." and _synthetic_hint(value, parent):
                    return True
                if isinstance(key, int):
                    if not isinstance(value, list) or key >= len(value):
                        break
                    parent += "[%d]" % key
                else:
                    if not isinstance(value, dict) or key not in value:
                        break
                    parent = child_path(parent, key)
                value = value[key]
    if len(path) < 3:
        return False
    hashes = entry.get("preview_hashes") or {}
    # In {"a": {"b": ...}, "a.b": ...}, the path "a.b.k" descends
    # through "a" first. If a preview omits "a", following the fallback
    # dotted parent would silently redirect the selector.
    if hashes:
        for index, key in enumerate(path[1:-1], 1):
            if (index == 1 and path[0] == "upgrades" and "upgrades" in hashes
                    and entry.get("machine") == "MTEForgeOfGods" and not entry.get("extractor")):
                # Old mergers sorted by the raw suffixed names. Only
                # newer writers certify that no hidden index shadows
                # this visible index or one of its member addresses.
                if (entry.get("preview_kinds", {}).get("upgrades") == "upgrades"
                        and ("." not in key or key.startswith("."))):
                    continue
                return True
            if isinstance(key, str) and "." in key and encoded_path(path[:index]) in hashes:
                return True
    counted = "preview_count" in entry
    if counted:
        if not isinstance(hashes, _LegacyHashes) and "preview_kinds" in entry:
            return False
        if (isinstance(hashes, _LegacyHashes) and entry.get("machine") == "MTEEyeOfHarmony"
                and path[0] in _EOH_MAPS and path[0] in hashes):
            return True
        # 1.3.2 did not protect array indices. 1.3.3 protected only the
        # first separator and missed literal parents such as "slot[0]".
        if not any(isinstance(key, int) or "[" in key or "." in key for key in path[1:]):
            return False
    parent = ""
    # For a.b.c, only truncating 'a' could hide 'b.c'. A direct child
    # (the last component) always wins if it is visible.
    for index, key in enumerate(path[:-2]):
        if isinstance(key, int):
            if not isinstance(node, list) or key >= len(node):
                return False
            parent += "[%d]" % key
        else:
            if not isinstance(node, dict) or key not in node:
                return False
            parent = child_path(parent, key)
        node = node[key]
        if counted and not any(isinstance(part, int) or "[" in part or "." in part
                               for part in path[index + 1:]):
            return False
        if (isinstance(node, dict)
                and (parent in hashes or unquote(parent) in hashes or has_preview_marker(node))):
            return True
    return False


def unverified_upgrade_members(entry, path):
    """A visible upgrade can have its other member outside a separate preview."""
    if (not path or len(path) != 2 or path[0] != "upgrades" or entry.get("extractor")
            or entry.get("machine") != "MTEForgeOfGods"
            or "upgrades" not in (entry.get("preview_hashes") or {})):
        return ()
    upgrades = entry["fields"]["upgrades"]
    if not isinstance(upgrades, dict) or not isinstance(upgrades.get(path[1]), dict):
        return ()
    value = upgrades[path[1]]
    # A group below the limit cannot hide another member. At the limit,
    # the merged digest does not tell which of the two groups overflowed.
    return tuple(member for member in ("item", "count") if member not in value and
                 sum(isinstance(v, dict) and member in v for v in upgrades.values()) >= DYNAMIC_LIMIT)


def preview_unknown(entry, name):
    """Whether a missing path may have been omitted rather than absent."""
    from ..filters import field_path, resolve_field

    if ambiguous_metadata(entry, name):
        return True
    if resolve_field(entry, name) is not None:
        return False
    name = name.removeprefix("fields.")
    fields = entry.get("fields") or {}
    path = field_path(fields, name)
    if path and ambiguous_path(entry, path):
        return True
    paths = entry.get("preview_hashes") or {}
    parent = name.rpartition(".")[0]
    while parent:
        if parent in paths or encoded_path(mask_path(entry.get("fields", {}), parent)) in paths:
            return True
        container = resolve_field(entry, parent)
        if container is not None:
            if "upgrades" in paths and parent.startswith("upgrades."):
                member = name[len(parent) + 1:].partition(".")[0]
                if member in unverified_upgrade_members(entry, field_path(fields, parent)):
                    return True
            return "preview_count" not in entry and has_preview_marker(container)
        parent = parent.rpartition(".")[0]
    return False


def _map_limits(path):
    if path == "extra":
        return (EXTRA_LIMIT,)
    if path.startswith("extra."):
        return (CONTAINER_LIMIT,)
    return (CONTAINER_LIMIT, DYNAMIC_LIMIT)


def _markers(value, path, *, counted, byte_paths=None):
    # Stored payloads are copied directly, without schema preview limits.
    if counted and path in ("stored", "storedEntries"):
        return
    if path and isinstance(value, dict) and "..." in value:
        limits = _map_limits(path)
        if has_preview_marker(value) and (not counted or len(value) - 1 in limits):
            yield path, "map"
        elif not counted or len(value) in limits:
            # A real '...' could have occupied the last display slot. It can
            # identify a digest, but is not itself proof of truncation.
            yield path, "literal"
    elif path and has_preview_marker(value):
        if isinstance(value, list):
            if not counted or len(value) == CONTAINER_LIMIT + 1:
                yield path, "list"
        elif not counted or (value.keys() == {"hex", "length"}
                            and len(value["hex"]) == 2 * BYTE_LIMIT
                            and (byte_paths is None or path in byte_paths)):
            yield path, "bytes"
    if isinstance(value, dict):
        for name, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _markers(item, child_path(path, name), counted=counted, byte_paths=byte_paths)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, (dict, list)):
                yield from _markers(item, "%s[%d]" % (path, index), counted=counted, byte_paths=byte_paths)


def _synthetic_hint(value, path):
    """Distinguish display hints from real '...' attributes on old and new rows."""
    if (not isinstance(value, dict) or "..." not in value
            or path in ("stored", "storedEntries")
            or path.startswith(("stored.", "stored[", "storedEntries.", "storedEntries["))):
        return False
    # An absent or contradictory kind cannot make an extra hint slot real.
    return (len(value) - 1 in _map_limits(path) and isinstance(value["..."], str)
            and bool(re.fullmatch(r"[1-9][0-9]* more", value["..."])))


def _without_hints(value, path):
    """Keep real keys in diffs but never compare them with generated display text."""
    result = value
    if isinstance(value, dict):
        if _synthetic_hint(value, path):
            result = value.copy()
            del result["..."]
        children = value.items()
    elif isinstance(value, list):
        children = enumerate(value)
    else:
        return value
    for key, child in children:
        if not isinstance(child, (dict, list)):
            continue
        address = (path + "[%d]" % key if isinstance(key, int) else child_path(path, key))
        fixed = _without_hints(child, address)
        if fixed is not child:
            if result is value:
                result = value.copy()
            result[key] = fixed
    return result


def _parent_key(node, name, arrays):
    # Preserve ordinary descent. A literal "slot[0]" may itself be a
    # parent, regardless of the presence of a field named "slot".
    head, dot, _ = name.partition(".")
    if dot and isinstance(node.get(head), dict):
        return head
    # GT compounds can have dots in their names (gt.covers). Prefer
    # the longest complete prefix when ordinary descent failed.
    for step in reversed(list(_STEP.finditer(name))):
        if step[1] and not arrays:
            continue
        key = name[:step.start()]
        if isinstance(node.get(key), list if step[1] else dict):
            return key
    return None


def mask_path(fields, name, *, arrays=True):
    """Resolve dictionary names consistently for field lookups and diff masks."""
    path = []
    node = fields
    while isinstance(node, (dict, list)):
        if isinstance(node, dict):
            if name in node:
                return (*path, name)
            key = _parent_key(node, name, arrays)
            if key is None:
                break
            name = name[len(key):]
        else:
            if not arrays:
                break
            match = _STEP.match(name)
            if not match or not match[1] or len(match[1]) > 10:
                break
            key = int(match[1])
            if key >= len(node) or str(key) != match[1]:
                break
            name = name[match.end():]
        path.append(key)
        node = node[key]
        if not name:
            return tuple(path)
        if isinstance(node, dict):
            if not name.startswith("."):
                break
            name = name[1:]
    return None


def encoded_path(keys):
    if keys:
        path = ""
        for key in keys:
            path = path + "[%d]" % key if isinstance(key, int) else child_path(path, key)
        return path
    return None


def selected_invalid_fields(entry, names):
    """Match encoded omission paths as well as legacy, unescaped readings."""
    invalid = entry.get("invalid_fields", ())
    if not invalid or not names or "fields" in names:
        return invalid
    requested = set()
    for name in names:
        public = name.removeprefix("fields.")
        keys = mask_path(entry.get("fields", {}), public, arrays=False)
        requested.add(encoded_path(keys) or public)
    return [field for field in invalid if any(
        field == name or field.startswith((name + ".", name + "["))
        or name.startswith((field + ".", field + "[")) for name in requested)]


def _preview_masks(path, before, after):
    # A literal "box.sub" takes precedence over box -> sub in CLI selectors.
    # Never grant the same dotted selector to both hidden subtrees.
    masks = []
    for end in [m.start() for m in _STEP.finditer(path)] + [len(path)]:
        prefix = path[:end]
        name = unquote(prefix)
        resolved = False
        for entry in (before, after):
            keys = mask_path(entry.get("fields", {}), name)
            if keys and (ambiguous_path(entry, keys, mask=True) or encoded_path(keys) != prefix):
                break
            resolved |= bool(keys)
        else:
            if resolved:
                masks.append(name)
    return masks


def _plugin_children(key, value):
    """Selectors that a dropped top-level literal could have shadowed."""
    if isinstance(value, dict):
        children = ((key + "." + name, child) for name, child in value.items())
    elif isinstance(value, list):
        children = (("%s[%d]" % (key, i), child) for i, child in enumerate(value))
    else:
        return
    for name, child in children:
        yield name
        yield from _plugin_children(name, child)


def _plugin_omissions(entry, peer, masked=None):
    fields = entry.get("fields") or {}
    if isinstance(fields, _LegacyPluginFields):
        # The compact writer could drop a literal null shadowing any
        # nested reading. A retained top-level null disproves compaction.
        opposite = peer.get("fields", {})
        for key, value in fields.items():
            if not isinstance(value, (dict, list)) or not value:
                continue
            # An unmasked container change is certain. Masking the parent
            # cannot also authorize loss of a separate literal "parent.key".
            if masked is None:
                if not same_value(value, opposite.get(key)):
                    continue
            elif key not in masked or same_value(value, opposite.get(key)):
                continue
            # A retained literal on the other side already establishes
            # a visible change, including a null exposing a nested value.
            if any(name not in fields and name not in opposite for name in _plugin_children(key, value)):
                yield child_path("", key)


def masked_plugin_gaps(before, after, masks):
    """Check a changed parent only if the caller may discount its changes."""
    if not any(isinstance(row.get("fields"), _LegacyPluginFields) for row in (before, after)):
        return set()
    masked = {key.removeprefix("fields.") for key in masks}
    return set(_plugin_omissions(before, after, masked)).union(_plugin_omissions(after, before, masked))


def _legacy_omissions(entry, version, hashes, other, missing, peer):
    missing.update(_plugin_omissions(entry, peer))
    fields = entry.get("fields") or {}
    if entry.get("extractor") or version not in _PREFIX_WRITERS:
        return
    for name, value in fields.items():
        if not isinstance(value, dict):
            continue
        # Stack recognition once ran on every map. Before 1.3.2 it also
        # dropped custom stack payloads without hashing them.
        if ((version != "1.3.2" or name == "stored")
                and value.keys() in ({"id", "damage", "count"}, {"name", "amount"})):
            missing.add(child_path("", name))
        if entry.get("machine") != "MTEEyeOfHarmony" or name not in _EOH_MAPS:
            continue
        # A changed child digest already proves a change at that address.
        # Equal digests cannot rule out an overwritten second spelling.
        paths = (child_path(name, key) for key in _lost_output_keys(name, value, hashes))
        if any(path not in hashes or path not in other or hashes[path] == other[path] for path in paths):
            missing.add(name)


def _capture_hashes(entry, version, missing):
    """Read canonical paths and audit each omission, not just the first."""
    hashes = entry.get("preview_hashes") or {}
    expected = entry.get("preview_count")
    fields = entry.get("fields") or {}
    counted = version not in ("1.3", "1.3.1") and type(expected) is int
    kinds = entry.get("preview_kinds")
    if kinds is not None and version not in _PREFIX_WRITERS:
        absent = kinds.keys() - hashes.keys()
        missing.update(absent)
        if absent:
            return hashes
        if kinds.keys() != hashes.keys() or expected != len(hashes):
            missing.add("<unlisted>")
            return hashes
    if counted and expected == len(hashes):
        # The count alone does not establish coverage. A missing digest
        # and an unrelated replacement can have exactly the same total.
        if not entry.get("extractor"):
            # A real compound may have precisely the shape of a clipped
            # byte array. New writers identify bytes explicitly. Old
            # complete compounds had count zero and no digest table.
            byte_paths = None
            if kinds is not None or "byte_paths" in entry or "preview_hashes" not in entry:
                byte_paths = {encoded_path(keys) for keys in entry.get("byte_paths", ())}
            markers = dict(_markers(fields, "", counted=True, byte_paths=byte_paths))
            if entry.get("machine") == "MTEForgeOfGods":
                # Here '...' is a real index, even at the map limit.
                markers.pop("upgrades", None)
            missing.update(path for path, kind in markers.items() if kind != "literal" and path not in hashes)
            # A literal '...' can occupy the hint slot in a clipped map.
            # Every extra field is compacted without decoder renames.
            # Reject a substitute digest even under the same extra root.
            for path in hashes:
                if unquote(_STEP.split(path, maxsplit=1)[0]) not in fields:
                    missing.add(path)
                elif kinds is not None and kinds.get(path) == "upgrades" and (
                        entry.get("machine") != "MTEForgeOfGods" or path != "upgrades"):
                    missing.add(path)
                elif kinds is not None and (kinds.get(path) in ("map", "literal", "list", "bytes")
                                            or path in markers) and kinds.get(path) != markers.get(path):
                    missing.add(path)
                elif path == "extra" or path.startswith("extra."):
                    if path not in markers or kinds is not None and kinds.get(path) != markers[path]:
                        missing.add(path)
        return hashes

    # 1.3 joined all keys verbatim. 1.3.1 escaped the children only. A
    # collision cannot be disambiguated after one digest has been overwritten.
    markers = set()
    paths = {}
    for marker, kind in _markers(fields, "", counted=counted):
        if kind != "literal":
            markers.add(marker)
        name = marker
        if version == "1.3":
            name = unquote(marker)
        elif version == "1.3.1":
            root, dot, tail = marker.partition(".")
            name = unquote(root) + dot + tail
        paths.setdefault(name, []).append(marker)
    result = {}
    for name, digest in hashes.items():
        candidates = paths.get(name, [name])
        if len(candidates) == 1:
            result[candidates[0]] = digest
        else:
            missing.update(candidates)
    omitted = markers - result.keys()
    missing.update(omitted)
    if "preview_count" in entry and (type(expected) is not int or expected != len(hashes)):
        # A normalized stack or a real '...' key can lack a visible marker.
        if not omitted:
            missing.add("<unlisted>")
    return result


def _comparison_hashes(entry, version, missing, *, legacy, representation):
    """Use a common format on both sides, never a mix of digest semantics."""
    gaps = set()
    hashes = _capture_hashes(entry, version, gaps)
    if gaps:
        # A missing digest also breaks the checksum. Report its precise
        # address only once, preserving the other entries in this table.
        missing.update(gaps)
        return hashes
    if legacy:
        return hashes
    info = entry.get("preview_equality")
    if not hashes and info is None:
        return hashes
    # Both the sparse fallback and its absence matter. A detached table
    # must not allow a changed omission to be treated as unchanged.
    original = (info or {}).get("legacy", {})
    if (not hashes or not info or info.get("mode") != _NUMERIC
            or not original.keys() <= hashes.keys()
            or info.get("checksum") != fingerprint([_NUMERIC, hashes, entry.get("preview_kinds"), original])):
        missing.update(hashes or ("<unlisted>",))
        return {}
    if representation and original:
        return {**hashes, **original}
    return hashes


def _align_previews(left, right, path, common, missing):
    """Compare only mutually visible keys after a change of truncation order."""
    if isinstance(left, DecimalReading) or isinstance(right, DecimalReading):
        return left, right
    if isinstance(left, dict) and isinstance(right, dict):
        a, b = left.copy(), right.copy()
        if path in common and left.keys() != right.keys():
            missing.add(path)
            for key in left.keys() - right.keys():
                del a[key]
            for key in right.keys() - left.keys():
                del b[key]
        for key in a.keys() & b.keys():
            if isinstance(a[key], (dict, list)):
                a[key], b[key] = _align_previews(a[key], b[key], child_path(path, key),
                                                 common, missing)
        return a, b
    if isinstance(left, list) and isinstance(right, list):
        a, b = left.copy(), right.copy()
        for index in range(min(len(a), len(b))):
            a[index], b[index] = _align_previews(a[index], b[index], "%s[%d]" % (path, index),
                                                 common, missing)
        return a, b
    return left, right


def _align_legacy_text(left, right, old_left, old_right, comparison):
    """A lossy reading cannot establish a change. Keep verifiable siblings."""
    from .nbt import legacy_text_loss

    if (old_left and legacy_text_loss(left)) or (old_right and legacy_text_loss(right)):
        comparison["unobserved_fields"] += 1
        return None, None
    if isinstance(left, DecimalReading) or isinstance(right, DecimalReading):
        return left, right
    if isinstance(left, dict) and isinstance(right, dict):
        a, b = left.copy(), right.copy()
        if ((old_left and any(map(legacy_text_loss, left)))
                or (old_right and any(map(legacy_text_loss, right)))):
            # A damaged key may correspond to a differently named sibling
            # on the other side. Only compare unambiguous common keys.
            unmatched = left.keys() ^ right.keys()
            unmatched.update(k for k in left.keys() & right.keys() if legacy_text_loss(k))
            comparison["unobserved_fields"] += len(unmatched)
            for key in unmatched:
                a.pop(key, None)
                b.pop(key, None)
        for key in a.keys() & b.keys():
            a[key], b[key] = _align_legacy_text(a[key], b[key], old_left, old_right, comparison)
        return a, b
    if isinstance(left, list) and isinstance(right, list):
        a, b = left.copy(), right.copy()
        for index in range(min(len(a), len(b))):
            a[index], b[index] = _align_legacy_text(a[index], b[index], old_left, old_right, comparison)
        return a, b
    return left, right


def note_preview_gaps(comparison, missing):
    comparison["preview_unverified"] = comparison.get("preview_unverified", 0) + len(missing)
    comparison["unobserved_fields"] += len(missing)
    comparison["preview_warning"] = "missing or incompatible preview evidence; recapture both inputs"
    if comparison["status"] == "comparable":
        comparison["status"] = "partial"
    if "preview_unverified" not in comparison["reasons"]:
        comparison["reasons"].append("preview_unverified")


def preview_changes(before, after, comparison, *, versions=(None, None)):
    """Return omitted changes and the two comparable portions of visible data."""
    from .legacy import _PRE_140

    missing = set()
    legacy = tuple(version == "1.2" or version in _PRE_140 for version in versions)
    representation = any(legacy)
    old = _comparison_hashes(before, versions[0], missing, legacy=legacy[0], representation=representation)
    new = _comparison_hashes(after, versions[1], missing, legacy=legacy[1], representation=representation)
    if old or new:
        comparison["preview_equality"] = "legacy-representation" if representation else _NUMERIC
        if representation:
            comparison["preview_note"] = ("Older previews distinguish numeric spellings. "
                                          "Recapture both inputs for numeric comparison of hidden values.")
    _legacy_omissions(before, versions[0], old, new, missing, after)
    _legacy_omissions(after, versions[1], new, old, missing, before)
    left, right = before.get("fields") or {}, after.get("fields") or {}
    if old or new or missing:
        if not before.get("extractor"):
            left = _without_hints(left, "")
        if not after.get("extractor"):
            right = _without_hints(right, "")
    old_left, old_right = (version in ("1.3", "1.3.1") and bool(entry.get("invalid_fields"))
                           and not entry.get("extractor")
                           for version, entry in zip(versions, (before, after)))
    if old_left or old_right:
        left, right = _align_legacy_text(left, right, old_left, old_right, comparison)
    # Writers since 1.3.4 choose the same visible keys. After
    # migrating decoder paths, a changed visible key is real evidence.
    same_order = all(version and version not in (*_PREFIX_WRITERS, "1.3.3") for version in versions)
    if versions[0] != versions[1] and not same_order and old and new:
        common = old.keys() & new.keys()
        if ((versions[0] in _PREFIX_WRITERS) != (versions[1] in _PREFIX_WRITERS)
                and before.get("machine") == after.get("machine") == "MTEEyeOfHarmony"):
            # Up through 1.3.2 the EOH tail used prefixed NBT names. A
            # repeated prefix can also make different source keys hash
            # identically across that boundary.
            missing.update(common.intersection(_EOH_MAPS))
        left, right = _align_previews(left, right, "", common, missing)
        # Pre-1.3.2 reason aliases came from the bounded preview. A lost
        # alias at that boundary is not evidence that the machine changed.
        for root, alias in (("shutDownReason", "shutdown"), ("checkRecipeResult", "checkRecipe")):
            if root in common and (left.get(alias) is None) != (right.get(alias) is None):
                missing.add(root)
                left.pop(alias, None)
                right.pop(alias, None)
        # A child preview present on only one side may have moved into the
        # other side's hidden parent. Avoid inventing an addition or removal.
        for path in old.keys() ^ new.keys():
            if any(path.startswith((parent + ".", parent + "[")) for parent in missing):
                missing.add(path)
    changes = {}
    if "byte_paths" in before or "byte_paths" in after:
        for keys, was_bytes in byte_type_changes(before, after):
            path = encoded_path(keys)
            other_version = versions[1] if was_bytes else versions[0]
            if other_version in ("1.2", "1.3", "1.3.0", "1.3.1", "1.3.2", "1.3.3"):
                # An older writer may have presented a byte array as a compound.
                missing.add(path)
            else:
                changes[path + ".__type__"] = {
                    "before": "byte_array" if was_bytes else "compound",
                    "after": "compound" if was_bytes else "byte_array",
                    "delta": None, "preview_masks": _preview_masks(path, before, after),
                }
    if "<unlisted>" in missing:
        missing.update(old.keys() ^ new.keys())
    if missing:
        note_preview_gaps(comparison, missing)
    for path in sorted((old.keys() | new.keys()) - missing):
        if old.get(path) != new.get(path):
            changes[path + ".__omitted__"] = {
                "before": old.get(path), "after": new.get(path), "delta": None,
                "preview_path": path,
                "preview_masks": _preview_masks(path, before, after),
            }
    return changes, left, right
