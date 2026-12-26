"""Decide which filtered live rows can serve as evidence for a hit."""

from __future__ import annotations

from collections import Counter

from ..core.identity import registered_identity_ok
from ..core.snapshot import _entry_key
from ..machines import registry


def live_identity_conflict(entry, profile=None):
    """A reported registration and a decoded class must describe the same ID."""
    fields = entry.get("fields") or {}
    if "mID" in (entry.get("invalid_fields") or ()):
        return True
    mid = fields.get("mID")
    if "mID" in fields and type(mid) is not int:
        return True
    raw = fields.get("raw")
    if isinstance(raw, dict) and "mID" in raw:
        if type(raw["mID"]) is not int or (mid is not None and mid != raw["mID"]):
            return True
        mid = raw["mID"]
    ids = fields.get("machineIds")
    if "machineIds" in fields and (
            not isinstance(ids, list) or any(type(item) is not int for item in ids)
            or type(mid) is not int or mid not in ids):
        return True
    label = entry.get("machine") or ""
    catalog = registry()
    # An unknown mod class may only have a bag of raw fields. Validate a
    # catalog identity when it was actually asserted, including old snapshots
    # which stored a registered label and ID without the optional ID list.
    if not isinstance(label, str):
        return True
    if label.casefold() not in catalog.exact_names and "machineName" not in fields:
        return False
    if mid is None:
        return True
    pack = catalog.profile_named(profile)
    packs = [pack] if pack else catalog.profiles
    records = [m for p in packs if (m := p.machine_for_id(mid)) is not None]
    return not registered_identity_ok(label, fields, ids, mid, records)


def position_counts(candidates):
    """Count observed positions including conflicts hidden by JVM filtering."""
    counts = Counter()
    for entry in candidates:
        key = _entry_key(entry)
        counts[key] += 2 if key is not None and entry.get("duplicate_position") else 1
    return counts


def mark_duplicate_positions(entries):
    """Preserve conflicts if a later selector saves only one of the two rows."""
    counts = position_counts(entries)
    conflicts = {key for key, count in counts.items() if key is not None and count > 1}
    if not conflicts:
        return entries
    return [dict(row, duplicate_position=True) if _entry_key(row) in conflicts else row
            for row in entries]


def valid_matches(candidates, matches):
    """Keep witnesses at unique, valid positions in the pre-filter sample.

    Evaluate identity before --where or --until can hide a conflicting row.
    An unrelated duplicate or a sampling cap does not invalidate a good hit.
    """
    if not matches:
        return []
    counts = position_counts(candidates)
    counts.pop(None, None)
    return [entry for entry in matches
            if counts[_entry_key(entry)] == 1 and not live_identity_conflict(entry)]
