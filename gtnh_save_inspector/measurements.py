"""Numeric semantics shared by extraction, queries and comparison."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext

# Extraction can tell an unreadable value from an absent field. The entry
# normalizer replaces this sentinel with null and records its field path.
INVALID_READING = object()


def valid_inventory_summary(summary):
    """A used slot represents at least one item in the GT counters."""
    if not isinstance(summary, dict) or summary.get("incomplete"):
        return False
    slots, used, count = (summary.get(k) for k in ("slots", "slotsUsed", "itemCount"))
    return (all(type(n) is int and n >= 0 for n in (slots, used, count))
            and used <= slots and used <= count and bool(used) == bool(count))


def large_integral_reading(value):
    """Java long counters serialized as doubles may have rounded decimal spellings."""
    return value.is_integer() and abs(value) >= (1 << 53) and -(1 << 63) <= value < (1 << 63)


def reading(value):
    """Use exact Java counters and the displayed decimal for other floats."""
    if type(value) is float:
        return int(value) if large_integral_reading(value) else Decimal(str(value))
    return value


def difference(new, old):
    """Subtract in the same domain as equality, before converting to JSON."""
    new, old = reading(new), reading(old)
    if type(new) is int and type(old) is int:
        return new - old
    a, b = Decimal(new), Decimal(old)
    if not a.is_finite() or not b.is_finite():
        return None
    # The default precision (28) can erase a small change in a large counter.
    with localcontext() as context:
        context.prec = (max(a.adjusted(), b.adjusted())
                        - min(a.as_tuple().exponent, b.as_tuple().exponent) + 2)
        delta = a - b
    value = float(delta)
    if not math.isfinite(value):
        return None
    if delta == delta.to_integral_value():
        return int(delta)
    # A decimal fraction may round to an integer (or a different fraction)
    # on conversion. Never present that approximation as an exact duration.
    return value if reading(value) == delta else None
