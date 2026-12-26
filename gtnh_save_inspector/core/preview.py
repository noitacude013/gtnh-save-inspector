"""Track the omitted part of bounded NBT previews, separately from visible fields."""

from __future__ import annotations

import hashlib
import math
import re
from urllib.parse import unquote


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


def ambiguous_path(entry, path):
    """A pre-1.3.2 truncated dict may have hidden a preferred literal key."""
    if len(path) < 3 or "preview_count" in entry:
        return False
    node = entry.get("fields")
    hashes = entry.get("preview_hashes") or {}
    parent = ""
    # For a.b.c, only truncating 'a' could hide 'b.c'. A direct child
    # (the last component) always wins if it is visible.
    for key in path[:-2]:
        node = node[key]
        parent = child_path(parent, key)
        if parent in hashes or unquote(parent) in hashes or has_preview_marker(node):
            return True
    return False


def preview_unknown(entry, name):
    """Whether a missing path may have been omitted rather than absent."""
    from ..filters import field_path, resolve_field

    if resolve_field(entry, name) is not None:
        return False
    name = name.removeprefix("fields.")
    path = field_path(entry.get("fields") or {}, name)
    if path and ambiguous_path(entry, path):
        return True
    paths = entry.get("preview_hashes") or {}
    parent = name.rpartition(".")[0]
    while parent:
        if parent in paths or _mask_path(entry.get("fields", {}), parent) in paths:
            return True
        container = resolve_field(entry, parent)
        if container is not None:
            return "preview_count" not in entry and has_preview_marker(container)
        parent = parent.rpartition(".")[0]
    return False


def _markers(value, path):
    marker = has_preview_marker(value)
    if path and (marker or isinstance(value, dict) and "..." in value):
        # A literal '...' may have occupied the display marker slot. It can
        # identify a legacy digest, but is not itself proof of truncation.
        yield path, marker
    if isinstance(value, dict):
        for name, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _markers(item, child_path(path, name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, (dict, list)):
                yield from _markers(item, "%s[%d]" % (path, index))


def _mask_path(fields, name):
    """Follow the same literal-key precedence as field_path, plus list indices."""
    path = ""
    node = fields
    while isinstance(node, (dict, list)):
        if isinstance(node, dict):
            if name in node:
                return child_path(path, name)
            key = re.split(r"\.|\[[0-9]+\]", name, maxsplit=1)[0]
            if key not in node:
                break
            path = child_path(path, key)
            node = node[key]
            name = name[len(key):]
        else:
            match = re.match(r"\[([0-9]+)\]", name)
            if not match or len(match[1]) > 10 or int(match[1]) >= len(node):
                break
            node = node[int(match[1])]
            path += match[0]
            name = name[match.end():]
        if not name:
            return path
        name = name.removeprefix(".")
    return None


def _preview_masks(path, before, after):
    # A literal "box.sub" takes precedence over box -> sub in CLI selectors.
    # Never grant the same dotted selector to both hidden subtrees.
    masks = []
    for end in [m.start() for m in re.finditer(r"\.|\[[0-9]+\]", path)] + [len(path)]:
        prefix = path[:end]
        name = unquote(prefix)
        resolved = {_mask_path(entry.get("fields", {}), name) for entry in (before, after)}
        resolved.discard(None)
        if not resolved or resolved == {prefix}:
            masks.append(name)
    return masks


def _capture_hashes(entry, version, missing):
    """Read canonical paths and audit each omission, not just the first."""
    hashes = entry.get("preview_hashes") or {}
    expected = entry.get("preview_count")
    if version not in ("1.3", "1.3.1") and type(expected) is int and expected == len(hashes):
        # A literal NBT field can look exactly like a display marker. New
        # writers explicitly record zero for such untruncated payloads.
        return hashes
    fields = entry.get("fields") or {}
    if (version in ("1.3", "1.3.1") and entry.get("machine") == "MTEResearchStation"
            and isinstance(fields.get("heldItem"), dict)
            and {"id", "damage", "count"} <= fields["heldItem"].keys()):
        # An older item decoder discarded visible custom tags even when
        # there was no truncation marker. Its tail digest cannot recover them.
        missing.add("heldItem")

    # 1.3 joined all keys verbatim. 1.3.1 escaped the children only. A
    # collision cannot be disambiguated after one digest has been overwritten.
    markers = set()
    paths = {}
    for marker, omitted in _markers(fields, ""):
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
