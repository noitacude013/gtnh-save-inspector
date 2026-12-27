"""Map live probe samples onto snapshot entries.

The live agent emits Java field names; a save file contains NBT keys. The
generated pack profile records both sides of that mapping, so this module is a
thin adapter: resolve the machine by class name (or ``mID``), run the same
schema extractor the offline path uses, and produce an identical entry shape.

That equality is what makes ``diff`` between an offline snapshot and a live
sample meaningful instead of a wall of spurious changes.
"""

from __future__ import annotations

from functools import lru_cache
import re

from ..core.observations import validate_entry
from ..dimensions import label_for_id
from ..filters import normalize_measurements
from ..machines import get_active_profile
from ..measurements import valid_inventory_summary
from ..extractors.schema import SchemaExtractorLive
from .evidence import live_identity_conflict, mark_duplicate_positions, runtime_names, validate_extension_numbers

_LIVE = SchemaExtractorLive()
_CATEGORIES = frozenset(("machine", "hatch", "multiblock", "pipe", "storage", "other"))


def machine_tokens(machine):
    """The live probe accepts a comma-separated union of selectors."""
    return [token.strip() for token in (machine or "").split(",") if token.strip()]


def selects_all(machine):
    return any(token.casefold() in ("all", "*") for token in machine_tokens(machine))


def multiblocks_only(machine, include_fallback):
    return not include_fallback and (machine or "").strip().lower() in ("", "gtmultiblock")


@lru_cache(maxsize=128)
def _registered_targets(catalog, token, pack):
    """Avoid scanning both catalogs again for every row of a replay."""
    if token.casefold() not in catalog.exact_names and token.casefold() not in catalog.ambiguous_names:
        return ()
    spec = agent_filter(token, pack)
    return tuple(spec.split(",")) if spec and spec != token else ()


def live_selectors(machine, profile=None):
    """Return (selector, literal JVM name) pairs for coverage and comparison.

    The agent accepts case-sensitive class prefixes and suffixes. Only names
    actually translated to registrations can use the catalog's case folding.
    """
    from ..machines import canonical_machine_name, registry
    if selects_all(machine):
        return [("all", False)]
    if (machine or "").strip().casefold() == "gtmultiblock":
        return [("multiblock", False)]
    catalog = registry()
    pack = catalog.profile_named(getattr(profile, "pack", profile))
    result = []
    for token in machine_tokens(machine):
        if token.isdecimal():
            result.append((str(int(token)), False))
        elif token.casefold() in _CATEGORIES:
            result.append((token.casefold(), False))
        elif not _registered_targets(catalog, token, pack):
            result.append((token, True))
        else:
            result.append((canonical_machine_name(token), False))
    return result


@lru_cache(maxsize=128)
def _runtime_targets(catalog, pack, token):
    """Enumerate the registered ID and possible JVM class pairs for a selector.

    A single pipe ID can use either its registered class or a concrete parent.
    Conversely the parent class can match several IDs. Keep the pack in the
    key because registrations and categories can change between releases.
    """
    numeric = token.isdecimal()
    category = token in _CATEGORIES
    targets = set() if numeric or category else set(_registered_targets(catalog, token, pack))
    result = set()
    for profile in ([pack] if pack else catalog.profiles):
        if numeric:
            mid = int(token)
            candidates = [(mid, profile.machine_for_id(mid))]
        else:
            candidates = profile._machines.items()
        for mid, record in candidates:
            if record is None or (category and record.category != token):
                continue
            by_id = numeric or category or "#" + str(mid) in targets
            if by_id:
                # An ID filter also receives unknown mod subclasses. An exact
                # class filter alone cannot account for those rows.
                result.add((profile.pack, mid, None))
            if by_id or "=" + record.class_name in targets:
                result.add((profile.pack, mid, record.class_name))
            parent = profile.concrete_pipe_parent(record)
            if parent and (by_id or "=" + parent.class_name in targets):
                result.add((profile.pack, mid, parent.class_name))
    return frozenset(result)


