"""Limits of evidence captured before filters and inventory reads were lossless."""

from __future__ import annotations

import re

from .. import __version__
from ..dimensions import dimension_key
from ..filters import parse_filters, resolve_field
from ..measurements import (
    NUMERIC_KINDS, computation_progress, difference,
)
from .observations import (
    declared_types as _declared_types, hidden_flags, normalized_true_fields,
    row_types as _row_types, stored_history_size, validate_entry,
)

_EARLY = ("1.3", "1.3.0", "1.3.1")
_OLD = (*_EARLY, "1.3.2")
_PRE_134 = (*_OLD, "1.3.3")
_PRE_135 = (*_PRE_134, "1.3.4")
_PRE_140 = (*_PRE_135, "1.3.5")
_WRITERS = (*_PRE_140, __version__)
_TOTALS = ("inventory.itemCount", "inventory.slotsUsed")
# Names emitted by historical writers, after decoder aliases. Keep this
# independent of which pack is active in the process reading the file.
_BIGINT = frozenset(("outputEU", "usedEU", "stored", "capacity", "powerTally",
                     "totalPowerConsumed", "euBufferSize", "currentEU"))
_BYTE_FIELDS = frozenset(("mRedstoneSided", "mItemsPerSide", "redstoneSided"))


def capture_version(scope, version):
    """Older files may have only one version stamp. Honor the older one if both exist."""
    stamps = version, scope.get("tool_version") if isinstance(scope, dict) else None
    return next((v for v in _WRITERS if v in stamps), None)


def verified_writer(scope, payload):
    """A missing stamp is allowed. A supplied stamp must identify a known writer."""
    stamps = [obj["tool_version"] for obj in (scope, payload) if "tool_version" in obj]
    return bool(stamps) and all(stamp in _WRITERS for stamp in stamps)


def legacy_folders(scope, version=None):
    """Keep old folder spellings separate even if today's alias keys coincide."""
    if not isinstance(scope, dict) or scope.get("kind") != "offline":
        return frozenset()
    aliases = set()
    dims = scope.get("dims")
    if isinstance(dims, list):
        # When a literal '0' collided with the root, even a capture of
        # just one of them could record both names in the collision list.
        names = scope.get("dimension_aliases")
        if "0" in dims or (isinstance(names, list) and "0" in names):
            aliases.update(("0", "./0"))
            if isinstance(names, list) and "overworld" in names:
                aliases.add("overworld")
        if capture_version(scope, version) in _PRE_134:
            aliases.update(d for d in dims if isinstance(d, str) and dimension_key(d)[0] == "label")
    return frozenset(aliases)


def _recover_derived(row):
    """Recompute legacy results only from the actual saved inputs."""
    fields = row.get("fields", {})
    if row.get("machine") == "MTEResearchStation" and "computationProgress" in fields:
        value = computation_progress(fields.get("computationRequired"), fields.get("computationRemaining"))
        if value is not None:
            fields["computationProgress"] = value
        else:
            return {"computationProgress"}
    if row.get("machine") == "MTENanochipAssemblyComplex" and "historySize" in fields:
        count = stored_history_size(row)
        if count is not None:
            fields["historySize"] = count
            return set()
        if fields["historySize"] is not None:
            return {"historySize"}
    return set()


