"""Keep a byte array distinct from a compound with an identical hex field."""

from __future__ import annotations

import re


class ByteArrayView(dict):
    """Transient marker for a schema value before row normalization."""

    def __init__(self, raw, limit=None):
        super().__init__(hex=bytes(raw[:limit]).hex())
        if limit is not None:
            self["length"] = len(raw)


def _at(fields, keys):
    node = fields
    for key in keys:
        if isinstance(node, dict) and isinstance(key, str) and key in node:
            node = node[key]
        elif isinstance(node, (list, tuple)) and type(key) is int and 0 <= key < len(node):
            node = node[key]
        else:
            return None
    return node


def validate_byte_paths(entry):
    """Paths are relative to fields and retain literal keys and array indices."""
    paths = entry.get("byte_paths")
    if not isinstance(paths, list):
        raise ValueError("byte_paths must be an array")
    if type(entry.get("byte_count")) is not int or entry["byte_count"] != len(paths):
        raise ValueError("byte_count does not match byte_paths")
    seen = set()
    for keys in paths:
        if not isinstance(keys, list) or not keys:
            raise ValueError("invalid byte path")
        node = _at(entry.get("fields"), keys)
        if not isinstance(node, dict) or node.keys() not in ({"hex"}, {"hex", "length"}):
            raise ValueError("invalid byte path target")
        raw = node["hex"]
        if (not isinstance(raw, str) or len(raw) % 2 or not re.fullmatch("[0-9a-f]*", raw)
                or ("length" in node and (type(node["length"]) is not int
                                         or node["length"] < len(raw) // 2))):
            raise ValueError("invalid byte array")
        path = tuple(keys)
        if path in seen:
            raise ValueError("duplicate byte path")
        seen.add(path)


def byte_type_changes(before, after):
    """Raw bytes and an NBT compound can present exactly the same JSON data."""
    left = {tuple(p) for p in before.get("byte_paths", ())}
    right = {tuple(p) for p in after.get("byte_paths", ())}
    for keys in sorted(left ^ right, key=repr):
        other = after if keys in left else before
        if isinstance(_at(other.get("fields"), keys), dict):
            yield keys, keys in left