def _modern_filter(scope):
    from ..core.legacy import _PRE_135
    return scope.get("probe_protocol") == 21 and scope.get("tool_version") not in _PRE_135


def captured_selectors(scope):
    """Describe the filter actually applied, including the default --all alias."""
    machine = scope.get("machine")
    if (machine or "").strip().casefold() in ("", "gtmultiblock"):
        return [("all" if scope.get("include_fallback") else "multiblock", False)]
    return live_selectors(machine, scope.get("profile"))


def _selector_key(tokens, profile):
    """Describe the actual union of JVM tests, retaining client categories."""
    from ..machines import registry
    catalog = registry()
    pack = catalog.profile_named(profile)
    atoms = set()
    for token, literal in tokens:
        if literal:
            atoms.add(("literal", token))
        elif token in _CATEGORIES or token == "all":
            atoms.add(("category", token))
        else:
            # Public labels and qualified names can denote the very same
            # exact JVM test. Factory labels can instead map to one ID.
            targets = _registered_targets(catalog, token, pack)
            atoms.update(("test", name) for name in (targets or ("#" + token,)))
    return frozenset(atoms)


def live_filter_key(scope):
    """Do not conflate a legacy JVM heuristic with the registered ID filter."""
    parts = frozenset(captured_selectors(scope))
    if ("all", False) in parts:
        return ""
    if not _modern_filter(scope):
        if multiblocks_only(scope.get("machine"), scope.get("include_fallback")):
            return ("legacy_default", parts)
        if any(not literal and token in _CATEGORIES for token, literal in parts):
            return ("legacy_category", parts)
    return ("registered", _selector_key(parts, scope.get("profile")))


def _class_census(scope):
    """Only a full, unpruned JVM census can exclude matches outside registered IDs."""
    excluded = scope.get("excluded_runtime_classes")
    if (_modern_filter(scope) and isinstance(excluded, list) and len(excluded) <= 512
            and scope.get("raw_count") is not None
            and scope["raw_count"] == scope.get("selection", {}).get("candidates")):
        return excluded
    return None


def covers_live_query(scope, machine, found):
    """A replay may narrow the actual JVM filter, never widen it."""
    from ..core.legacy import _PRE_140
    from ..machines import registry
    catalog = registry()
    pack = catalog.profile_named(scope.get("profile"))
    modern = _modern_filter(scope)
    if not modern and multiblocks_only(scope.get("machine"), scope.get("include_fallback")):
        # A Java superclass-name heuristic cannot prove coverage of any
        # registered ID, even when one native instance was observed.
        return False
    captured = captured_selectors(scope)
    requested = live_selectors(machine, pack)
    unrestricted = ("all", False) in captured and scope.get("include_fallback")
    complete = scope.get("runtime_names_complete")
    simple_only = scope.get("runtime_simple_only")
    original_tests = _selector_key(captured, scope.get("profile"))
    covered = None
    for wanted, raw in requested:
        if simple_only and _needs_qualification(simple_only, wanted, raw, catalog, pack):
            return False
        # A registered name can translate to an exact JVM class as well as to
        # IDs. An old file with just the decoded label cannot reapply that test.
        if raw:
            if not (complete and found and (unrestricted or (wanted, True) in captured)):
                return False
            continue
        if (not complete and wanted not in _CATEGORIES
                and any(t.startswith("=") for t in _registered_targets(catalog, wanted, pack))):
            return False
        if unrestricted or ((modern or wanted not in _CATEGORIES)
                            and _selector_key(((wanted, False),), scope.get("profile")) <= original_tests):
            continue
        # Before 1.4, a contradictory runtime class could be discarded
        # before checking its ID. Do not widen a filtered legacy sample.
        if (scope.get("tool_version") in _PRE_140 and scope.get("raw_count") is not None
                and scope["raw_count"] > scope.get("selection", {}).get("candidates", 0)):
            return False
        # Even the entire registered ID set cannot rule out an unregistered
        # instance of a runtime class. Require the JVM's exclusion census
        # and proof that no additional rows were removed by the client.
        classes = {t[1:] for t in _registered_targets(catalog, wanted, pack) if t.startswith("=")}
        if classes:
            excluded = _class_census(scope)
            if excluded is None or classes.intersection(excluded):
                return False
        if covered is None:
            covered = set()
            # New probes can ask the JVM for the IDs behind a class as well.
            # A row dropped in Python may have been an extension using that ID.
            # Only claim the extra coverage when every sampled row survived
            # the class filter, before --where or --until was applied.
            complete_ids = ((modern or scope.get("tool_version") == "1.3.4")
                            and scope.get("class_id_prefilter") is True and scope.get("raw_count") is not None
                            and scope["raw_count"] == scope.get("selection", {}).get("candidates"))
            for original, literal in captured:
                if literal:
                    continue
                targets = _runtime_targets(catalog, pack, original)
                if original in _CATEGORIES and not modern:
                    # Previous agents used an exact class for reused IDs.
                    # Preserve coverage of unaffected IDs and exact classes.
                    spec = set(agent_filter(original, pack).split(","))
                    targets = {target for target in targets
                               if "#" + str(target[1]) in spec
                               or (target[2] and "=" + target[2] in spec)}
                covered.update(targets)
                if complete_ids:
                    for mid in _class_ids(catalog, pack, original):
                        covered.update(_runtime_targets(catalog, pack, str(mid)))
        needed = _runtime_targets(catalog, pack, wanted)
        if not needed or not needed.issubset(covered):
            return False
    return bool(requested)


