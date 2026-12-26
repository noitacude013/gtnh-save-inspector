"""Limits of evidence captured before filters and inventory reads were lossless."""

from __future__ import annotations

import re

from ..filters import parse_filters, resolve_field
from ..measurements import difference, valid_inventory_summary

_EARLY = ("1.3", "1.3.0", "1.3.1")
_OLD = (*_EARLY, "1.3.2")
_PRE_134 = (*_OLD, "1.3.3")
_TOTALS = ("inventory.itemCount", "inventory.slotsUsed")


def capture_version(scope, version):
    """Older files may have only one version stamp. Honor the older one if both exist."""
    stamps = version, scope.get("tool_version") if isinstance(scope, dict) else None
    return next((v for v in _PRE_134 if v in stamps), version or stamps[1])


def prepare_legacy(data):
    """Recover derived readings from retained inputs. Never rewrite the source file."""
    from .nbt import legacy_text_gaps
    from .preview import mark_legacy_previews

    scope = (data.get("snapshot", {}).get("meta") or {}).get("scope")
    version = capture_version(scope, data.get("tool_version"))
    mark_legacy_previews(data, version)
    if not isinstance(scope, dict):
        return
    for row in data["entries"]:
        if row.get("extractor"):
            continue
        fields = row.get("fields", {})
        inventory = fields.get("inventory")
        if isinstance(inventory, dict) and not scope.get("fields"):
            if not valid_inventory_summary(inventory):
                row["invalid_fields"] = sorted(set(row.get("invalid_fields", ())) | set(_TOTALS))
        if version not in _OLD:
            continue
        # From 1.3.1, plugins identify their own rows via 'extractor'. A
        # plugin loaded for some other machine does not own this reading.
        unknown_source = scope.get("plugins") and version in ("1.3", "1.3.0")
        if version in _EARLY and scope.get("kind") == "offline" and not unknown_source:
            # A modified UTF-8 NUL or surrogate pair was read as U+FFFD.
            gaps = set(legacy_text_gaps(fields))
            if gaps:
                row["invalid_fields"] = sorted(gaps.union(row.get("invalid_fields", ())))
        counters = fields.get("totalRun"), fields.get("lastWorkingTick")
        if ("idleSinceStop" in fields and fields["idleSinceStop"] is not None
                and all(type(v) in (int, float) for v in counters)):
            duration = difference(*counters)
            if not unknown_source:
                fields["idleSinceStop"] = duration
            if duration is None or fields["idleSinceStop"] != duration:
                row["invalid_fields"] = sorted(set(row.get("invalid_fields", ())) | {"idleSinceStop"})


def unverified_empty_world(scope, version, count=None):
    """An old all-dimension scan may have missed the entire matching dimension."""
    return (scope["kind"] == "offline" and scope.get("all_dimensions")
            and capture_version(scope, version) in _PRE_134
            and not (scope["count"] if count is None else count))


def unverified_nested_alias(scope, version, requested):
    """Older saves did not record case collisions in explicitly named subfolders."""
    return (version in _PRE_134 and any(
        "/" in dim and dim not in scope.get("dims", ()) and
        any(dim.casefold() == actual.casefold() for actual in scope.get("dims", ()))
        for dim in requested))


def unverified_filter(scope, version, entries=None):
    """Rechecking retained rows cannot account for candidates filtered out by old decoders."""
    version = capture_version(scope, version)
    if version not in _PRE_134:
        return False
    trigger = scope.get("role") == "trigger"
    if entries:
        retained = parse_filters(scope["where"])
        if trigger:
            retained += parse_filters(scope.get("until", ()))
        if query_uncertainty(entries, version, scope, (), retained):
            return True
    tested = scope.get("until_selection", {}).get("candidates") if trigger else scope["count"]
    candidates = scope.get("selection", {}).get("candidates")
    expressions = []
    if candidates is None or tested != candidates:
        expressions.extend(scope["where"])
    if trigger and tested != scope["count"]:
        expressions.extend(scope.get("until", ()))
    for name, _, value in parse_filters(expressions):
        field = name.removeprefix("fields.")
        root = field.partition(".")[0]
        # A pre-1.3.4 filter may have selected a preview marker or a
        # nested value instead of a literal bracketed key. Re-evaluating
        # just the surviving rows cannot establish an empty result.
        if "[" in field or "..." in field:
            return True
        if scope["kind"] == "live" and (root in ("extra", "raw") or "*" in field):
            return True
        if root == "stored" and (field.endswith(".hex") or _looks_like_byte_text(value)):
            return True
        if scope["kind"] == "offline" and field == "outputEU":
            return True
        if version == "1.3.3":
            if scope["kind"] == "offline" and field in _TOTALS:
                return True
            continue
        if version in _EARLY:
            if name.startswith("fields.") or name.count(".") >= 2:
                return True
            if scope["kind"] == "offline" and any(
                    ord(c) > 0xffff or c in ("\x00", "\ufffd") for c in name + str(value)):
                return True
            if root in ("shutdown", "checkRecipe"):
                return True
        if root in ("inventory", "idleSinceStop", "itemOutput", "fluidOutput", "stored"):
            return True
    return False


