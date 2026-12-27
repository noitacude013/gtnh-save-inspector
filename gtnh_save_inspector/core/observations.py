"""Validate observed values once, before any row can be filtered out.

The public schema includes aliases and decoder outputs. Checking only raw
FieldSpecs misses these. Fresh scans, live samples and restored snapshots use
this same contract; the writer version only controls recovery of old evidence.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import NamedTuple

from ..measurements import (
    GENERIC_KINDS, GENERIC_MACHINES, INTEGER_KINDS, INVALID_READING, NUMERIC_KINDS,
    computation_progress, offline_gaps,
    scalar_valid, valid_inventory_summary,
)
from .equality import same_value
from .preview import CONTAINER_LIMIT, child_path

_INVENTORY = ("inventory.itemCount", "inventory.slotsUsed")
_COORDINATES = frozenset(("controller", "bioChamber", "coolingTower"))


class _Contract(NamedTuple):
    kinds: dict
    flag_maps: frozenset
    series: dict


@lru_cache(maxsize=2048)
def _contract(pack, label, mid, class_name=None):
    """Use a pinned profile when available, never the process's active pack."""
    if label in GENERIC_MACHINES:
        return _Contract(GENERIC_KINDS, frozenset(), {})
    from ..field_catalog import describe_fields
    from ..machines import registry

    catalog = registry()
    pinned = catalog.profile_named(pack)
    kinds, flag_maps, series = {}, set(), {}
    for profile in ([pinned] if pinned else catalog.profiles):
        machine = profile.machine_for_id(mid) if mid is not None else None
        if machine is None or machine.label != label:
            machine = profile.machine_for_class(class_name or label)
        if machine and machine.label == label:
            for item in describe_fields(profile, machine):
                name, kind = item["name"], item["kind"]
                if item.get("item_kind") == "bool":
                    flag_maps.add(name)
                if item.get("item_kind"):
                    rule = (item["key"], item["dynamic"], item["item_kind"])
                    series[name] = rule if series.get(name, rule) == rule else None
                # An unpinned legacy label can cover several schemas. Only
                # apply requirements which do not depend on choosing a pack.
                if name in kinds and kinds[name] != kind:
                    options = {kind, kinds[name]}
                    kind = ("long" if options <= INTEGER_KINDS else
                            "double" if options <= NUMERIC_KINDS else None)
                kinds[name] = kind
    return _Contract(kinds, frozenset(flag_maps), series)


def declared_types(pack, label, mid):
    return _contract(pack, label, mid).kinds


def _row_contract(entry, pack):
    fields = entry.get("fields", {})
    mid = fields.get("mID")
    full = fields.get("machineClass")
    return _contract(pack if isinstance(pack, str) else None, entry.get("machine") or "",
                     mid if type(mid) is int else None, full if isinstance(full, str) else None)


def row_types(entry, scope):
    return _row_contract(entry, scope.get("profile")).kinds


def hidden_flags(entry, scope):
    """Old writers clipped the unvalidated tail of dynamic boolean maps."""
    hashes = entry.get("preview_hashes")
    if not hashes or entry.get("extractor"):
        return frozenset()
    return _row_contract(entry, scope.get("profile")).flag_maps.intersection(hashes)


def normalized_true_fields(entry, scope):
    """Identify flags for which older writers discarded the original nonzero number."""
    if not entry or entry.get("extractor") or entry.get("machine") in GENERIC_MACHINES:
        return set()
    contract = _row_contract(entry, scope.get("profile"))
    paths = set()
    for name, value in entry.get("fields", {}).items():
        if value is True and contract.kinds.get(name) == "bool":
            paths.add(name)
        elif name in contract.flag_maps and isinstance(value, dict):
            paths.update(name + "." + key for key, flag in value.items() if flag is True)
    return paths


