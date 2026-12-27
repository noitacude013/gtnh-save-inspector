"""Value semantics shared by comparisons, grouping and bounded previews."""

from __future__ import annotations

from decimal import Decimal

from ..measurements import DecimalReading, reading

_BYTES = (bytes, bytearray, memoryview)


def _number(value):
    # Only a verified protocol tag is a number. A plugin or NBT compound can
    # contain the same literal key, and a JSON boolean is never a counter.
    if isinstance(value, DecimalReading):
        return Decimal(value["$decimal"])
    if type(value) in (int, float, Decimal):
        return reading(value)
    return None


def same_value(left, right):
    """Compare without allocating a second copy of a potentially large tree."""
    if left is right:
        return True
    a, b = _number(left), _number(right)
    if a is not None or b is not None:
        return a is not None and b is not None and a == b
    if isinstance(left, _BYTES):
        return isinstance(right, _BYTES) and left == right
    if isinstance(left, dict):
        return (isinstance(right, dict) and left.keys() == right.keys()
                and all(same_value(value, right[key]) for key, value in left.items()))
    if isinstance(left, (list, tuple)):
        return (isinstance(right, (list, tuple)) and len(left) == len(right)
                and all(same_value(x, y) for x, y in zip(left, right)))
    return type(left) is type(right) and left == right


def value_key(value):
    """A hashable, sortable group key with the same equality as same_value."""
    number = _number(value)
    if number is not None:
        return ("number", number)
    if isinstance(value, _BYTES):
        return ("bytes", bytes(value))
    if isinstance(value, dict):
        return ("map", tuple((key, value_key(value[key])) for key in sorted(value)))
    if isinstance(value, (list, tuple)):
        return ("array", tuple(map(value_key, value)))
    return (type(value).__name__, value)


def number_token(value):
    """An exact, bounded spelling for a finite numeric atom in a preview.

    Keep ordinary counters in their historical integer spelling. Strip
    decimal trailing zeros without rounding to the current Decimal context.
    Never expand a compact exponent such as 1E+2000000000 into a long string.
    """
    number = _number(value)
    if number is None:
        return None
    if type(number) is int and -(1 << 63) <= number < (1 << 63):
        return str(number)
    decimal = Decimal(number)
    if decimal.is_zero():
        return "0"
    sign, digits, _ = decimal.as_tuple()
    coefficient = "".join(map(str, digits)).rstrip("0")
    exponent = decimal.adjusted() + 1 - len(coefficient)
    signed = ("-" if sign else "") + coefficient
    if 0 <= exponent and len(coefficient) + exponent <= 19:
        return signed + "0" * exponent
    return signed + "e" + str(exponent)