def _recover_fuel_amounts(row):
    """Earlier wildcard matching put numbered fuel amounts among fuel names."""
    from ..field_catalog import indexed_member

    fields = row.get("fields", {})
    for prefix in ("fuels", "burnedfuels"):
        parent = prefix + "*"
        target = prefix + "amount*"
        payload = fields.get(parent)
        if not isinstance(payload, dict):
            continue
        keys = [k for k in payload if indexed_member(prefix + "amount", "prefix", k)]
        if not keys:
            continue
        # No safe way to repartition a digest or to merge two competing values.
        if parent in row.get("preview_hashes", {}) or target in fields:
            row["invalid_fields"] = sorted(set(row.get("invalid_fields", ())) | {parent, target})
            continue
        fields[target] = {key: payload.pop(key) for key in keys}
        if not payload:
            del fields[parent]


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
        if scope.get("kind") == "live" and version not in _PRE_135:
            from ..live.evidence import validate_extension_numbers
            validate_extension_numbers(row, scope.get("probe_protocol"))
        fields = row.get("fields", {})
        if version in _PRE_140 and row.get("machine") == "MTEHighTempGasCooledReactor":
            _recover_fuel_amounts(row)
        if version in _PRE_135:
            gaps = _recover_derived(row)
            if gaps:
                row["invalid_fields"] = sorted(gaps.union(row.get("invalid_fields", ())))
        # From 1.3.1, plugins identify their own rows via 'extractor'. A
        # plugin loaded for some other machine does not own this reading.
        unknown_source = scope.get("plugins") and version in ("1.3", "1.3.0")
        if version in _EARLY and scope.get("kind") == "offline" and not unknown_source:
            # A modified UTF-8 NUL or surrogate pair was read as U+FFFD.
            gaps = set(legacy_text_gaps(fields))
            if gaps:
                row["invalid_fields"] = sorted(gaps.union(row.get("invalid_fields", ())))
        # Recompute the display duration from the two counters before checking
        # the row. A stale cache must not overrule the exact original readings.
        counters = fields.get("totalRun"), fields.get("lastWorkingTick")
        if ("idleSinceStop" in fields and fields["idleSinceStop"] is not None
                and (version in _OLD or type(fields["idleSinceStop"]) in (int, float))
                and all(type(v) in (int, float) for v in counters)):
            duration = difference(*counters)
            if not unknown_source:
                fields["idleSinceStop"] = duration
            if duration is None or fields["idleSinceStop"] != duration:
                row["invalid_fields"] = sorted(set(row.get("invalid_fields", ())) | {"idleSinceStop"})
        # Recovery depends on the historical writer. Validity does not.
        # A name collision is not a bad reading. Only block queries on the
        # affected paths, using the original, actionable legacy reason.
        ambiguous = ()
        if version in _PRE_135:
            ambiguous = {name for name in ("stored", "controller") if name in fields
                         and uncertain_type(row, version, scope, {name})}
        validate_entry(row, profile=scope.get("profile"), live=scope.get("kind") == "live",
                       projected=bool(scope.get("fields")), ambiguous=ambiguous)


def recorded_dims_only(scope, version):
    """Old discovery could miss a dimension even if other dimensions contained rows."""
    return (scope["kind"] == "offline" and scope.get("all_dimensions")
            and capture_version(scope, version) in _PRE_134)


def unverified_empty_world(scope, version, count=None):
    """An old all-dimension scan may have missed the entire matching dimension."""
    return recorded_dims_only(scope, version) and not (scope["count"] if count is None else count)


def unverified_machine_census(scope, version):
    """Old scans silently skipped a GT host with no machine ID.

    A targeted count is conclusive when all tile entities reached selection
    or when the capture contains the one position requested. Otherwise a
    skipped host and an unrelated tile can leave exactly the same record.
    """
    if scope.get("kind") != "offline" or capture_version(scope, version) not in _PRE_140:
        return False
    candidates = scope.get("selection", {}).get("candidates")
    tiles = (scope.get("stats") or {}).get("tile_entities")
    if type(candidates) is not int or type(tiles) is not int or tiles <= candidates:
        return False
    # In an unlocked automatic scan, resolve() records at most one pack
    # tie per GT host with an integer ID. If every tile produced a tie, none
    # could have gone missing for lack of identity. Pinned or replayed scans
    # and custom extractors do not provide this one-pass guarantee.
    if (scope.get("profile_source") == "auto" and scope.get("profile") is None
            and not scope.get("plugins") and not scope.get("custom_extractors")
            and scope.get("ambiguous") == tiles):
        return False
    bounds = scope.get("bounds")
    if candidates and bounds and bounds[:3] == bounds[3:] and len(scope.get("dims", ())) == 1:
        return False
    # A skipped GT host with no ID might also have been a multiblock.
    # The default scan cannot establish its category any better than --all.
    return True