def runtime_name_evidence(entries):
    """Simple names can prove a prefix, but cannot exclude the same name in a package."""
    seen = False
    simple_only = set()
    for row in entries or ():
        names = runtime_names(row)
        if not names:
            return False, []
        if names[0] == names[1]:
            simple_only.add(names[0])
        seen = True
    return seen, sorted(simple_only)


def runtime_names_complete(entries):
    """An empty or legacy capture cannot prove JVM fragment coverage."""
    return runtime_name_evidence(entries)[0]


def _needs_qualification(names, token, literal, catalog, pack):
    if literal:
        return "." in token and token.rsplit(".", 1)[-1] in names
    return any(name.startswith("=") and name.rsplit(".", 1)[-1] in names
               for name in _registered_targets(catalog, token, pack))


def uncertain_runtime_match(entry, machine, profile):
    """A simple name does not establish which Java package supplied it."""
    names = runtime_names(entry)
    if not names or names[0] != names[1] or not machine:
        return False
    from ..machines import registry
    catalog = registry()
    pack = catalog.profile_named(profile)
    return (any(_needs_qualification((names[0],), token, literal, catalog, pack)
                for token, literal in live_selectors(machine, profile))
            and not matches_live_machine(entry, machine, profile))


def decoded_identity_target(scope, key, value):
    """Return a sufficient selector for one decoded --where identity, if provable.

    A decoded label may cover several IDs. A JVM class may also occur on
    an unregistered ID. Both directions need evidence before counting.
    """
    from ..machines import registry

    catalog = registry()
    pack = catalog.profile_named(scope.get("profile"))
    if ("all", False) in captured_selectors(scope) and scope.get("include_fallback"):
        return "all"
    excluded = _class_census(scope)
    if excluded is None:
        return None
    attr = {"machine": "label", "machineName": "label", "machineClass": "class_name", "machineCategory": "category",
            "machineDisplay": "display", "machineDisplayZh": "display_zh"}[key]
    omitted = set(excluded)
    if key == "machine" and any(name.rsplit(".", 1)[-1].rsplit("$", 1)[-1] == value for name in omitted):
        return None
    ids = set()
    for profile in ([pack] if pack else catalog.profiles):
        for mid, record in profile._machines.items():
            if getattr(record, attr) != value:
                continue
            if record.class_name in omitted:
                return None
            ids.add(mid)
    if not ids:
        return None
    return value if key == "machineCategory" else ",".join(map(str, sorted(ids)))


