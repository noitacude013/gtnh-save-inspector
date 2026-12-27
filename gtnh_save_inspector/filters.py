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
from .core.equality import same_value
from .core.preview import (
    PreviewHashes, ambiguous_metadata, ambiguous_path, encoded_path,
    has_preview_marker, mask_path, row_selector, selected_invalid_fields,
)
from .measurements import DecimalReading, INVALID_READING, large_integral_reading as _large_integral_reading, reading

OPERATORS = ("<=", ">=", "!=", "==", "=", "<", ">")
_OPERATOR = re.compile("|".join(map(re.escape, OPERATORS)))


def _expects_number(field):
    from .field_catalog import INVENTORY_COUNTS, scalar_fields
    name = field.removeprefix("fields.")
    if name.startswith(("extra.", "raw.")):
        return False
    return name in INVENTORY_COUNTS or name in scalar_fields()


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
            # One flag is exactly one predicate. A second predicate outside a
            # quoted value must not become part of a string for != or count 0.
            valid = (len(raw) >= 2 and raw.find(raw[0], 1) == len(raw) - 1 if quoted
                     else raw[0] not in "<>=!" and not _OPERATOR.search(raw)
                     and not raw.endswith(("'", '"')))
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
                entry["preview_equality"] = hashes.equality_info()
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
    if entry.get("invalid_fields") and selected_invalid_fields(entry, (field,)):
        return None
    # These keys were added to rows after plugins could already define them.
    # Historical row selectors (machine, dim, pos, ...) still win by default.
    if row_selector(entry, field):
        return None if ambiguous_metadata(entry, field) else entry[field]
    if field in value and not field.startswith("fields."):
        return value[field]
    path = payload_path(entry, field)
    if not path:
        return None
    for part in path:
        value = value[part]
    return value


def evaluate_rule(entry, rule, *, expectation=False):
    """Return True/False for an observed fact, None for unavailable evidence.

    A domain mismatch cannot establish an inequality or remove a candidate
    from a count. Direct positive equality can safely refute such a claim.
    """
    field, operator, expected = rule
    actual = resolve_field(entry, field)
    if actual is None or (type(actual) is float and not math.isfinite(actual)):
        return None
    if (field == "runtime_full_class" and actual == entry.get("runtime_class")
            and isinstance(expected, str) and "." in expected
            and expected.rsplit(".", 1)[-1] == actual):
        # A bridge may only supply a short name. It proves neither equality
        # nor inequality to a qualified name with the same final component.
        return None
    if isinstance(actual, DecimalReading):
        actual = Decimal(actual["$decimal"])
    elif field.endswith(".$decimal") and isinstance(actual, str):
        path = payload_path(entry, field)
        if (path and path[-1] == "$decimal"
                and isinstance(resolve_field(entry, field.removesuffix(".$decimal")), DecimalReading)):
            raise ValueError("compare the decimal field itself, without .$decimal")
    numbers = (int, float, Decimal)
    numeric = type(actual) in numbers and type(expected) in numbers
    if operator in ("<", "<=", ">", ">="):
        if not numeric:
            raise ValueError("field %r cannot be ordered numerically" % field)
        a, b = reading(actual), reading(expected)
        if operator == "<":
            return a < b
        if operator == "<=":
            return a <= b
        return a > b if operator == ">" else a >= b
    if numeric or type(actual) is type(expected) and type(actual) in (bool, str):
        return same_value(actual, expected) == (operator != "!=")
    if isinstance(actual, (dict, list)):
        # A scalar operand cannot exclude a structured observation. Only
        # open payloads intentionally admit mixed literal text, bytes and
        # compounds at the same path. Never mistake row metadata for one.
        if isinstance(expected, str) and operator != "!=" and not row_selector(entry, field):
            path = payload_path(entry, field)
            if (entry.get("extractor")
                    or path and len(path) > 1 and path[0] in ("stored", "storedEntries", "extra", "raw")):
                return False
        return None
    if expectation and operator in ("=", "=="):
        return False
    raise ValueError("field %r needs a comparable scalar of the same type" % field)


def matches(entry: dict, rules) -> bool:
    matched = True
    # Validate every predicate even when an earlier one excluded this row.
    for rule in rules:
        if not evaluate_rule(entry, rule):
            matched = False
    return matched


def filter_entries(entries: List[dict], rules) -> List[dict]:
    if not rules:
        return list(entries)
    return [entry for entry in entries if matches(entry, rules)]
