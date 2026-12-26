"""Track the omitted part of bounded NBT previews, separately from visible fields."""

from __future__ import annotations

import hashlib
import math
import re
from urllib.parse import unquote

# The writer and the evidence verifier use the same display limits.
CONTAINER_LIMIT = 8
DYNAMIC_LIMIT = 16
EXTRA_LIMIT = 32
BYTE_LIMIT = 32
_STEP = re.compile(r"\.|\[([0-9]+)\]")


def shadows_child(name, values):
    """A literal key can shadow either a named child or an array element."""
    step = _STEP.search(name)
    return step is not None and name[:step.start()] in values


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

    def record(self, path, tail):
        self[path] = fingerprint(tail, invalid=self.invalid, path=path)


def fingerprint(value, *, invalid=None, path=None):
    """Hash typed values without materialising a JSON copy of a large inventory."""
    digest = hashlib.sha256()

    def emit(item):
        if isinstance(item, dict):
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
            if isinstance(item, (bytes, bytearray, memoryview)):
                tag, data = b"b", item
            elif isinstance(item, str):
                tag, data = b"s", item.encode("utf-8", "surrogatepass")
            else:
                if invalid is not None and type(item) is float and not math.isfinite(item):
                    invalid.add(path)
                # Python's scalar representations distinguish True, 1 and 1.0.
                tag, data = b"v", repr(item).encode("ascii")
            digest.update(tag + len(data).to_bytes(8, "big"))
            digest.update(data)

    emit(value)
    return digest.hexdigest()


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


class _LegacyHashes(dict):
    """Remember pre-1.3.3 key ordering without adding fields to snapshot JSON."""


class _LegacyPluginFields(dict):
    """Old compact snapshots could drop a null literal hiding a nested key."""


def mark_legacy_previews(data, version):
    """Translate EOH paths and remember potentially lossy key selection."""
    from ..machine_decoders import EOH_PREFIX

    if version not in ("1.2", "1.3", "1.3.0", "1.3.1", "1.3.2"):
        return
    for entry in data["entries"]:
        if entry.get("extractor"):
            fields = entry.get("fields")
            if fields and all(value is not None for value in fields.values()):
                entry["fields"] = _LegacyPluginFields(fields)
            continue
        hashes = entry.get("preview_hashes")
        if not hashes or isinstance(hashes, _LegacyHashes):
            continue
        if entry.get("machine") != "MTEEyeOfHarmony":
            entry["preview_hashes"] = _LegacyHashes(hashes)
            continue
        migrated = _LegacyHashes()
        for name, digest in hashes.items():
            root, _, suffix = name.partition(".")
            if root in _EOH_MAPS and suffix.startswith(EOH_PREFIX):
                name = root + "." + suffix.removeprefix(EOH_PREFIX)
            if name in migrated:
                # The two source names collapsed to the same displayed key.
                entry["invalid_fields"] = sorted(set(entry.get("invalid_fields", ())) | {name})
            migrated[name] = digest
        entry["preview_hashes"] = migrated


def ambiguous_metadata(entry, field):
    """A removed plugin null can expose identically named row metadata."""
    fields = entry.get("fields")
    return (field in ("extractor", "source_identity", "preview_count")
            and isinstance(fields, _LegacyPluginFields) and field in entry and field not in fields)


def ambiguous_path(entry, path):
    """An older truncated dict may have hidden a preferred literal key."""
    node = entry.get("fields")
    if len(path) > 1 and isinstance(node, _LegacyPluginFields):
        return True
    if len(path) < 3:
        return False
    hashes = entry.get("preview_hashes") or {}
    counted = "preview_count" in entry
    if counted:
        if not isinstance(hashes, _LegacyHashes):
            return False
        if entry.get("machine") == "MTEEyeOfHarmony" and path[0] in _EOH_MAPS and path[0] in hashes:
            return True
        # The 1.3.2 writer protected dotted selectors but not list indices.
        if not any(isinstance(key, int) for key in path):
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
        if counted and not any(isinstance(part, int) for part in path[index + 1:]):
            return False
        if (isinstance(node, dict)
                and (parent in hashes or unquote(parent) in hashes or has_preview_marker(node))):
            return True
    return False


def preview_unknown(entry, name):
    """Whether a missing path may have been omitted rather than absent."""
    from ..filters import field_path, resolve_field

    if ambiguous_metadata(entry, name):
        return True
    if resolve_field(entry, name) is not None:
        return False
    name = name.removeprefix("fields.")
    path = field_path(entry.get("fields") or {}, name)
    if path and ambiguous_path(entry, path):
        return True
    paths = entry.get("preview_hashes") or {}
    parent = name.rpartition(".")[0]
    while parent:
        if parent in paths or _encoded_path(mask_path(entry.get("fields", {}), parent)) in paths:
            return True
        container = resolve_field(entry, parent)
        if container is not None:
            return "preview_count" not in entry and has_preview_marker(container)
        parent = parent.rpartition(".")[0]
    return False