def matches_live_machine(entry, wanted, profile=None):
    """Replay MachineFilter against the runtime class, never a fuzzy label."""
    from ..core.snapshot import machine_id, matches_machine
    from ..machines import registry
    tokens = machine_tokens(wanted)
    if not tokens or selects_all(wanted):
        return True
    if (wanted or "").strip().casefold() == "gtmultiblock":
        return is_multiblock_entry(entry)
    names = runtime_names(entry)
    catalog = registry()
    pack = catalog.profile_named(getattr(profile, "pack", profile))
    for token in tokens:
        if token.isdecimal() or token.startswith("#"):
            if token.startswith("#") and not re.fullmatch(r"#[+-]?\d+", token):
                continue
            try:
                if machine_id(entry) == int(token.removeprefix("#")):
                    return True
            except ValueError:
                continue  # An overlong decimal cannot identify a Java int.
            continue
        targets = _registered_targets(catalog, token, pack)
        if token.casefold() in _CATEGORIES or (targets and not names):
            if matches_machine(entry, token, profile):
                return True
        elif names:
            simple, full = names
            if targets:
                if "=" + full in targets or "#" + str(machine_id(entry)) in targets:
                    return True
            elif token.startswith("="):
                if full == token[1:]:
                    return True
            elif (simple.startswith(token) or simple.endswith(token)
                  or full == token or full.endswith("." + token)):
                return True
    return False


def live_selection_conflict(entry, machine, profile=None, include_fallback=None):
    """A saved row must match at least one alternative of its own capture."""
    if include_fallback is not None and (machine or "").strip().casefold() in ("", "gtmultiblock"):
        return not include_fallback and not matches_live_machine(entry, "multiblock", profile)
    return not matches_live_machine(entry, machine, profile)


def live_candidates(entries, machine, include_fallback=False, profile=None):
    """Check decoded categories as well as the preliminary registration-ID filter."""
    entries = mark_duplicate_positions(entries)
    if multiblocks_only(machine, include_fallback):
        return [entry for entry in entries if is_multiblock_entry(entry)]
    if selects_all(machine) or (machine or "").strip().casefold() in ("", "gtmultiblock"):
        return entries
    return [entry for entry in entries if matches_live_machine(entry, machine, profile)]


def to_pseudo_nbt(fields: dict, machine_class=None) -> dict:
    """Compatibility shim.

    Older callers (and the demo fixtures) used a pseudo-NBT dictionary with the
    Eye-of-Harmony prefix. The profile now maps Java fields to NBT keys itself,
    so the dictionary is returned unchanged; the schema extractor reads Java
    field names directly.
    """
    return dict(fields)


def dimension_label(dimension, labels=None) -> str:
    if type(dimension) is not int or dimension == -2147483648:
        return "DIM_unknown"
    if labels and dimension in labels:
        return labels[dimension]
    return label_for_id(dimension)


def is_multiblock_entry(entry: dict) -> bool:
    """True when a live entry resolved to a multiblock controller."""
    fields = entry.get("fields") or {}
    return fields.get("machineCategory") == "multiblock"


