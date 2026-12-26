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

from .core.preview import ambiguous_path, has_preview_marker

OPERATORS = ("<=", ">=", "!=", "==", "=", "<", ">")
_OPERATOR = re.compile("|".join(map(re.escape, OPERATORS)))


def _coerce(text: str):
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return Decimal(text)
    except InvalidOperation:
        pass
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
                value = raw[1:-1] if quoted else _coerce(raw)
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


def _large_integral_reading(value):
    """An integer-valued double in Java's long range can have a rounded decimal spelling."""
    return value.is_integer() and abs(value) >= (1 << 53) and -(1 << 63) <= value < (1 << 63)


def normalize_measurements(entry):
    """Preserve gaps and preview metadata, including in saved evidence."""
    missing = set(entry.get("invalid_fields") or ())

    def clean(value, path):
        if type(value) is float:
            if not math.isfinite(value):
                missing.add(path)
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
                if type(child) not in (float, dict, list, tuple):
                    continue
                fixed = clean(child, ("%s.%s" % (path, key)) if path else str(key))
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
            entry["preview_hashes"] = fields.pop("_preview_hashes")
            # New captures preserve dotted-key precedence before truncating.
            # Keep a count separate from the map so a partially stripped
            # snapshot cannot pass a strict comparison.
            entry["preview_count"] = len(entry["preview_hashes"])
            missing.update(fields.pop("_preview_invalid", ()))
        entry["fields"] = clean(fields, "")
    if missing:
        entry["invalid_fields"] = sorted(missing)
    return entry


def field_path(fields, field):
    """Find the actual keys, including GT keys with dots inside a container."""
    path = []
    while isinstance(fields, dict):
        if field in fields:
            return tuple(path + [field])
        part, dot, field = field.partition(".")
        if not dot or part not in fields:
            break
        path.append(part)
        fields = fields[part]
    return None


def payload_path(entry, field):
    """Resolve a selector against business fields, independent of row metadata."""
    path = field_path(entry.get("fields") or {}, field.removeprefix("fields."))
    if path and not ambiguous_path(entry, path):
        return path
    return None


def resolve_field(entry: dict, field: str):
    value = entry.get("fields") or {}
    # These keys were added to rows after plugins could already define them.
    # Historical row selectors (machine, dim, pos, ...) still win by default.
    if field in entry and not (field in ("extractor", "source_identity", "preview_count")
                               and field in value):
        return entry[field]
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
    if type(expected) in (int, Decimal) and type(actual) is float:
        # Include older, unnormalized snapshots. Fractional and out-of-long
        # scientific quantities retain their displayed decimal semantics.
        actual = int(actual) if _large_integral_reading(actual) else Decimal(str(actual))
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
        actual = resolve_field(entry, field)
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