def _markers(value, path, *, counted):
    marker = has_preview_marker(value)
    if marker and counted:
        # Explicit counts distinguish small, literal marker-shaped values.
        # A real preview leaves all eight visible slots (or more for extra
        # and dynamic maps), or the first 32 bytes in hexadecimal.
        if isinstance(value, list):
            marker = len(value) == CONTAINER_LIMIT + 1
        elif path == "extra":
            marker = len(value) == EXTRA_LIMIT + 1
        elif value.keys() == {"hex", "length"}:
            marker = len(value["hex"]) == 2 * BYTE_LIMIT
        else:
            marker = len(value) in (CONTAINER_LIMIT + 1, DYNAMIC_LIMIT + 1)
    if path and (marker or isinstance(value, dict) and "..." in value):
        # A literal '...' may have occupied the display marker slot. It can
        # identify a legacy digest, but is not itself proof of truncation.
        yield path, marker
    if isinstance(value, dict):
        for name, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _markers(item, child_path(path, name), counted=counted)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, (dict, list)):
                yield from _markers(item, "%s[%d]" % (path, index), counted=counted)


def _walk_mask(fields, name):
    path = []
    node = fields
    while isinstance(node, (dict, list)):
        if isinstance(node, dict):
            if name in node:
                return (*path, name)
            match = _STEP.search(name)
            if not match:
                break
            key = name[:match.start()]
            if key not in node:
                break
            name = name[match.start():]
        else:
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


def mask_path(fields, name):
    """Use literal-key precedence for both visible changes and hidden tails."""
    path = _walk_mask(fields, name)
    if path:
        return path
    # A compound can itself have a dotted name, e.g. gt.covers.
    for step in reversed(list(_STEP.finditer(name))):
        root = name[:step.start()]
        if "." in root and root in fields:
            start = step.start() if step[1] else step.end()
            tail = _walk_mask(fields[root], name[start:])
            if tail:
                return (root, *tail)
    return None


def _encoded_path(keys):
    if keys:
        path = ""
        for key in keys:
            path = path + "[%d]" % key if isinstance(key, int) else child_path(path, key)
        return path
    return None


def _preview_masks(path, before, after):
    # A literal "box.sub" takes precedence over box -> sub in CLI selectors.
    # Never grant the same dotted selector to both hidden subtrees.
    masks = []
    for end in [m.start() for m in _STEP.finditer(path)] + [len(path)]:
        prefix = path[:end]
        name = unquote(prefix)
        for entry in (before, after):
            keys = mask_path(entry.get("fields", {}), name)
            if keys and (ambiguous_path(entry, keys) or _encoded_path(keys) != prefix):
                break
        else:
            masks.append(name)
    return masks


def _legacy_omissions(entry, version, hashes, missing):
    if entry.get("extractor") or version not in ("1.3", "1.3.1", "1.3.2"):
        return
    fields = entry.get("fields") or {}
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
        # Removing the EOH prefix could silently merge a pair of keys.
        # Unhashed custom values cannot rule out a lost counterpart.
        if name not in hashes:
            for key in value.keys() - {"numberOfItems", "numberOfFluids", "numberOfOutputs"}:
                path = child_path(name, key)
                if path not in hashes:
                    missing.add(path)


def _capture_hashes(entry, version, missing):
    """Read canonical paths and audit each omission, not just the first."""
    hashes = entry.get("preview_hashes") or {}
    expected = entry.get("preview_count")
    _legacy_omissions(entry, version, hashes, missing)
    fields = entry.get("fields") or {}
    counted = version not in ("1.3", "1.3.1") and type(expected) is int
    if counted and expected == len(hashes):
        # The count alone does not establish coverage. A missing digest
        # and an unrelated replacement can have exactly the same total.
        if not entry.get("extractor"):
            missing.update(path for path, omitted in _markers(fields, "", counted=True)
                           if omitted and path not in hashes)
        return hashes

    # 1.3 joined all keys verbatim. 1.3.1 escaped the children only. A
    # collision cannot be disambiguated after one digest has been overwritten.
    markers = set()
    paths = {}
    for marker, omitted in _markers(fields, "", counted=counted):
        if omitted:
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


def _align_previews(left, right, path, common, missing):
    """Compare only mutually visible keys after a change of truncation order."""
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


def preview_changes(before, after, comparison, *, versions=(None, None)):
    """Return omitted changes and the two comparable portions of visible data."""
    missing = set()
    old = _capture_hashes(before, versions[0], missing)
    new = _capture_hashes(after, versions[1], missing)
    left, right = before.get("fields") or {}, after.get("fields") or {}
    old_left, old_right = (version in ("1.3", "1.3.1") and bool(entry.get("invalid_fields"))
                           and not entry.get("extractor")
                           for version, entry in zip(versions, (before, after)))
    if old_left or old_right:
        left, right = _align_legacy_text(left, right, old_left, old_right, comparison)
    if versions[0] != versions[1] and old and new:
        common = old.keys() & new.keys()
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
    if "<unlisted>" in missing:
        missing.update(old.keys() ^ new.keys())
    if missing:
        comparison["preview_unverified"] = comparison.get("preview_unverified", 0) + len(missing)
        comparison["unobserved_fields"] += len(missing)
        comparison["preview_warning"] = "missing or incompatible preview evidence; recapture both inputs"
        if comparison["status"] == "comparable":
            comparison["status"] = "partial"
        if "preview_unverified" not in comparison["reasons"]:
            comparison["reasons"].append("preview_unverified")
    changes = {}
    for path in sorted((old.keys() | new.keys()) - missing):
        if old.get(path) != new.get(path):
            changes[path + ".__omitted__"] = {
                "before": old.get(path), "after": new.get(path), "delta": None,
                "preview_path": path,
                "preview_masks": _preview_masks(path, before, after),
            }
    return changes, left, right