def machine_to_entry(machine: dict, dim_labels=None, *, protocol=None) -> dict:
    """Convert one machine dict from the live agent into a snapshot-style entry."""
    sample = dict(machine)
    if not sample.get("class") and sample.get("mteClass"):
        sample["class"] = sample["mteClass"]
    if not sample.get("class") and isinstance(sample.get("fullClass"), str):
        # Some bridges only supply the binary name. Keep it for the identity
        # check, even if the selected pack can resolve the numeric ID alone.
        tail = sample["fullClass"].rsplit(".", 1)[-1]
        sample["class"] = re.sub(r"^.*\$[0-9]*", "", tail) or tail
    # The tile ID and a reflected mID can disagree. Decode against the tile
    # ID for display, but never let a conflicting value prove a condition.
    raw = sample.get("fields") or {}
    invalid_id = any("mID" in source and type(source["mID"]) is not int
                     for source in (sample, raw))
    if "mID" in sample and "mID" in raw and sample["mID"] != raw["mID"]:
        invalid_id = True
    if invalid_id:
        sample["fields"] = dict(raw)
        if type(sample.get("mID")) is int:
            sample["fields"]["mID"] = sample["mID"]
        else:
            sample.pop("mID", None)
            if type(raw.get("mID")) is not int:
                sample["fields"].pop("mID", None)
    # Validate before a list or a dynamic map can lose unreadable elements
    # outside its visible preview. Their omission hash must remain partial.
    validate_extension_numbers(sample, protocol, source=True)
    fields = _LIVE.extract(sample)
    label = fields.get("machineName") or sample.get("class") or "GTMachine"
    chunk = sample.get("chunk")
    if chunk is None and type(sample.get("x")) is int and type(sample.get("z")) is int:
        chunk = [sample["x"] >> 4, sample["z"] >> 4]
    entry = {
        "dim": dimension_label(sample.get("dim"), dim_labels),
        "chunk": chunk,
        "pos": [sample.get("x"), sample.get("y"), sample.get("z")],
        "machine": label,
        "fields": fields,
    }
    if "duplicatePosition" in sample and sample["duplicatePosition"] is not False:
        entry["duplicate_position"] = True
    # Preserve the JVM names separately from the profile's decoded class.
    # Some bridges emit only an unqualified class name.
    if sample.get("class"):
        entry["runtime_class"] = sample["class"]
        entry["runtime_full_class"] = sample.get("fullClass") or sample["class"]
    profile = get_active_profile()
    if invalid_id or live_identity_conflict(entry, profile.pack if profile else None):
        entry["invalid_fields"] = ["mID"]
    if sample.get("chunkModified") is not None:
        if type(sample["chunkModified"]) is bool:
            entry["chunk_modified"] = sample["chunkModified"]
        else:
            entry.setdefault("invalid_fields", []).append("chunk_modified")
    for root in ("extra", "raw"):
        for key, value in (fields.get(root) or {}).items():
            if isinstance(value, dict) and "fluid" in value and value.get("amount") is None:
                entry.setdefault("invalid_fields", []).append(f"{root}.{key}.amount")
    inventory = sample.get("inventory")
    if inventory is not None and not valid_inventory_summary(inventory):
        entry.setdefault("invalid_fields", []).extend(("inventory.itemCount", "inventory.slotsUsed"))
        if isinstance(fields.get("inventory"), dict):
            fields["inventory"].update(itemCount=None, slotsUsed=None)
    entry = validate_extension_numbers(normalize_measurements(entry), protocol)
    return validate_entry(entry, profile=profile, live=True)


def _class_ids(catalog, pack, token):
    """The actual IDs accompanying a registered JVM class, including pipe children."""
    from ..machines import canonical_machine_name

    if (token.isdecimal() or token.casefold() in _CATEGORIES
            or not any(t.startswith("=") for t in _registered_targets(catalog, token, pack))):
        return set()
    return {mid for _, mid, _ in _runtime_targets(catalog, pack, canonical_machine_name(token))}


def probe_filter(machine, profile=None):
    """Collect registered IDs alongside exact classes, then recheck classes in Python."""
    from ..machines import registry

    spec = agent_filter(machine, profile, include_siblings=True)
    if not spec or "=" not in spec:
        return spec, ""
    catalog = registry()
    extra_ids = {"#" + str(mid) for token in machine_tokens(machine)
                 for mid in _class_ids(catalog, profile, token)}
    extra_ids.difference_update(spec.split(","))
    return ",".join([spec, *sorted(extra_ids)]), ",".join(sorted(extra_ids))