def uncertain_inventory(entry, version, *, offline):
    """A skipped unreadable stack once looked exactly like an empty slot."""
    if version not in _PRE_134 or not entry or entry.get("extractor"):
        return False
    inventory = entry.get("fields", {}).get("inventory")
    if not isinstance(inventory, dict):
        return False
    used, slots = inventory.get("slotsUsed"), inventory.get("slots")
    if version == "1.3.3":
        # The old NBT reader silently replaced an earlier Count with a
        # second zero. A nonempty list of apparently empty slots is ambiguous.
        return (offline and type(slots) is int
                and slots > 0 and used == 0)
    # Old offline captures preferred a lowercase summary over actual
    # stacks. Even a positive, internally consistent count may belong to
    # the wrong inventory. Live readings never used that NBT shortcut.
    return offline or (type(used) is int and type(slots) is int and used < slots)


def inventory_query_unverified(entries, version, required, rules, *, offline):
    """Only a summary known to come from actual stacks can prove a lower bound."""
    if version not in _PRE_134:
        return False
    requires_total = any(name.removeprefix("fields.") in _TOTALS for name in required)
    totals = [rule for rule in rules if rule[0].removeprefix("fields.") in _TOTALS]
    slots = {"inventory", "inventory.slots"}
    reads_slots = (any(name.removeprefix("fields.") in slots for name in required)
                   or any(rule[0].removeprefix("fields.") in slots for rule in rules))
    if not (requires_total or totals or reads_slots):
        return False
    for entry in entries:
        if not uncertain_inventory(entry, version, offline=offline):
            continue
        if offline and version in _OLD:
            return True
        if requires_total or (reads_slots and entry["fields"]["inventory"].get("slots") == 0):
            return True
        for name, op, expected in totals:
            value = resolve_field(entry, name)
            if (type(value) is not int or isinstance(expected, (str, bool))
                    or value < expected or (value == expected and op not in (">=", "<"))):
                return True
    return False


def _looks_like_byte_text(value):
    return (isinstance(value, str) and len(value) >= 3 and value[0] == "b"
            and value[1] in ("'", '"') and value[-1] == value[1])


_NO_PEER = object()


def _ambiguous_bytes(value, name, paths, peer=_NO_PEER):
    """Old stdout used repr(bytes) while --out used an untyped hex object."""
    if isinstance(value, dict):
        if (value.keys() == {"hex"} and isinstance(value["hex"], str)
                and len(value["hex"]) % 2 == 0 and re.fullmatch(r"[0-9a-f]*", value["hex"])):
            # Either origin is a compound in a normalized reading. It
            # cannot satisfy a text assertion at the parent itself.
            return (peer is _NO_PEER or peer == value) and (paths is None or name + ".hex" in paths)
        other = peer if isinstance(peer, dict) else {}
        return any(_ambiguous_bytes(v, name + "." + k, paths, other.get(k, _NO_PEER))
                   for k, v in value.items())
    if isinstance(value, list):
        return any(_ambiguous_bytes(v, name, paths) for v in value)
    return (_looks_like_byte_text(value) and (peer is _NO_PEER or peer == value)
            and (paths is None or name in paths or name + ".hex" in paths))


def _untyped_preview(value):
    """Before typed byte paths, complete byte views had an ordinary compound's shape."""
    if isinstance(value, dict):
        if (value.keys() == {"hex", "length"} and type(value["length"]) is int
                and isinstance(value["hex"], str) and 0 <= value["length"] <= 32
                and len(value["hex"]) == 2 * value["length"]
                and re.fullmatch("[0-9a-f]*", value["hex"])):
            return True
        return any(_untyped_preview(child) for child in value.values())
    return isinstance(value, list) and any(_untyped_preview(child) for child in value)


def uncertain_type(entry, version, scope, paths=None, *, counterpart=None):
    """A pre-1.3.4 spelling cannot distinguish bytes or BigInteger from text."""
    if version not in _PRE_134 or not entry:
        return None
    if scope.get("kind") == "live":
        from ..live.evidence import legacy_number_unverified
        if legacy_number_unverified(entry, paths):
            return "legacy_number_unverified"
    fields = entry.get("fields", {})
    if (scope.get("kind") == "offline" and not entry.get("extractor")
            and entry.get("machine") == "MTEEyeOfHarmony" and fields.get("outputEU") == 0
            and (paths is None or "outputEU" in paths)):
        # int.from_bytes(b"") once produced the same value as a real zero byte.
        return "legacy_number_unverified"
    other = (counterpart or {}).get("fields", {}).get("stored", _NO_PEER)
    if "stored" in fields and _ambiguous_bytes(fields["stored"], "stored", paths, other):
        return "legacy_bytes_unverified"
    if (paths is None and scope.get("kind") == "offline" and not entry.get("extractor")
            and _untyped_preview(fields)):
        return "legacy_bytes_unverified"
    return None


def query_uncertainty(entries, version, scope, required, rules):
    if version not in _PRE_134 or not (required or rules):
        return None
    if inventory_query_unverified(entries, version, required, rules, offline=scope.get("kind") == "offline"):
        return "legacy_inventory_unverified"
    paths = {name.removeprefix("fields.") for name in required}
    paths.update(key.removeprefix("fields.") for key, _, _ in rules)
    for entry in entries:
        reason = uncertain_type(entry, version, scope, paths)
        if reason:
            return reason
    return None


def comparison_uncertainty(keys, rows, version, scope, *, peers=None):
    if version not in _PRE_134:
        return None
    if unverified_empty_world(scope, version, len(keys)):
        return "legacy_dimensions_unverified"
    for key in keys:
        entry = rows.get(key)
        if uncertain_inventory(entry, version, offline=scope.get("kind") == "offline"):
            return "legacy_inventory_unverified"
        reason = uncertain_type(entry, version, scope, counterpart=peers.get(key) if peers else None)
        if reason:
            return reason
    return None