def unverified_nested_alias(scope, version, requested):
    """Old writers missed nested collisions and top-level Unicode case folds."""
    return (capture_version(scope, version) in _PRE_134 and any(
        dimension_key(dim)[0] == "label" and dim not in scope.get("dims", ()) and
        any(dim.casefold() == actual.casefold() for actual in scope.get("dims", ()))
        for dim in requested))


def _lost_offline_input(scope, field, op):
    """Earlier writers could silently discard malformed scalar readings."""
    from ..field_catalog import scalar_fields
    from ..machines import registry

    root = field.partition(".")[0]
    if field in ("machine", "dim", "mID"):
        return False
    # A nonempty ordered result still supports narrowing its retained
    # numeric rows. With no rows, an old filter on an integer counter
    # cannot distinguish a real zero count from rejected fractional NBT.
    if scope["count"] and op not in ("=", "==", "!=") and root not in ("inventory", "stored"):
        return False
    # A pinned machine ID narrows the set of decoders that could have
    # excluded a candidate. An unpinned or fuzzy selector cannot do so.
    pack = scope.get("profile")
    profile = registry().profile_named(pack)
    target = (scope.get("machine") or "").strip()
    if profile and target.isdecimal() and len(target) <= 10:
        machine = profile.machine_for_id(int(target))
        if machine:
            kinds = _declared_types(pack, machine.label, int(target))
            return (kinds.get(field) in NUMERIC_KINDS or kinds.get(field) == "bool"
                    or root == "inventory" and "inventoryData" in kinds
                    or root == "stored" and "storedEntries" in kinds)
    return root == "stored" or root == "inventory" and pack != "2.8.4" or field in scalar_fields(pack)


