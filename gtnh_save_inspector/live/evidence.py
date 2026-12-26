"""Decide which filtered live rows can serve as evidence for a hit."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
import re

from ..core.identity import registered_identity_ok
from ..core.snapshot import _entry_key
from ..machines import registry


def runtime_names(entry):
    """Validate Java simple and binary names, including nested/local classes."""
    simple = entry.get("runtime_class")
    full = entry.get("runtime_full_class")
    if not (isinstance(simple, str) and simple and isinstance(full, str) and full):
        return None
    tail = full.rsplit(".", 1)[-1]
    if tail == simple or ("$" in tail and re.fullmatch(r".+\$[0-9]*" + re.escape(simple), tail)):
        return simple, full
    return None


@lru_cache(maxsize=256)
def _registered_classes(catalog, name):
    """Look up the sampled class across *all* packs, even for a pinned read."""
    if "." in name:
        return (name,) if any(name in pack._by_class for pack in catalog.profiles) else ()
    # Older bridges sometimes supplied only a simple name. Keep all candidates
    # rather than guessing which package a shared simple name referred to.
    return frozenset(full for pack in catalog.profiles for full in pack._by_class
                     if full.rsplit(".", 1)[-1] == name)


def live_identity_conflict(entry, profile=None):
    """A reported registration and a decoded class must describe the same ID."""
    fields = entry.get("fields") or {}
    names = runtime_names(entry)
    if not names and ("runtime_class" in entry or "runtime_full_class" in entry):
        return True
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
    # A known runtime class is additional evidence. Some add-on pipes use
    # their concrete GT parent's class and retain their own registered ID.
    # Looking only in the selected pack would treat the other pack's known
    # class as an unknown extension and let a reused ID override the JVM.
    known = _registered_classes(catalog, names[1]) if names else ()
    if not known:
        # A bridge may omit JVM names or send an extension class unknown
        # to both packs. Neither resolves a reassigned ID, even when the
        # extension happens to share a simple name with a registered class.
        classes = {item._machines[mid].class_name for item in catalog.profiles
                   if mid in item._machines}
        if len(classes) > 1:
            return True
    records = []
    for item in packs:
        record = item.machine_for_id(mid)
        if record is None:
            continue
        if known and record.class_name not in known:
            parent = item.concrete_pipe_parent(record)
            if not parent or parent.class_name not in known:
                continue
        records.append(record)
    return not registered_identity_ok(label, fields, ids, mid, records)


def legacy_number_unverified(entry, paths=None):
    """Before protocol 20, reflected BigInteger and decimal text shared a wire type.

    Only scalar extension fields are ambiguous. The agent already used JSON
    numbers for array and fluid-map elements, and declared bigint fields were
    decoded by their schema. A nonnumeric title or an ordinary long remains usable.
    """
    fields = entry.get("fields") or {}
    for root, values in fields.items():
        # Dynamic schema groups (e.g. mOutputItem*) also collect arbitrary
        # Java field names and may retain decimal scalars directly.
        if not isinstance(values, dict) or (root not in ("extra", "raw") and "*" not in root):
            continue
        all_fields = paths is None or root in paths
        if all_fields and root in (entry.get("preview_hashes") or {}):
            # A digest of the old string representation cannot prove its type.
            return True
        for key, value in values.items():
            if (isinstance(value, str) and (all_fields or root + "." + key in paths)
                    and re.fullmatch(r"0|-?[1-9][0-9]*", value)):
                return True
    return False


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
