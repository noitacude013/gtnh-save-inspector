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


def _has_marker(value):
    """Older captures only recorded size markers on the displayed value."""
    if isinstance(value, dict):
        if isinstance(value.get("..."), str) and re.fullmatch(r"[1-9][0-9]* more", value["..."]):
            return True
        return (type(value.get("length")) is int and isinstance(value.get("hex"), str)
                and value["length"] * 2 > len(value["hex"]))
    return (isinstance(value, list) and bool(value) and isinstance(value[-1], str)
            and bool(re.fullmatch(r"\.\.\. [1-9][0-9]* more", value[-1])))


def preview_unknown(entry, name):
    """Whether a missing path may have been omitted rather than absent."""
    from ..filters import resolve_field

    if resolve_field(entry, name) is not None:
        return False
    paths = entry.get("preview_hashes") or {}
    parent = name.rpartition(".")[0]
    while parent:
        if parent in paths or _mask_path(entry.get("fields", {}), parent) in paths:
            return True
        container = resolve_field(entry, parent)
        if container is not None:
            return _has_marker(container)
        parent = parent.rpartition(".")[0]
    return False


def _markers(value, path):
    if _has_marker(value):
        yield path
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
            key = re.split(r"\.|\[[0-9]+\]", name, 1)[0]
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


def _capture_hashes(entry, legacy, missing):
    hashes = entry.get("preview_hashes") or {}
    if not hashes:
        missing.update(_markers(entry.get("fields"), ""))
        return hashes
    if not legacy:
        return hashes

    # 1.3 joined raw keys with dots. Reconstruct unique paths from the visible
    # markers. If multiple markers shared one digest the lost one is unknowable.
    paths = {}
    for marker in _markers(entry.get("fields"), ""):
        paths.setdefault(unquote(marker), []).append(marker)
    result = {}
    for name, digest in hashes.items():
        candidates = paths.get(name, [name])
        if len(candidates) == 1:
            result[candidates[0]] = digest
        else:
            missing.update(candidates)
    return result


def preview_changes(before, after, comparison, *, legacy=(False, False)):
    """Compare unprojected previews without inferring a removal from old formats."""
    missing = set()
    old = _capture_hashes(before, legacy[0], missing)
    new = _capture_hashes(after, legacy[1], missing)
    if missing:
        comparison["preview_unverified"] = comparison.get("preview_unverified", 0) + len(missing)
        comparison["unobserved_fields"] += len(missing)
        comparison["preview_warning"] = "older previews lack fingerprints for omitted values"
        lost_digest = (len(old) < len(before.get("preview_hashes") or {}) or
                       len(new) < len(after.get("preview_hashes") or {}))
        if (lost_digest or missing.intersection(old.keys() | new.keys())) and comparison["status"] == "comparable":
            comparison["status"] = "partial"
            comparison["reasons"].append("preview_unverified")
    changes = {}
    for path in sorted((old.keys() | new.keys()) - missing):
        if old.get(path) != new.get(path):
            changes[path + ".__omitted__"] = {
                "before": old.get(path), "after": new.get(path), "delta": None,
                "preview_path": path,
                "preview_masks": _preview_masks(path, before, after),
            }
    return changes