def _valid(name, kind, value):
    if value is None:
        return True  # Absence is handled by the selected predicate.
    if kind == "int" and isinstance(value, str):
        from ..field_catalog import stack_id
        return stack_id(name)
    if kind == "string":
        return isinstance(value, str)
    if kind == "list" and name in _COORDINATES:
        return isinstance(value, list) and len(value) == 3 and all(type(v) is int for v in value)
    if kind == "list":
        return isinstance(value, list)
    return scalar_valid(kind, value)


def validate_children(parent, payload):
    """Carry unreadable children through clipping without modifying the source NBT."""
    from ..field_catalog import compound_child_kind

    result = payload
    for key, value in payload.items():
        kind = compound_child_kind(parent, key)
        if kind and not _valid(parent + "." + key, kind, value):
            if result is payload:
                result = payload.copy()
            result[key] = INVALID_READING
    return result


def valid_member(key, direction, kind, name, value):
    """Keep untyped wildcard matches. Validate scalars at actual numbered slots."""
    from ..field_catalog import indexed_member
    if not indexed_member(key, direction, name):
        return True
    # Some BEC versions store a nanite compound instead of a scalar.
    if key == "nanite" and isinstance(value, dict):
        return True
    return _valid(name, kind, value)


def _kind(name, kinds):
    if name in kinds or "." not in name:
        return kinds.get(name)
    from ..field_catalog import compound_child_kind
    root, _, child = name.partition(".")
    if kinds.get(root) == "tag":
        return compound_child_kind(root, child)
    return None


def stored_history_size(entry):
    """Read a complete history or its verified list preview. Never guess from a marker alone."""
    history = entry.get("fields", {}).get("history")
    if not isinstance(history, list):
        return None
    if "history" not in entry.get("preview_hashes", {}):
        return len(history) if len(history) <= CONTAINER_LIMIT else None
    if (len(history) == CONTAINER_LIMIT + 1 and isinstance(history[-1], str)
            and entry.get("preview_kinds", {}).get("history", "list") == "list"):
        marker = re.fullmatch(r"\.\.\. ([1-9][0-9]{0,9}) more", history[-1])
        if marker and CONTAINER_LIMIT + int(marker[1]) <= 2**31 - 1:
            return CONTAINER_LIMIT + int(marker[1])
    return None


def _check_compound(name, payload, kinds, gaps, fields):
    """A child may have both a flattened spelling and a nested path."""
    if name == "inventory":
        for key in ("slots", "slotsUsed", "itemCount"):
            if key in payload and (type(payload[key]) is not int or payload[key] < 0):
                gaps.add("inventory." + key)
    if "name" in payload and "amount" in payload:
        if payload["amount"] is not None and not scalar_valid("long", payload["amount"]):
            gaps.add(name + ".amount")
    if "id" in payload and "count" in payload and "damage" in payload:
        for key in ("count", "damage"):
            if payload[key] is not None and not scalar_valid("int", payload[key]):
                gaps.add(name + "." + key)
    for key, item in payload.items():
        path = name + "." + key
        kind = _kind(path, kinds)
        if not _valid(path, kind, item):
            gaps.add(path)
        if kind and path in fields and not same_value(fields[path], item):
            gaps.update((path, child_path("", path)))


