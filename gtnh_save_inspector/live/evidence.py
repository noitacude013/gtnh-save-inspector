"""Decide which filtered live rows can serve as evidence for a hit."""

from __future__ import annotations

from collections import Counter

from ..core.snapshot import _entry_key


def position_counts(candidates):
    """Count observed positions including conflicts hidden by JVM filtering."""
    counts = Counter()
    for entry in candidates:
        key = _entry_key(entry)
        counts[key] += 2 if key is not None and entry.get("duplicate_position") else 1
    return counts


def valid_matches(candidates, matches):
    """Keep witnesses at unique, valid positions in the pre-filter sample.

    Evaluate identity before --where or --until can hide a conflicting row.
    An unrelated duplicate or a sampling cap does not invalidate a good hit.
    """
    if not matches:
        return []
    counts = position_counts(candidates)
    counts.pop(None, None)
    return [entry for entry in matches if counts[_entry_key(entry)] == 1]