def unverified_filter(scope, version, entries=None):
    """Rechecking retained rows cannot account for candidates filtered out by old decoders."""
    from ..field_catalog import incompatible_operands, unchecked_filter

    if scope.get("kind") == "offline" and scope.get("machine"):
        from ..machines import validate_offline_machine
        try:
            validate_offline_machine(scope["machine"])
        except ValueError:
            return True
    version = capture_version(scope, version)
    if version not in _PRE_140:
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
    fallback = scope["kind"] == "offline"
    if fallback and expressions:
        from ..machines import registry
        profile = registry().profile_named(scope.get("profile"))
        target = (scope.get("machine") or "").strip()
        if profile and target.isdecimal() and len(target) <= 10:
            fallback = profile.machine_for_id(int(target)) is None
    rules = parse_filters(expressions)
    # Older writers treated a coordinate/list compared with a scalar as
    # a mismatch and stored no row to revalidate. Check discarded clauses
    # against the same known domains used for an empty direct query.
    if (rules and not scope.get("plugins") and not scope.get("custom_extractors")
            and incompatible_operands(rules, scope.get("machine"), scope.get("profile"))):
        return True
    for name, op, value in rules:
        field = name.removeprefix("fields.")
        root = field.partition(".")[0]
        # Before the public-schema check, a derived reading or a nested
        # value of the wrong type could silently remove an entire row. We
        # can recheck retained rows, never rows the old writer discarded.
        if unchecked_filter(field, value, scope.get("profile"), fallback=fallback):
            return True
        if version not in _PRE_135:
            continue
        if root in ("historySize", "computationProgress", "storedEntries", "inventoryData",
                    "controller", "controllerDetails") or field == "stored":
            return True
        if scope["kind"] == "live" and (root in ("extra", "raw", "stored") or "*" in field):
            return True
        if scope["kind"] == "offline" and _lost_offline_input(scope, field, op):
            return True
        if version not in _PRE_134:
            continue
        # A pre-1.3.4 filter may have selected a preview marker or a
        # nested value instead of a literal bracketed key. Re-evaluating
        # just the surviving rows cannot establish an empty result.
        if "[" in field or "..." in field:
            return True
        if (root == "stored" or root in _BYTE_FIELDS) and (
                field.endswith(".hex") or _looks_like_byte_text(value)):
            return True
        if scope["kind"] == "offline" and field in _BIGINT:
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
        # A duplicate Count replaced the first value with *any* second
        # value. Even positive totals can be indistinguishable from loss.
        return offline and type(slots) is int and slots > 0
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
        if offline and (version in _OLD or requires_total or totals):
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
    """Detect values that a legacy writer mapped to the same representation."""
    if version not in _PRE_140 or not entry:
        return None
    hidden = hidden_flags(entry, scope)
    if hidden and (paths is None or any(p.partition(".")[0] in hidden for p in paths)):
        return "legacy_fields_unverified"
    if version not in _PRE_135:
        return None
    if scope.get("kind") == "live":
        from ..live.evidence import legacy_extension_unverified, legacy_number_unverified
        if (legacy_extension_unverified(entry, paths)
                or version in _PRE_134 and legacy_number_unverified(entry, paths)):
            return "legacy_number_unverified"
    fields = entry.get("fields", {})
    roots = None if paths is None else {p.partition(".")[0] for p in paths}
    if not entry.get("extractor"):
        if (entry.get("machine") == "MTELapotronicSuperCapacitor" and isinstance(fields.get("stored"), dict)
                and (roots is None or roots.intersection(("stored", "storedEntries")))):
            return "legacy_number_unverified"
        if scope.get("kind") == "offline":
            if (entry.get("machine") == "MTESpinmatron" and "inventory" in fields
                    and (roots is None or roots.intersection(("inventory", "inventoryData")))):
                return "legacy_inventory_unverified"
            if (isinstance(fields.get("controller"), list)
                    and (roots is None or roots.intersection(("controller", "controllerDetails")))
                    and "controllerDetails" in _row_types(entry, scope)):
                return "legacy_fields_unverified"
            if version in _PRE_134:
                # int.from_bytes(b"") once produced the same value as a real zero byte.
                for key in _BIGINT.intersection(fields):
                    if (fields[key] == 0 and (roots is None or key in roots)
                            and _row_types(entry, scope).get(key) == "bigint"):
                        return "legacy_number_unverified"
    if version not in _PRE_134:
        return None
    other = (counterpart or {}).get("fields", {})
    names = {"stored"} if entry.get("extractor") else _BYTE_FIELDS.union(("stored",))
    for name in names.intersection(fields):
        if _ambiguous_bytes(fields[name], name, paths, other.get(name, _NO_PEER)):
            return "legacy_bytes_unverified"
    if (paths is None and scope.get("kind") == "offline" and not entry.get("extractor")
            and _untyped_preview(fields)):
        return "legacy_bytes_unverified"
    return None


def query_uncertainty(entries, version, scope, required, rules):
    if version not in _PRE_140 or not (required or rules):
        return None
    if inventory_query_unverified(entries, version, required, rules, offline=scope.get("kind") == "offline"):
        return "legacy_inventory_unverified"
    paths = {name.removeprefix("fields.") for name in required}
    paths.update(key.removeprefix("fields.") for key, _, _ in rules)
    for entry in entries:
        reason = uncertain_type(entry, version, scope, paths)
        if reason:
            return reason
        # Earlier extractors coalesced 1, 2 and -1. A stored True proves
        # neither that a flag was valid nor that a false filter may exclude
        # the machine. A check on an unrelated counter is unaffected.
        if paths.intersection(normalized_true_fields(entry, scope)):
            return "legacy_boolean_unverified"
    return None


def recorded_booleans(rows, keys, version, scope):
    """Diff compares stored states only. Advertise where raw flags cannot be verified."""
    result = set()
    if version in _PRE_140:
        for key in keys:
            result.update(normalized_true_fields(rows.get(key), scope))
    return result


def comparison_uncertainty(keys, rows, version, scope, *, peers=None):
    if version not in _PRE_140:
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