def _check_derivations(entry, kinds, gaps):
    """When a snapshot retains a fact twice, both readings have to agree."""
    from ..field_catalog import _ALIASES
    from ..machine_decoders import EOH_COUNTERS, EOH_NAMES, EOH_PREFIX

    fields = entry["fields"]
    if "historySize" in kinds and "history" in fields:
        count = stored_history_size(entry)
        if count is None:
            gaps.add("history")
        if "historySize" in fields and (count is None or not same_value(fields["historySize"], count)):
            gaps.add("historySize")
    for name, (source, _) in _ALIASES.items():
        if name not in kinds or name not in fields or fields.get(source) is None:
            continue
        original = fields[source]
        if name in ("shutdown", "checkRecipe"):
            if not isinstance(original, dict) or "key" not in original:
                continue
            original = original["key"]
        if not same_value(fields[name], original):
            gaps.update((name, source))
    for container, key in EOH_COUNTERS.items():
        name = EOH_NAMES[key]
        payload = fields.get(container)
        if name not in kinds or not isinstance(payload, dict):
            continue
        # The decoder prefers a real prefixed key in case of a spelling collision.
        key = EOH_PREFIX + key if EOH_PREFIX + key in payload else key
        if key in payload and (not _valid(name, kinds[name], payload[key]) or
                               name in fields and not same_value(payload[key], fields[name])):
            gaps.update((name, container + "." + key))
        elif (name in fields and key not in payload and "..." not in payload
              and any(other in payload for other in (*EOH_COUNTERS.values(), "numberOfOutputs"))):
            # Older decoders also accepted a sibling container's counter.
            gaps.add(name)
    if "computationProgress" in kinds and fields.get("computationProgress") is not None:
        if "computationRequired" in fields and "computationRemaining" in fields:
            expected = computation_progress(fields["computationRequired"], fields["computationRemaining"])
            if expected is None or not same_value(fields["computationProgress"], expected):
                gaps.add("computationProgress")


def validate_entry(entry, *, profile=None, machine=None, live=False, projected=False,
                   ambiguous=()):
    """Annotate all invalid evidence, preserving raw diagnostics for inspection."""
    if entry.get("extractor"):
        # Plugins own their field names; they may overlap the built-in schema.
        return entry
    fields = entry.get("fields") or {}
    if not fields:
        return entry
    pack = getattr(profile, "pack", profile)
    if machine is not None:
        mid = fields.get("mID")
        contract = _contract(pack, machine.label, mid if type(mid) is int else None, machine.class_name)
    else:
        contract = _row_contract(entry, pack)
    kinds = contract.kinds
    gaps = set(entry.get("invalid_fields", ()))
    if not live:
        gaps.update(offline_gaps(fields))
        if (not projected and entry.get("machine") == "GTMultiblock" and fields.get("mID") is None
                and fields.get("progress") is not None and fields.get("max") is not None):
            gaps.add("mID")
    for name, value in fields.items():
        if value is None or name in ambiguous:
            continue
        # These extractors passed NBT bytes through unchanged, even in old
        # snapshots. Their original 0/1 domain can be checked losslessly.
        if (kinds is GENERIC_KINDS and kinds.get(name) == "bool"
                and type(value) in (int, float) and value in (0, 1)):
            fields[name] = value = bool(value)
        if name == "inventory" and not projected and not valid_inventory_summary(value):
            gaps.update(_INVENTORY)
        series = contract.series.get(name)
        if series:
            if not isinstance(value, dict):
                gaps.add(name)
            else:
                for key, member in value.items():
                    if (key == "..." and name in entry.get("preview_hashes", {})
                            and isinstance(member, str) and member.endswith(" more")):
                        continue
                    if (name in contract.flag_maps and type(member) is not bool
                            or not valid_member(*series, key, member)):
                        gaps.add(child_path(child_path("", name), key))
        if name == "upgrades" and entry.get("machine") == "MTEForgeOfGods" and isinstance(value, dict):
            for index, upgrade in value.items():
                if (index.isascii() and index.isdecimal() and isinstance(upgrade, dict)
                        and "count" in upgrade and not scalar_valid("int", upgrade["count"])):
                    gaps.add("upgrades." + index + ".count")
        if not _valid(name, _kind(name, kinds), value):
            gaps.add(child_path("", name))
        if isinstance(value, dict) and name in kinds and name != "extra":
            _check_compound(name, value, kinds, gaps, fields)
    if kinds:
        _check_derivations(entry, kinds, gaps)
    if gaps:
        entry["invalid_fields"] = sorted(gaps)
    return entry
