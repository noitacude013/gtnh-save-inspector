"""Field filters for entries: ``--where "progress>0"``.

Expressions are ``FIELD OP VALUE`` where OP is one of ``< <= = == != > >=``. Fields are looked
up on the entry itself (``machine``, ``dim``, ``pos``...) or inside ``fields``; dotted paths
descend into nested dictionaries (``stored.fluid.hydrogen``). Multiple ``--where`` flags are
combined with AND.
"""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Optional, Tuple

from .core.byte_values import ByteArrayView
from .core.preview import (
    SHADOWABLE_METADATA, PreviewHashes, ambiguous_metadata, ambiguous_path, encoded_path,
    has_preview_marker, mask_path,
)
from .measurements import DecimalReading, INVALID_READING, large_integral_reading as _large_integral_reading, reading

OPERATORS = ("<=", ">=", "!=", "==", "=", "<", ">")
_OPERATOR = re.compile("|".join(map(re.escape, OPERATORS)))


def _expects_number(field):
    from .field_catalog import scalar_fields
    name = field.removeprefix("fields.")
    if name.startswith(("extra.", "raw.")):
        return False
    return name in ("inventory.itemCount", "inventory.slotsUsed", "inventory.slots") or name in scalar_fields()


def _coerce(text: str, field: str):
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    # Decimal silently discards even misplaced underscores ("1e_2",
    # "1__0", "10_"). Keep ordinary names intact and require numeric
    # strings containing separators to be quoted explicitly.
    if "_" in text and re.fullmatch(r"[+\-\d.eE_]+", text) and any(c.isdecimal() for c in text):
        raise ValueError("invalid number %r (quote text or remove underscores)" % text)
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return Decimal(text)
    except InvalidOperation:
        # A broken exponent would otherwise become text, so a numeric
        # reading could satisfy e.g. "progress!=1e+" by type alone.
        if re.fullmatch(r"[+\-]?(?:\d+(?:\.\d*)?|\.\d+)[eE](?:[+\-].*|[0-9Oo.eE]*)", text):
            raise ValueError("invalid exponent in %r (quote text or correct the number)" % text) from None
        # Treat grouped digits and broken signs as input errors. A version
        # such as extra.pack=2.8.4 is still valid unquoted text.
        grouped = (any(c.isdecimal() for c in text) and re.fullmatch(r"[+\-−\d.,，\s'’_eE]+", text)
                   and not re.fullmatch(r"\d+(?:\.\d+){2,}", text))
        if grouped or (re.match(r"[+\-−]?(?:\d|\.\d)", text) and _expects_number(field)):
            raise ValueError("invalid number %r (quote text or correct the number)" % text) from None
    return text


def parse_where(expression: str) -> Tuple[str, str, object]:
    """Parse ``FIELD OP VALUE`` into (field, operator, expected)."""
    # Split on the first operator, preferring the longest at that position.
    # A quoted value can itself contain operators or be the empty string.
    op = _OPERATOR.search(expression) if isinstance(expression, str) else None
    if op:
        field = expression[:op.start()].strip()
        raw = expression[op.end():].strip()
        if field and "!" not in field and raw:
            quoted = raw[0] in "\"'"
            valid = (len(raw) >= 2 and raw[-1] == raw[0] if quoted
                     else raw[0] not in "<>=!" and not _OPERATOR.search(raw))
            if valid:
                try:
                    value = raw[1:-1] if quoted else _coerce(raw, field)
                except ValueError as exc:
                    raise ValueError("invalid --where expression %r (%s)" % (expression, exc)) from None
                if isinstance(value, Decimal) and (not value.is_finite() or not math.isfinite(float(value))):
                    raise ValueError("invalid --where expression %r (number must be finite)" % expression)
                if op.group() in ("<", "<=", ">", ">=") and type(value) not in (int, Decimal):
                    raise ValueError("invalid --where expression %r (expected a numeric threshold)" % expression)
                return field, op.group(), value
    raise ValueError(
        "invalid --where expression %r (expected FIELD OP VALUE, e.g. progress>0)" % expression
    )


def parse_filters(expressions: Optional[Iterable[str]]) -> List[Tuple[str, str, object]]:
    return [parse_where(expression) for expression in expressions or []]


