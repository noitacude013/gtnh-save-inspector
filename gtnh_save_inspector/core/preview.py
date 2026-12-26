"""Track the omitted part of bounded NBT previews, separately from visible fields."""

from __future__ import annotations

import hashlib
import re


def fingerprint(value):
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
        if parent in paths:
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
                yield from _markers(item, path + "." + name if path else name)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            if isinstance(item, (dict, list)):
                yield from _markers(item, "%s[%d]" % (path, index))


def preview_changes(before, after, comparison):
    """Compare unprojected previews without inferring a removal from old formats."""
    old = before.get("preview_hashes") or {}
    new = after.get("preview_hashes") or {}
    missing = set()
    if not old:
        missing.update(_markers(before.get("fields"), ""))
    if not new:
        missing.update(_markers(after.get("fields"), ""))
    if missing:
        comparison["preview_unverified"] = comparison.get("preview_unverified", 0) + len(missing)
        comparison["unobserved_fields"] += len(missing)
        comparison["preview_warning"] = "older previews lack fingerprints for omitted values"
        if missing.intersection(old.keys() | new.keys()) and comparison["status"] == "comparable":
            comparison["status"] = "partial"
            comparison["reasons"].append("preview_unverified")
    changes = {}
    for path in sorted((old.keys() | new.keys()) - missing):
        if old.get(path) != new.get(path):
            changes[path + ".__omitted__"] = {
                "before": old.get(path), "after": new.get(path), "delta": None,
                "preview_path": path,
            }
    return changes
