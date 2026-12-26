"""Exact JSON numbers for CLI consumers and the browser."""

from __future__ import annotations

import math

from .core.snapshot import JS_SAFE_INTEGER
from .measurements import large_integral_reading

REPORT_INTEGER_ROOTS = ("target", "expectations", "observations", "scope", "comparison", "evidence")


def wire_numbers(payload, *, safe_integers, integer_roots=()):
    """Convert only the view, recording paths relative to its outer object.

    A decimal string can also be a real reading. Paths distinguish these
    without guessing from the digits or replacing values with tagged objects.
    """
    integer_paths = []

    def convert(value, path=None):
        # Raw NBT bypasses entry normalization. Preserve the exact integral
        # value of a double even when its shortest decimal form is rounded.
        if safe_integers and isinstance(value, float) and large_integral_reading(value):
            value = int(value)
        if safe_integers and isinstance(value, int) and abs(value) > JS_SAFE_INTEGER:
            if path is not None:
                integer_paths.append(path)
            return str(value)
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, (tuple, list)):
            return [convert(item, path + [i] if path is not None else None)
                    for i, item in enumerate(value)]
        if isinstance(value, dict):
            return {key: convert(item, path + [key] if path is not None else None)
                    for key, item in value.items()}
        return value

    if not safe_integers or not integer_roots or not isinstance(payload, dict):
        return convert(payload)
    result = {key: convert(item, [key] if key in integer_roots else None)
              for key, item in payload.items()}
    if integer_paths:
        result["integer_paths"] = integer_paths
    return result