def probe_machine_options(machine, include_fallback, profile):
    if multiblocks_only(machine, include_fallback):
        # Keep mbonly for standalone callers. Supply the actual registration
        # filter so the normal client never depends on superclass spelling.
        return ";mbonly=true;mbids=" + probe_filter("multiblock", profile)[0], False
    spec, evidence = probe_filter(machine, profile)
    options = ";filter=" + spec if spec else ""
    if evidence:
        options += ";evidence=" + evidence
    if spec and not profile:
        # Auto mode can distinguish two known registrations for the
        # same ID. Keep unknown siblings in the sample. An explicit ID,
        # class or literal in the selector union must still win.
        conflicts = _excluded_registrations(machine)
        if conflicts:
            options += ";skipPairs=" + ",".join(conflicts)
    return options, bool(evidence)


def _excluded_registrations(machine):
    from ..machines import registry
    tokens = live_selectors(machine)
    categories = {name for name, raw in tokens if name in _CATEGORIES and not raw}
    if not categories or any(raw for _, raw in tokens):
        return []
    explicit = set(agent_filter(machine).split(","))
    profiles = registry().profiles
    skipped = set()
    for profile in profiles:
        for mid, record in profile._machines.items():
            if (record.category in categories or "#" + str(mid) in explicit
                    or "=" + record.class_name in explicit):
                continue
            if any(mid in p._machines and p._machines[mid].category in categories
                   and p._machines[mid].class_name != record.class_name for p in profiles):
                skipped.add(f"{mid}:{record.class_name}")
    return sorted(skipped)


def agent_filter(machine, profile=None, *, include_siblings=False):
    """Translate registered and display names before the JVM applies its budget."""
    from ..machines import canonical_machine_name, registry
    if not machine or machine.strip().lower() == "gtmultiblock":
        return None
    if ";" in machine:
        raise ValueError("invalid machine filter")
    if selects_all(machine):
        return None
    values = []
    catalog = registry()
    packs = [profile] if profile else catalog.profiles
    for token in machine_tokens(machine):
        if token.isdigit():
            values.append("#" + str(int(token)))
            continue
        matches = set()
        folded = canonical_machine_name(token)
        if folded in _CATEGORIES:
            siblings = set()
            # Narrow the JVM scan before --max applies. For reused IDs such
            # as 15499, only the exact class distinguishes the two categories.
            for pack in packs:
                for mid, m in pack._machines.items():
                    if m.category != folded:
                        continue
                    conflict = any(other._machines[mid].category != folded
                                   for other in catalog.profiles if mid in other._machines)
                    matches.add("=" + m.class_name if conflict and not m.factory else "#" + str(mid))
                    # Before protocol 21, class-only prefilters missed add-ons
                    # sharing the ID. Conversely, a known class assigned a
                    # foreign ID must reach the identity check as well.
                    if include_siblings:
                        siblings.add("#" + str(mid))
                        if m.class_name:
                            siblings.add("=" + m.class_name)
            # An empty category for a pinned pack must never disable filtering.
            # The agent treats '=' as an exact match for an empty class name.
            values.extend(sorted(matches) + sorted(siblings - matches) or ["="])
            continue
        exact = token.casefold() in catalog.ambiguous_names
        for pack in packs:
            for mid, m in pack._machines.items():
                if exact:
                    if token in (m.label, m.class_name, m.class_name.rsplit(".", 1)[-1]):
                        matches.add("=" + m.class_name)
                elif folded == m.class_name.casefold():
                    # A fully qualified registered class is exact, even
                    # when the public label selects a factory tier by ID.
                    matches.add("=" + m.class_name)
                elif folded in (m.label.casefold(), m.display.casefold(), m.display_zh.casefold()):
                    # Some registered add-on pipes instantiate their GT parent
                    # in the world. Match the registration before the JVM cap.
                    by_id = m.factory or pack.concrete_pipe_parent(m) is not None
                    matches.add("#" + str(mid) if by_id else "=" + m.class_name)
                elif m.factory and folded == m.class_name.rsplit(".", 1)[-1].casefold():
                    # The class itself selects all its tiers, without also
                    # selecting similarly named classes such as MTEBasicHullBronze.
                    matches.add("=" + m.class_name)
        values.extend(sorted(matches) or [token])
    return ",".join(dict.fromkeys(values)) or None
