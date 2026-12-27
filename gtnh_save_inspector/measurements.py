"""Numeric semantics shared by extraction, queries and comparison."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext

# Extraction can tell an unreadable value from an absent field. The entry
# normalizer replaces this sentinel with null and records its field path.
INVALID_READING = object()
INTEGER_KINDS = frozenset(("byte", "short", "int", "long", "bigint"))
NUMERIC_KINDS = INTEGER_KINDS.union(("float", "double"))

# Only public, shared GT readings exposed by the built-in fallback extractors.
# Unknown machine-specific data and plugin-defined fields have no such schema.
GENERIC_MACHINES = ("GTMachine", "GTMultiblock")
GENERIC_KINDS = {
    **dict.fromkeys(("mID", "progress", "max", "mEfficiency", "mEfficiencyIncrease",
                     "mPollution", "mRuntime", "powerPanelMaxParallel", "facing"), "int"),
    **dict.fromkeys(("totalRun", "lastWorkingTick", "idleSinceStop", "mEUT",
                     "mStoredEnergy", "mStoredSteam"), "long"),
    **dict.fromkeys(("active", "works", "mWorks", "wasShutdown", "batchMode", "inputSeparation",
                     "mLockUpgrade", "alwaysMaxParallel", "inputDisabled", "outputDisabled",
                     "softMallet", "redstone", "muffler"), "bool"),
    **dict.fromkeys(("owner", "ownerUuid", "voidingMode", "shutdown", "checkRecipe"), "string"),
    "inventory": "tag", "fluid": "tag", "extra": "tag", "stored": "tag",
    "redstoneSided": "bytes", "upgrades": "byte", "lastStop": "string",
}


class DecimalReading(dict):
    """Verified protocol-21 number with its original decimal spelling for JSON."""


def scalar_valid(kind, value):
    """Integral floats occur in exported counters. Text is never a number."""
    if kind == "bool":
        return type(value) is bool
    if kind == "bigint":
        # The byte/text decoder always emits an exact integer. A saved
        # double may have lost low bits even when it looks integral.
        return type(value) is int
    if kind in INTEGER_KINDS:
        return type(value) is int or (type(value) is float and value.is_integer())
    if kind in NUMERIC_KINDS:
        return type(value) in (int, float)
    return True


def offline_gaps(fields):
    """Unusable diagnostics in legacy and fallback extracts without a schema."""
    gaps = {key for key in ("totalRun", "lastWorkingTick", "progress", "max", "mEUT")
            if fields.get(key) is not None and not scalar_valid("long", fields[key])}
    if gaps.intersection(("totalRun", "lastWorkingTick")) and fields.get("idleSinceStop") is not None:
        gaps.add("idleSinceStop")
    gaps.update(key for key in ("mActive", "active", "mWorks", "works", "mWasShutdown", "wasShutdown")
                if fields.get(key) is not None and type(fields[key]) is not bool
                and not scalar_valid("int", fields[key]))
    return gaps


def computation_progress(required, remaining):
    """Return a display fraction. Only a zero remainder can mean completion."""
    if not (scalar_valid("long", required) and scalar_valid("long", remaining)):
        return None
    # Subtract integers before division. Converting a mixed pair to float
    # first can erase the first completed tick above 2**53.
    required, remaining = int(required), int(remaining)
    if not (0 < required < 2**63 and -(2**63) <= remaining < 2**63):
        return None
    ratio = (required - remaining) / required
    # A long counter may be many orders of magnitude larger than one
    # tick. Round toward the interior if binary64 lost the final tick.
    if ratio == 1.0 and remaining:
        return math.nextafter(1.0, 0.0 if remaining > 0 else math.inf)
    return ratio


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