def normalize_measurements(entry):
    """Preserve gaps and preview metadata, including in saved evidence."""
    missing = set(entry.get("invalid_fields") or ())
    byte_paths = []

    def clean(value, path):
        if value is INVALID_READING:
            missing.add(encoded_path(path))
            return None
        if isinstance(value, (bytes, bytearray, memoryview, ByteArrayView)):
            byte_paths.append(list(path))
            return dict(value) if isinstance(value, ByteArrayView) else dict(ByteArrayView(value))
        if type(value) is float:
            if not math.isfinite(value):
                missing.add(encoded_path(path))
                return None
            if _large_integral_reading(value):
                # Emit the same exact digits as TAG_Long and let --safe-integers
                # preserve them across JavaScript and snapshot round trips.
                return int(value)
        if isinstance(value, (dict, list, tuple)):
            if "preview_count" not in entry and has_preview_marker(value):
                # Mark real, user-supplied data shaped like a size marker.
                entry["preview_count"] = 0
            result = value
            data = value.items() if isinstance(value, dict) else enumerate(value)
            for key, child in data:
                if (type(child) not in (float, dict, list, tuple, bytes, bytearray, memoryview, ByteArrayView)
                        and child is not INVALID_READING):
                    continue
                fixed = clean(child, path + (key,))
                if fixed is not child:
                    if result is value:
                        result = value.copy() if isinstance(value, dict) else list(value)
                    result[key] = fixed
            return result
        return value

    fields = entry.get("fields")
    if fields:
        if isinstance(fields.get("_preview_hashes"), dict):
            fields = fields.copy()
            hashes = fields.pop("_preview_hashes")
            if isinstance(hashes, PreviewHashes):
                entry["preview_kinds"] = hashes.kinds
            entry["preview_hashes"] = dict(hashes)
            # New captures preserve dotted-key precedence before truncating.
            # Keep a count separate from the map so a partially stripped
            # snapshot cannot pass a strict comparison.
            entry["preview_count"] = len(entry["preview_hashes"])
            missing.update(fields.pop("_preview_invalid", ()))
        entry["fields"] = clean(fields, ())
    if byte_paths:
        entry["byte_paths"] = byte_paths
        entry["byte_count"] = len(byte_paths)
    if missing:
        entry["invalid_fields"] = sorted(missing)
    return entry


def field_path(fields, field):
    """Find the actual keys, including GT keys with dots inside a container."""
    return mask_path(fields, field, arrays=False)


def payload_path(entry, field):
    """Resolve a selector against business fields, independent of row metadata."""
    path = field_path(entry.get("fields") or {}, field.removeprefix("fields."))
    if path and not ambiguous_path(entry, path):
        return path
    return None


def resolve_field(entry: dict, field: str):
    value = entry.get("fields") or {}
    if field.removeprefix("fields.") in (entry.get("invalid_fields") or ()):
        return None
    # These keys were added to rows after plugins could already define them.
    # Historical row selectors (machine, dim, pos, ...) still win by default.
    if field in entry and not (field in SHADOWABLE_METADATA and field in value):
        return None if ambiguous_metadata(entry, field) else entry[field]
    if field in value and not field.startswith("fields."):
        return value[field]
    path = payload_path(entry, field)
    if not path:
        return None
    for part in path:
        value = value[part]
    return value


def _compare(actual, operator: str, expected) -> bool:
    if actual is None or (type(actual) is float and not math.isfinite(actual)):
        return False
    if (type(actual) is bool) != (type(expected) is bool):
        return operator == "!="
    if type(expected) in (int, float, Decimal) and type(actual) in (int, float, Decimal):
        actual, expected = reading(actual), reading(expected)
    if operator in ("=", "=="):
        return actual == expected
    if operator == "!=":
        return actual != expected
    if type(actual) in (int, float, Decimal) and type(expected) in (int, float, Decimal):
        if operator == "<":
            return actual < expected
        if operator == "<=":
            return actual <= expected
        if operator == ">":
            return actual > expected
        if operator == ">=":
            return actual >= expected
    return False


def matches(entry: dict, rules) -> bool:
    matched = True
    for field, operator, expected in rules:
        if entry.get("invalid_fields"):
            from .core.preview import selected_invalid_fields
            if selected_invalid_fields(entry, (field,)):
                matched = False
                continue
        actual = resolve_field(entry, field)
        if isinstance(actual, DecimalReading):
            actual = Decimal(actual["$decimal"])
        elif field.endswith(".$decimal") and isinstance(actual, str):
            path = payload_path(entry, field)
            if (path and path[-1] == "$decimal"
                    and isinstance(resolve_field(entry, field.removesuffix(".$decimal")), DecimalReading)):
                raise ValueError("compare the decimal field itself, without .$decimal")
        if (operator in ("<", "<=", ">", ">=") and actual is not None
                and type(actual) not in (int, float, Decimal)):
            raise ValueError("field %r cannot be ordered numerically" % field)
        if not _compare(actual, operator, expected):
            matched = False
    return matched


def filter_entries(entries: List[dict], rules) -> List[dict]:
    if not rules:
        return list(entries)
    return [entry for entry in entries if matches(entry, rules)]
