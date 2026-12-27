"""Capture boundaries and evidence shared by scans, live samples and snapshot diffs."""

from __future__ import annotations

from .. import __version__
from ..dimensions import dimension_id_of, dimension_key
from ..filters import evaluate_rule, matches, parse_filters, resolve_field
from .identity import offline_registration
from .legacy import (capture_version, legacy_folders, recorded_dims_only, unverified_empty_world,
                     unverified_filter, unverified_machine_census, verified_writer)

_IDENTITY_FIELDS = frozenset(("mID", "machine", "machineName", "machineClass",
                              "machineCategory", "machineDisplay", "machineDisplayZh"))


def _selector_name(name):
    """A business-field qualifier must not bypass identity coverage checks."""
    field = name.removeprefix("fields.")
    # 'machine' is row metadata. A plugin's fields.machine is independent.
    return field if field in _IDENTITY_FIELDS and field != "machine" else name


class Selection:
    """Field availability before filtering, including rows rejected by an earlier rule."""

    def __init__(self, names, rules=None):
        self.candidates = 0
        self.available = dict.fromkeys(names, 0)
        self.rules = tuple(rules or ())
        self.tested = {rule[0] for rule in self.rules}
        self.identity_names = {name for name in self.tested if _selector_name(name) in _IDENTITY_FIELDS}
        self.identity_observed = False
        self.unresolved = self.available.copy()
        self.invalid_fields = set()

    def observe(self, entry):
        self.candidates += 1
        # A present but unusable value (for example an object tested as
        # a number) must not become evidence for an empty selection.
        unknown = set()
        excluded = False
        identified = bool(self.identity_names)
        for rule in self.rules:
            outcome = evaluate_rule(entry, rule)
            if outcome is None:
                unknown.add(rule[0])
            elif not outcome:
                excluded = True
            if not outcome and rule[0] in self.identity_names:
                identified = False
        self.identity_observed |= identified
        for field in entry.get("invalid_fields", ()):
            # A partial export can lack an ID altogether. If an explicit
            # ID test already records that absence, report the missing field
            # once. Never suppress a value supplied with the wrong type.
            if (field == "mID" and entry.get("machine") == "GTMultiblock"
                    and entry.get("fields", {}).get("mID") is None and not excluded
                    and any(_selector_name(key) == "mID" for key in unknown)):
                continue
            self.invalid_fields.add(field)
        # A known false predicate excludes the row even if a peer is unknown.
        for name in self.available:
            if name not in self.tested and resolve_field(entry, name) is None:
                unknown.add(name)
            if name not in unknown:
                self.available[name] += 1
            elif not excluded:
                self.unresolved[name] += 1

    def summary(self, other=None):
        count = self.candidates
        available = self.available.copy()
        unresolved = self.unresolved.copy()
        if other is not None:
            count += other.candidates
            for name, value in other.available.items():
                available[name] += value
                unresolved[name] += other.unresolved[name]
        missing = {name: count - value for name, value in available.items()}
        # If no candidate supplies the field we cannot validate the name.
        # A contradictory query must not silently hide a spelling error.
        for name, seen in available.items():
            if not seen:
                unresolved[name] = missing[name]
        result = {"candidates": count, "available": available, "missing": missing}
        invalid = self.invalid_fields | (other.invalid_fields if other is not None else set())
        if invalid:
            result["invalid_fields"] = sorted(invalid)
        if missing != unresolved:
            result["unresolved"] = unresolved
        return result


def selection_summary(entries, names, rules=None):
    selection = Selection(names, rules)
    if selection.available:
        for entry in entries:
            selection.observe(entry)
    else:
        selection.candidates = len(entries)
        for entry in entries:
            if entry.get("invalid_fields"):
                selection.invalid_fields.update(entry["invalid_fields"])
    return selection.summary()


def missing_fields(selection):
    if not selection["candidates"]:
        # An empty machine selection supplies no evidence about field names.
        return []
    return [key for key, count in selection.get("unresolved", selection["missing"]).items() if count]


def known_machine(machine, profile=None, *, plugins=None):
    """Do not prove absence from a name that may just be a typo."""
    from ..machines import canonical_machine_name
    value = canonical_machine_name(machine).casefold()
    if value in ("", "*", "all", "machine", "multiblock", "hatch", "pipe", "storage", "other"):
        return True
    if value.removeprefix("-").isdecimal():
        return True
    from ..extractors import EXTRACTORS
    from ..machines import registry
    catalog = registry()
    profile = catalog.profile_named(profile) if isinstance(profile, str) else None
    needle = "".join(ch for ch in value if ch.isalnum())
    if not needle:
        return False

    def named(name):
        # Keep the same punctuation-insensitive lookup as the reader.
        return needle in "".join(ch for ch in name.casefold() if ch.isalnum())

    # Only the plugins recorded by a saved scan can establish an empty
    # selection. A different plugin installed at replay time cannot do so.
    if plugins and any(named(spec.partition(":")[2].rpartition(":")[0]) for spec in plugins):
        return True
    if any(value == name.casefold() and int(mid) not in pack._machines
           for pack in ([profile] if profile else catalog.profiles)
           for mid, name in pack._id_names.items()):
        return True
    names = (catalog.exact_names if not profile else (
        name.casefold() for item in (*profile._by_class.values(), *profile._machines.values())
        for name in (item.class_name, item.label, item.display, item.display_zh) if name))
    return (any(named(name) for name in names)
            or any(named(extractor.name) for extractor in EXTRACTORS
                   if plugins is None or getattr(extractor, "builtin", False)))


def _derive_coverage(scope, *, replay):
    """Apply the same evidence rules to a new capture and a validated copy.

    Stored reasons remain evidence of earlier gaps. Clearing them or changing
    a status cannot undo facts retained in the counts and field census.
    """
    kind = scope["kind"]
    selection = scope.get("selection", {})
    reasons = list(scope.get("reasons") or ())
    missing = set(scope.get("missing_fields", ()))
    invalid = set(scope.get("invalid_fields", ()))
    for key in ("selection", "projection", "until_selection"):
        if key in scope:
            missing.update(missing_fields(scope[key]))
            invalid.update(scope[key].get("invalid_fields", ()))
    empty = kind == "offline" and not selection["candidates"]
    rules = parse_filters(scope["where"]) if empty or (kind == "offline" and not scope["count"]) else ()
    if empty and scope["where"]:
        from ..field_catalog import incompatible_operands, unverified_fields
        names = [name for name, _, _ in rules]
        missing.update(unverified_fields(names, scope["machine"], scope["profile"]))
        missing.update(incompatible_operands(rules, scope["machine"], scope["profile"]))
    scope["missing_fields"] = sorted(missing)
    if invalid:
        scope["invalid_fields"] = sorted(invalid)
    stats = scope.get("stats") or {}
    scope["parse_errors"] = max(scope.get("parse_errors") or 0, stats.get("parse_errors", 0))
    for key in ("parse_errors", "unverified_world", "ambiguous_dims", "invalid_fields"):
        if scope.get(key):
            reasons.append(key)
    if scope.get("missing_dims") or (kind == "offline" and not scope["dims"]):
        reasons.append("missing_dims")
    if empty and not known_machine(scope["machine"], scope["profile"],
                                   plugins=scope.get("plugins", ()) if replay else None):
        reasons.append("unknown_machine")
    if missing:
        reasons.append("missing_fields")
    if scope.get("ambiguous_ids"):
        reasons.append("ambiguous_profile")
    if scope.get("duplicates"):
        reasons.append("duplicate_positions")
    if scope.get("invalid"):
        reasons.append("invalid_positions")
    if scope.get("offset") or (scope.get("total_count") or 0) > scope["count"]:
        scope["truncated"] = True
        reasons.append("pagination")
    if scope.get("max_machines") and (scope.get("raw_count") or scope["count"]) >= scope["max_machines"]:
        scope["truncated"] = True
        reasons.append("sample_limit")
    if scope["truncated"] and "pagination" not in reasons:
        reasons.append("sample_limit" if kind == "live" else "limit_reached")
    if scope.get("fields"):
        reasons.append("projection")
    if unchecked_chunks(scope):
        reasons.append("unverified_chunks")
    if kind == "offline" and not scope["count"] and not reasons and scope["where"]:
        selector = scope["machine"] if scope.get("plugins") or scope.get("identity_observed") else None
        if not covers_snapshot_query(scope, selector, scope["where"], rules,
                                     spatial=False, found=False):
            reasons.append("target_not_covered")
    scope["reasons"] = list(dict.fromkeys(reasons))
    if reasons and scope["status"] != "unknown":
        scope["status"] = "partial"
    return scope


def capture_scope(*, kind, profile, profile_source, dims, machine, where, include_fallback,
                  count, selection, truncated=False, missing_dims=(), stats=None,
                  bounds=None, sort=None, top=None, limit=None, **extra):
    """Build the JSON-safe description of the data actually available in a capture."""
    return _derive_coverage({
        "tool_version": __version__, "kind": kind, "profile": profile,
        "profile_source": profile_source, "dims": list(dims), "machine": (machine or "").strip() or None,
        "where": list(where), "include_fallback": bool(include_fallback),
        "bounds": list(bounds) if bounds is not None else None,
        "sort": sort, "top": top, "limit": limit, "fields": None, "count": count,
        "truncated": bool(truncated), "stats": stats, "selection": selection,
        "missing_dims": list(missing_dims), "status": "complete", "reasons": [], **extra,
    }, replay=False)


def unchecked_chunks(scope):
    """Quick reads can omit a second match or a conflicting record."""
    return scope.get("kind") == "offline" and (
        scope.get("position_pruned", bool(scope.get("bounds"))) or
        (scope.get("stats") or {}).get("chunks_skipped", 0))


def project_scope(scope, *, fields=None, offset=0, limit=None, count=None, entries=None):
    """Describe an output page, retaining the scope of an independently saved full snapshot.

    Entries are the rows on the page before field projection. The original scan
    limit is independent of pagination.
    """
    result = dict(scope or {})
    reasons = list(result.get("reasons") or ())
    if not scope:
        reasons.append("missing_scope")
        result["status"] = "unknown"
    if isinstance(fields, str):
        fields = [item.strip() for item in fields.split(",") if item.strip()]
    if fields:
        result["fields"] = sorted(set(fields))
        reasons.append("projection")
        if entries is not None:
            coverage = selection_summary(entries, result["fields"])
            result["projection"] = coverage
            missing = missing_fields(coverage)
            if missing:
                result["missing_fields"] = sorted(set(result.get("missing_fields", ())) | set(missing))
                reasons.append("missing_fields")
    total = result.get("count")
    if count is None:
        if entries is not None:
            count = len(entries)
        elif total is not None:
            count = max(0, total - offset)
            if limit:
                count = min(count, limit)
    if offset or limit or count != total:
        result.update(offset=offset, page_limit=limit, total_count=total)
        if offset or count != total:
            result["truncated"] = True
            reasons.append("pagination")
    if count is not None:
        result["count"] = count
    result["reasons"] = list(dict.fromkeys(reasons))
    if reasons and result.get("status") != "unknown":
        result["status"] = "partial"
    return result


def _conditions(scope):
    expressions = list(scope.get("where") or ())
    if scope.get("role") == "trigger":
        expressions.extend(scope.get("until") or ())
    # Order and whitespace around the operator do not affect an AND query.
    return {(_selector_name(name), "=" if op == "==" else op, type(value) is bool, value)
            for name, op, value in parse_filters(expressions)}


def covers_query(scope, where):
    """Prove that a requested conjunction implies the original selection.

    Accept exact clauses and stricter scalar bounds. Do not assume a true
    count today is proof that a wider condition would have the same count.
    """
    requested = _conditions({"where": where or []})

    def implies(original, query):
        name, op, is_bool, value = original
        field, other, boolean, threshold = query
        if field != name or boolean != is_bool:
            return False
        if original == query:
            return True
        if other == "=" and op == "!=":
            return threshold != value
        if is_bool or isinstance(value, str) or isinstance(threshold, str):
            return False
        if op in (">", ">=") and other in ("=", ">", ">="):
            return threshold > value or (threshold == value and (op == ">=" or other == ">"))
        if op in ("<", "<=") and other in ("=", "<", "<="):
            return threshold < value or (threshold == value and (op == "<=" or other == "<"))
        return False

    return all(any(implies(old, clause) for clause in requested) for old in _conditions(scope))


def covers_machine_query(scope, machine, found):
    """Only a selector contained by the original machine set is provable.

    Finding a few matching records does not establish completeness. In
    particular a substring like "MTE" also finds machines outside the default
    multiblock set. Only rely on exact, version-aware catalog identities here.
    """
    from ..machines import canonical_machine_name

    if scope.get("kind") == "live":
        from ..live.convert import covers_live_query
        return covers_live_query(scope, machine, found)
    return _covers_machine(scope, canonical_machine_name(scope.get("machine")),
                           canonical_machine_name(machine), found)


def _covers_machine(scope, original, wanted, found):
    from ..machines import registry
    from .snapshot import _matches_machine_filter

    if original.removeprefix("-").isdecimal():
        original = str(int(original))
    if wanted.removeprefix("-").isdecimal():
        wanted = str(int(wanted))
    if original == wanted or (original in ("", "all", "*") and scope.get("include_fallback")):
        return bool(found or known_machine(wanted, scope.get("profile"), plugins=scope.get("plugins", ())))
    if wanted in ("*", "all", "gtmachine"):
        return False
    if not original:
        original = "multiblock"
    if original == wanted:
        return True
    catalog = registry()
    numeric = wanted.removeprefix("-").isdecimal()
    if scope.get("kind") == "offline":
        # A catalog match cannot rule out an excluded legacy alias, a
        # signature-only match under another ID, or a conflicting pipe host.
        # Old filtered captures can still replay their original selectors.
        exceptions = scope.get("selector_exceptions")
        if not exceptions or exceptions["overflow"] or wanted.casefold() in exceptions["excluded"]:
            return False
        if (exceptions["custom_aliases"] and not numeric
                and wanted not in ("multiblock", "machine", "hatch", "pipe", "storage", "other")
                and wanted.casefold() not in catalog.exact_names):
            return False
    if scope.get("plugins") or scope.get("custom_extractors"):
        # The catalog can prove a class/ID belongs to a category. It cannot
        # prove which extractor a plugin chose for all instances of that ID.
        if (original not in ("multiblock", "machine", "hatch", "pipe", "storage", "other")
                and not original.removeprefix("-").isdecimal()
                and original.casefold() not in catalog.exact_names):
            return False
        if not numeric and wanted.casefold() not in catalog.exact_names:
            return False
    profile = catalog.profile_named(scope.get("profile"))
    packs = [profile] if profile else catalog.profiles
    seen = False
    for pack in packs:
        if numeric:
            mid = int(wanted)
            candidates = [(mid, pack.machine_for_id(mid))]
        else:
            candidates = pack._machines.items()
        for mid, target in candidates:
            if target is None:
                continue
            te = {"mID": mid}
            if not numeric and not _matches_machine_filter(wanted, target, "GTMachineProfile", te):
                continue
            if not _matches_machine_filter(original, target, "GTMachineProfile", te):
                return False
            seen = True
    return seen


def _known_identity_literal(scope, key, value):
    """Equality in --where is case-sensitive, unlike the fuzzy --machine selector."""
    if key == "machineCategory":
        return value in ("multiblock", "machine", "hatch", "pipe", "storage", "other")
    from ..extractors import EXTRACTORS
    from ..machines import registry
    if key == "machine":
        if any(value == item.name and getattr(item, "builtin", False) for item in EXTRACTORS):
            return True
        if any(value == item.partition(":")[2].rpartition(":")[0] for item in scope.get("plugins", ())):
            return True
    catalog = registry()
    pack = catalog.profile_named(scope.get("profile"))
    attribute = {"machine": "label", "machineName": "label", "machineClass": "class_name",
                 "machineDisplay": "display", "machineDisplayZh": "display_zh"}[key]
    return any(getattr(machine, attribute) == value
               for profile in ([pack] if pack else catalog.profiles)
               for machine in (*profile._by_class.values(), *profile._machines.values()))


def covers_snapshot_query(scope, selector, where, rules, *, spatial, found, selector_seen=False):
    """A bare replay asserts only the saved records. New targets need proof."""
    if not (selector or rules or spatial):
        return True
    conditions = list(where or ())
    if selector and selector.strip().removeprefix("-").isdecimal():
        conditions.append("mID=" + selector.strip())
    if not covers_query(scope, conditions):
        return False
    if selector and scope.get("selection", {}).get("candidates"):
        from ..machines import canonical_machine_name
        # A custom name may be absent from the catalog. A scan that
        # actually saw candidates for this exact selector established it.
        selector_seen |= canonical_machine_name(selector) == canonical_machine_name(scope.get("machine"))
    if selector and not (found or selector_seen) and not known_machine(
            selector, scope.get("profile"), plugins=scope.get("plugins", ())):
        return False
    targets = [selector] if selector else []
    identity_rule = False
    captured = _conditions(scope)
    witnessed = scope.get("count") or scope.get("identity_observed")
    # The default offline scan omits non-multiblocks. A literal repeated
    # verbatim is sufficient to replay the same query, but a new filter
    # still needs proof that its identity covers the requested machines.
    same_query = (not spatial and (selector or not scope.get("machine"))
                  and _conditions({"where": where}) == captured)
    for key, op, val in rules:
        key = _selector_name(key)
        if scope.get("kind") == "live":
            if key in ("runtime_class", "runtime_full_class"):
                # A runtime class can include an unregistered ID. Require a
                # full sample or an explicit selector bounding the query.
                identity_rule = True
                continue
            if key in ("raw.mID", "fields.raw.mID"):
                key = "mID"
        original = (key, "=" if op == "==" else op, type(val) is bool, val) in captured
        if original and key == "dim" and scope.get("count"):
            continue
        if original and witnessed and key in _IDENTITY_FIELDS and same_query:
            continue
        if key == "dim":
            if op in ("=", "=="):
                if not isinstance(val, str):
                    return False
                if scope.get("kind") == "live":
                    if not found and dimension_key(val) not in {dimension_key(d) for d in scope["dims"]}:
                        return False
                elif val not in scope["dims"]:
                    return False
            if op not in ("=", "==") and not scope.get("all_dimensions"):
                return False
        if key not in _IDENTITY_FIELDS:
            continue
        identity_rule = True
        if op not in ("=", "=="):
            continue
        if key == "mID":
            if isinstance(val, (str, bool)) or val != int(val):
                return False
            val = int(val)
        elif not isinstance(val, str) or not val.strip():
            return False
        elif not found:
            witnessed_literal = witnessed and (key, "=", False, val) in captured
            if not witnessed_literal and not _known_identity_literal(scope, key, val):
                return False
        # A plugin's row label and payload can equal a registered name or
        # category on an entirely different source. Only the original
        # --machine selector bounds that set, not an equality in --where.
        if scope.get("kind") == "live" and key != "mID":
            from ..live.convert import decoded_identity_target
            target = decoded_identity_target(scope, key, val)
            if target:
                targets.append(target)
        elif not (scope.get("plugins") or scope.get("custom_extractors")):
            targets.append(str(val))
    if targets:
        # Conjunctive rules: any one exact selector can bound the others.
        return any(covers_machine_query(scope, target, found or (selector_seen and target == selector))
                   for target in targets)
    if identity_rule:
        # A range or an exclusion can span every category. A capture of
        # just one machine type cannot prove that no others would match.
        if scope.get("kind") == "live":
            return covers_machine_query(scope, "all", found)
        return (scope.get("machine") or "").casefold() in ("", "all", "*") and scope["include_fallback"]
    return True


def _selectors(scope, exact=()):
    from ..machines import canonical_machine_name
    fallback = scope.get("include_fallback")
    if scope.get("kind") == "live":
        from ..live.convert import live_filter_key
        machine = live_filter_key(scope)
        # --all only changes the default selector. An explicit filter is
        # already represented in the key, including unrestricted sampling.
        fallback = None
    else:
        machine = canonical_machine_name(scope.get("machine"))
    if machine in ("all", "*"):
        machine = ""
    if scope.get("kind") != "live" and machine.removeprefix("-").isdecimal():
        machine = str(int(machine))
    # Worlds can have two physical dimension folders for one numeric ID.
    # Only collapse aliases where the mapping is unambiguous.
    aliases = set(scope.get("dimension_aliases", ())).union(exact)
    conditions = _conditions(scope)
    # A row predicate tests the literal label, even for an empty dimension.
    # DIM1 and DIM_1 compare by ID only if the filter covers both or neither.
    dim_rules = [(key, op, value) for key, op, _, value in conditions if key == "dim"]
    dims = frozenset((dimension_key(dim, aliases), matches({"dim": dim}, dim_rules))
                     for dim in scope.get("dims", ()))
    return {
        "source": scope.get("kind"), "profile": scope.get("profile"),
        "dims": dims,
        "machine": machine, "where": conditions,
        "fallback": fallback, "bounds": tuple(scope.get("bounds") or ()),
        "field": frozenset(scope.get("fields") or ()),
        "plugins": tuple(scope.get("plugins") or ()),
    }


def _is_count(value):
    return type(value) is int and value >= 0


def _valid_selection(value):
    if not isinstance(value, dict) or not _is_count(value.get("candidates")):
        return False
    gaps = value.get("invalid_fields", [])
    if not isinstance(gaps, list) or any(not isinstance(k, str) or not k.strip() for k in gaps):
        return False
    available, missing = value.get("available"), value.get("missing")
    if not isinstance(available, dict) or not isinstance(missing, dict) or available.keys() != missing.keys():
        return False
    unresolved = value.get("unresolved", missing)
    if not isinstance(unresolved, dict) or unresolved.keys() != missing.keys():
        return False
    return all(isinstance(name, str) and _is_count(count) and _is_count(missing[name])
               and count + missing[name] == value["candidates"]
               and _is_count(unresolved[name]) and unresolved[name] <= missing[name]
               and (count > 0 or unresolved[name] == missing[name])
               for name, count in available.items())


def valid_live_clock(record, *, saved=False):
    """Agent stamps are integers. Snapshot writers encode absent stamps as null."""
    return all(key not in record or type(record[key]) is int or (saved and record[key] is None)
               for key in ("tick", "time"))


def _valid_scope(scope, count):
    if (not isinstance(scope, dict) or scope.get("kind") not in ("offline", "live")
            or scope.get("status") not in ("complete", "partial", "unknown")
            or not _is_count(scope.get("count")) or scope["count"] != count
            or not isinstance(scope.get("include_fallback"), bool)
            or not isinstance(scope.get("truncated"), bool)
            or not all(key in scope for key in ("dims", "machine", "where", "profile", "reasons"))):
        return False
    for key in ("dims", "where", "until", "reasons", "missing_fields", "missing_dims", "fields",
                "plugins", "invalid_fields", "ambiguous_dims", "dimension_aliases", "excluded_runtime_classes"):
        values = scope.get(key, [])
        if key == "fields" and values is None:
            continue
        if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip()
                                               for item in values):
            return False
    if "selector_exceptions" in scope:
        exceptions = scope["selector_exceptions"]
        if (scope["kind"] != "offline" or not isinstance(exceptions, dict)
                or not isinstance(exceptions.get("custom_aliases"), bool)
                or not isinstance(exceptions.get("overflow"), bool)
                or not isinstance(exceptions.get("excluded"), list)
                or any(not isinstance(s, str) or not s for s in exceptions["excluded"])):
            return False
    if "probe_protocol" in scope and (scope["kind"] != "live" or scope["probe_protocol"] != 21):
        return False
    if "dimension_inputs" in scope:
        inputs = scope["dimension_inputs"]
        folders = set(scope["dims"]) | set(scope.get("dimension_aliases", ()))
        if scope["kind"] != "offline" or not isinstance(inputs, dict) or any(
                not isinstance(key, str) or not key.strip() or key in folders
                or dimension_key(key)[0] != "label" or value not in scope["dims"]
                for key, value in inputs.items()):
            return False
    for key in ("machine", "sort", "profile", "profile_source", "role", "tool_version",
                "level_name", "world", "world_fingerprint"):
        if scope.get(key) is not None and not isinstance(scope[key], str):
            return False
    if any(key in scope and not isinstance(scope[key], bool)
           for key in ("fast", "fast_requested", "unverified_world", "all_dimensions",
                       "position_pruned", "identity_observed", "class_id_prefilter")):
        return False
    for key in ("pid", "tick", "time"):
        if scope.get(key) is not None and type(scope[key]) not in (str, int, float):
            return False
    if scope["kind"] == "live" and not valid_live_clock(scope, saved=True):
        return False
    for key in ("parse_errors", "offset", "limit", "top", "page_limit", "total_count", "max_machines",
                "raw_count", "received_count", "ambiguous", "duplicates", "invalid",
                "identity_conflicts", "elapsed_ms", "probe_protocol"):
        if scope.get(key) is not None and not _is_count(scope[key]):
            return False
    if scope["kind"] == "offline" and "selection" not in scope:
        return False
    for key in ("selection", "projection", "until_selection"):
        if key in scope and not _valid_selection(scope[key]):
            return False
    for key in ("ambiguous_ids", "failed_dims"):
        ids = scope.get(key, [])
        if not isinstance(ids, list) or any(type(mid) is not int for mid in ids):
            return False
    bounds = scope.get("bounds")
    if bounds is not None and (not isinstance(bounds, list) or len(bounds) != 6
                               or any(type(n) is not int for n in bounds)
                               or any(bounds[i] > bounds[i + 3] for i in range(3))):
        return False
    stats = scope.get("stats")
    if stats is not None and (not isinstance(stats, dict) or not all(_is_count(n) for n in stats.values())):
        return False
    try:
        _selectors(scope)
        if scope.get("until") and scope.get("role") != "trigger":
            parse_filters(scope["until"])
    except (ValueError, TypeError):
        return False
    return scope["status"] == "complete" or bool(scope["reasons"])


def _plugin_identity_ok(row, fields, identity, packs, plugins):
    """Validate only registration fields supplied by the scanner, not custom measurements."""
    from .snapshot import _registered_aliases
    from ..machines import _legacy_machine, registry

    name = row.get("extractor")
    if not isinstance(identity, dict) or not name or name != row.get("machine"):
        return False
    # Applications can inject an extractor without loading a plugin file.
    # A registered label alone cannot turn a built-in into such an extractor.
    if plugins:
        if not any(name == item.partition(":")[2].rpartition(":")[0] for item in plugins):
            return False
    elif name.casefold() in registry().exact_names:
        return False
    mid = identity.get("mID")
    if "mID" in identity and (type(mid) is not int or type(fields.get("mID")) is not int
                              or fields.get("mID") != mid):
        return False
    if "aliases" not in identity:
        # An arbitrary plugin may own fields named machineClass or mID.
        # An attached category plus the scanner's class needs its alias list.
        return "machineCategory" not in identity or "machineClass" not in fields
    aliases = identity["aliases"]
    category = identity.get("machineCategory")
    cls = fields.get("machineClass")
    if (type(mid) is not int or not isinstance(aliases, list) or not aliases
            or not all(isinstance(a, str) and a for a in aliases)
            or category != fields.get("machineCategory") or not isinstance(cls, str)):
        return False
    if category == "pipe" and not cls and aliases == ["GTMetaPipe", "pipe"]:
        return True
    for pack in packs:
        machine = pack.machine_for_id(mid)
        if machine is None:
            # A signature can identify a class under an unregistered ID.
            machine = pack.machine_for_class(cls) if cls else _legacy_machine(mid, pack, strict=True)
        if (machine is not None and machine.category == category and machine.class_name == cls
                and set(aliases) == {a for a in _registered_aliases(machine) if a}):
            return True
    return False


def _offline_identity_ok(row, fields, packs, plugins, *, tagged=False):
    """Check the saved registration as one unit, using one compatible pack."""
    from ..machines import registry

    mid = fields.get("mID")
    label = row.get("machine") or ""
    identity = row.get("source_identity")
    if identity is not None:
        return _plugin_identity_ok(row, fields, identity, packs, plugins)
    if row.get("extractor"):
        return False  # The extractor tag and source identity were introduced together.
    ids = fields.get("machineIds")
    if mid is not None and type(mid) is not int:
        return False
    if ids is not None and (not isinstance(ids, list) or any(type(n) is not int for n in ids)
                            or (ids and mid not in ids)):
        return False
    if not fields and label and not plugins:
        return False
    if not tagged and plugins and any(label == spec.partition(":")[2].rpartition(":")[0] for spec in plugins):
        return True
    # A generic fallback does not populate registration metadata.
    # A single injected alias must not select a class.
    if label.casefold() not in registry().exact_names and not any(
            key in fields for key in ("machineCategory", "machineClass", "machineDisplay",
                                      "machineDisplayZh", "machineIds")):
        # Writers recording selector exceptions also tag every plugin.
        # An untagged generic row can only be one of the two fallbacks.
        if tagged:
            if label not in ("GTMachine", "GTMultiblock"):
                return False
            if label == "GTMultiblock" and not all(type(fields.get(k)) is int for k in ("progress", "max")):
                return False
        if label in ("GTMachine", "GTMultiblock"):
            # A known ID would have selected the schema extractor (including
            # name-only registrations). A plugin's own label is handled above.
            if fields.get("machineName") is not None or (tagged and label == "GTMachine" and mid is None):
                return False
            if mid is not None and any(pack.machine_for_id(mid) or str(mid) in pack._id_names for pack in packs):
                return False
        return True
    if type(mid) is not int or fields.get("machineName", label) != label:
        return False
    if ids == []:
        return False
    if label == "GTMetaPipe" and fields.get("machineCategory") == "pipe":
        # A generic pipe can use the same number as a registered controller.
        # It is not an instance of that controller, even in a pinned pack.
        return ids == [mid] and not any(fields.get(name) for name in (
            "machineClass", "machineDisplay", "machineDisplayZh"))
    return offline_registration(label, fields, packs) is not None


def _consistent_stats(scope, candidates):
    """Check only relationships that hold for partial scans and skipped chunks too."""
    stats = scope.get("stats") or {}
    chunks = stats.get("chunks")
    parsed = stats.get("chunks_parsed")
    tiles = stats.get("tile_entities")
    if tiles is not None and tiles < candidates:
        return False
    if (tiles or candidates) and (parsed == 0 or chunks == 0):
        return False
    if stats.get("regions") == 0 and (chunks or parsed or tiles or candidates):
        return False
    if {"chunks", "chunks_parsed", "chunks_skipped"}.intersection(stats):
        if chunks is None or parsed is None or "chunks_skipped" not in stats:
            return False
        errors = max(scope.get("parse_errors") or 0, stats.get("parse_errors", 0))
        # Some errors occur after a chunk was counted as parsed.
        if not 0 <= chunks - parsed - stats["chunks_skipped"] <= errors:
            return False
        if "regions" in stats and chunks > 1024 * stats["regions"]:
            return False
    return True


def _consistent_chunk(row):
    chunk = row.get("chunk")
    if chunk is None:
        return True
    pos = row.get("pos")
    return (isinstance(chunk, (list, tuple)) and len(chunk) == 2
            and all(type(n) is int for n in chunk)
            and isinstance(pos, (list, tuple)) and len(pos) == 3
            and all(type(n) is int or type(n) is float and n.is_integer() for n in pos)
            and tuple(chunk) == (int(pos[0]) >> 4, int(pos[2]) >> 4))


def valid_live_position(row):
    """Apply the same Java coordinate contract before a hit and on replay."""
    dim = dimension_id_of(row.get("dim"))
    pos = row.get("pos")
    return ((dim is None or -(1 << 31) < dim < (1 << 31))
            and isinstance(pos, (tuple, list)) and len(pos) == 3
            and all(type(v) is int and -(1 << 31) <= v < (1 << 31) for v in pos)
            and _consistent_chunk(row))


def _consistent_selection(summary, rules, retained):
    """Each retained row had to supply every predicate used to select it.

    Fully retained historical sets can prove predicates from their rows.
    A reduced set also needs the field census of the excluded candidates.
    """
    if not summary:
        return not rules
    fields = {name for name, _, _ in rules}
    available = summary["available"]
    if available.keys() - fields or any(count < retained for count in available.values()):
        return False
    return fields == available.keys() or (retained > 0 and summary["candidates"] == retained)


def _consistent_rows(scope, entries, exact):
    """Verify observable invariants, not a claim that the input is authentic."""
    from .snapshot import matches_machine
    if scope.get("fields"):
        return True  # A projection may intentionally lack the filter fields.
    selection = scope.get("selection")
    candidates = (selection or {}).get("candidates", len(entries))
    rules = parse_filters(scope["where"])
    if candidates < len(entries) or not _consistent_selection(selection, rules, len(entries)):
        return False
    trigger = scope["kind"] == "live" and scope.get("role") == "trigger" and scope.get("until")
    if (not trigger and scope["status"] == "complete" and not scope["where"]
            and not scope["truncated"] and candidates != len(entries)):
        return False
    if scope["kind"] == "live":
        # The JVM may send extra candidates for category filtering. The
        # post-where set, however, is saved in full except on a trigger.
        raw_count = scope.get("raw_count")
        if raw_count is not None and raw_count < candidates:
            return False
        if raw_count is not None and scope["status"] == "complete" and raw_count != candidates:
            from ..live.convert import captured_selectors
            if ("all", False) in captured_selectors(scope):
                return False
        if "until_selection" in scope:
            tested = scope["until_selection"]["candidates"]
            if (tested < len(entries) or (not trigger and tested != len(entries))
                    or (selection and (tested > candidates or not rules and tested != candidates))):
                return False
        if trigger:
            until = parse_filters(scope["until"])
            if not _consistent_selection(scope.get("until_selection"), until, len(entries)):
                return False
            rules += until
    dims = {dimension_key(dim) for dim in scope["dims"]}
    bounds = scope.get("bounds")
    machine = scope["machine"] if scope["kind"] == "offline" else None
    if scope["kind"] == "offline":
        from ..machines import registry, validate_offline_machine
        try:
            validate_offline_machine(machine)
        except ValueError:
            return False
        if not _consistent_stats(scope, candidates):
            return False
        default = (machine or "").casefold() in ("", "all", "*") and not scope["include_fallback"]
        catalog = registry()
        pack = catalog.profile_named(scope.get("profile"))
        packs = [pack] if pack is not None else catalog.profiles
    else:
        from ..live.convert import live_selection_conflict
        from ..live.evidence import live_identity_conflict
    aliases = {dimension_key(key) for key in scope.get("dimension_aliases", ())} | set(map(dimension_key, exact))
    labelled = scope["kind"] == "offline" and any(name == "dim" for name, _, _ in rules)
    for row in entries:
        fields = row.get("fields") or {}
        if not (valid_live_position(row) if scope["kind"] == "live" else _consistent_chunk(row)):
            return False
        if scope["kind"] == "offline":
            if "fields" not in row or not _offline_identity_ok(
                    row, fields, packs, scope.get("plugins"), tagged="selector_exceptions" in scope):
                return False
            if default:
                source = row.get("source_identity", fields)
                if (source.get("machineCategory") not in (None, "multiblock")
                        or (row.get("machine") == "GTMachine" and not row.get("extractor"))):
                    return False
                if (not source.get("machineCategory") and not row.get("extractor")
                        and type(fields.get("mID")) is int):
                    # A short legacy row may still name a known single-block machine.
                    known = [m for pack in packs if (m := pack.machine_for_id(fields["mID"]))
                             and row.get("machine") in (m.label, m.class_name)]
                    if known and all(m.category != "multiblock" for m in known):
                        return False
        elif (live_identity_conflict(row, scope.get("profile"))
              or live_selection_conflict(row, scope["machine"], scope.get("profile"),
                                         scope["include_fallback"])):
            return False
        dim = row.get("dim")
        if dims and dimension_key(dim) not in dims:
            return False
        if (labelled or dimension_key(dim) in aliases) and dim not in scope["dims"]:
            return False
        if bounds:
            pos = row.get("pos") or ()
            if len(pos) != 3 or any(type(v) not in (int, float) or
                                    not bounds[i] <= v <= bounds[i+3] for i, v in enumerate(pos)):
                return False
        if machine and not matches_machine(row, machine, profile=scope.get("profile")):
            return False
        if rules:
            try:
                if not matches(row, rules):
                    return False
            except ValueError:
                return False
    return True


def page_metadata(total, offset, limit, returned, *, more=False):
    """Both the scan writer and the evidence reader use the observed pre-page count."""
    end = offset + returned
    return {
        "offset": offset, "limit": limit, "returned": returned,
        "total": None if more else total,
        "truncated": bool(offset or more or end < total),
        # An early-stop scan sorted only a prefix and cannot be continued.
        "next_offset": end if end < total and not more else None,
        **({"restart_offset": 0} if more else {}),
    }


def _consistent_page(payload, scope, count):
    # Native --out and GUI snapshots usually carry neither outer field.
    if not payload or scope["kind"] != "offline":
        return True
    total = scope.get("total_count", count)
    if total is None or ("count" in payload and
                         (not _is_count(payload["count"]) or payload["count"] != total)):
        return False
    if "page" not in payload:
        return True
    offset = scope.get("offset") or 0
    limit = min((scope[k] for k in ("page_limit", "limit", "top") if scope.get(k)), default=None)
    remaining = max(total - offset, 0)
    if count != min(remaining, limit or remaining):
        return False
    expected = page_metadata(total, offset, limit, count, more="limit_reached" in scope["reasons"])
    page = payload["page"]
    return (isinstance(page, dict) and ("restart_offset" in page) == ("restart_offset" in expected)
            and all(key in page and type(page[key]) is type(value) and page[key] == value
                    for key, value in expected.items()))


def _consistent_header(meta, scope, count, exact):
    from ..machines import registry
    live = scope["kind"] == "live"
    if "live" in meta and meta["live"] is not live:
        return False
    if scope.get("role") == "trigger" and not (live and scope.get("until")):
        return False
    if scope.get("profile") is not None and not registry().profile_named(scope["profile"]):
        return False
    if scope.get("profile_source") in ("pinned", "detected") and not scope.get("profile"):
        return False
    if "profile_source" in meta and "profile_source" in scope and meta["profile_source"] != scope["profile_source"]:
        return False
    if "ambiguous" in meta and "ambiguous" in scope and meta["ambiguous"] != scope["ambiguous"]:
        return False
    if ("profile" in meta or "profile_source" in meta) and meta.get("profile") != scope["profile"]:
        return False
    if scope["kind"] == "offline" and "dims" in meta:
        dims = meta["dims"]
        if not isinstance(dims, list) or any(not isinstance(d, str) or not d for d in dims):
            return False
        aliases = set(scope.get("dimension_aliases", ())).union(exact)
        if any(name == "dim" for name, *_ in _conditions(scope)):
            aliases.update(scope["dims"])

        def physical(labels):
            return {("folder", label) if label in aliases else dimension_key(label) for label in labels}

        if physical(dims) != physical(scope["dims"]):
            return False
    if any(scope.get(key) and scope[key] < count for key in ("limit", "top", "page_limit")):
        return False
    total = scope.get("total_count")
    return total is None or not count or total >= count + (scope.get("offset") or 0)


def query_scope(scope, entries, version=None):
    """Recompute replay evidence from rows, regardless of flags in the file."""
    result = dict(scope)
    if result["kind"] == "live":
        from ..live.convert import runtime_name_evidence
        result["tool_version"] = capture_version(scope, version)
        result["runtime_names_complete"], result["runtime_simple_only"] = runtime_name_evidence(entries)
    elif not result.get("plugins") and any(row.get("extractor") for row in entries):
        # Applications may register extractors without loading a plugin file.
        result["custom_extractors"] = True
    return result


def assess_scope(meta, count, duplicates=0, invalid=0, *, entries=None, version=None, payload=None):
    """Return a safe, independent description of a stored snapshot's coverage."""
    if not isinstance(meta, dict):
        meta = {"scope": None}
    raw = meta.get("scope")
    if _valid_scope(raw, count):
        scope = query_scope(raw, entries or (), version)
        reasons = list(scope["reasons"])
        duplicates = max(duplicates, scope.get("duplicates") or 0)
        invalid = max(invalid, scope.get("invalid") or 0)
        scope.pop("recorded_dims_only", None)
        if recorded_dims_only(scope, version):
            scope["recorded_dims_only"] = True
        if unverified_empty_world(scope, version):
            reasons.append("legacy_dimensions_unverified")
        if unverified_filter(scope, version, entries):
            reasons.append("legacy_filter_unverified")
        if unverified_machine_census(scope, version):
            reasons.append("legacy_identity_unverified")
        # Older files can have a single writer stamp. With neither stamp
        # we cannot know which lossy capture rules apply to a saved row.
        if payload is not None and not verified_writer(raw, payload):
            reasons.append("scope_conflict")
        exact = legacy_folders(scope, version)
        if not _consistent_header(meta, scope, count, exact) or not _consistent_page(payload, scope, count):
            reasons.append("scope_conflict")
        if entries is not None and not _consistent_rows(scope, entries, exact):
            reasons.append("scope_conflict")
        if entries is not None and any(row.get("invalid_fields") for row in entries):
            reasons.append("invalid_fields")
        if scope.get("identity_conflicts"):
            reasons.append("identity_conflict")
        if (scope.get("failed_dims") or (scope.get("received_count") is not None
                                         and scope["received_count"] != scope.get("raw_count"))):
            reasons.append("incomplete_sample")
    else:
        # Preserve only validated v1.2 provenance. Never expose a malformed
        # selection or projection to a caller that expects a typed scope.
        dims = meta.get("dims")
        if not isinstance(dims, list) or not all(isinstance(dim, str) for dim in dims):
            dims = []
        profile = meta.get("profile")
        scope = capture_scope(
            kind="unknown", profile=profile if isinstance(profile, str) else None,
            profile_source=None, dims=dims, machine=None, where=[], include_fallback=False,
            count=count, selection={"candidates": count, "available": {}, "missing": {}},
        )
        scope.update(status="unknown", tool_version=None)
        reasons = ["invalid_scope" if "scope" in meta else "missing_scope"]
    scope.update(duplicates=duplicates, invalid=invalid, reasons=reasons)
    return _derive_coverage(scope, replay=True)


def _shared_projection(left, right):
    """Find paths visible on both sides, including a parent vs a projected child."""
    if not left and not right:
        return None
    if not left or not right:
        return sorted(left or right)

    def visible(name, fields):
        while name:
            if name in fields:
                return True
            name = name.rpartition(".")[0]
        return False

    return sorted(name for name in left | right if visible(name, left) and visible(name, right))


def compare_scopes(a_meta, b_meta, *, counts, one_sided, duplicates, invalid, allow_partial,
                   rows=(None, None), versions=(None, None), payloads=(None, None),
                   selected=None, machine=None):
    """Decide if absence from a result set can be reported as addition/removal."""
    left = assess_scope(a_meta, counts[0], duplicates["a"], invalid["a"], entries=rows[0],
                        version=versions[0], payload=payloads[0])
    right = assess_scope(b_meta, counts[1], duplicates["b"], invalid["b"], entries=rows[1],
                         version=versions[1], payload=payloads[1])
    reasons = left["reasons"] + right["reasons"]
    unknown = "unknown" in (left["status"], right["status"])
    exact = legacy_folders(left, versions[0]) | legacy_folders(right, versions[1])
    selectors = (_selectors(left, exact), _selectors(right, exact))
    for key, value in selectors[0].items():
        other = selectors[1][key]
        if unknown and (key not in ("profile", "dims") or not value or not other):
            continue
        if value != other:
            reasons.append(key + "_mismatch")
    if any(left.get(key) and right.get(key) and left[key] != right[key]
           for key in ("level_name", "world_fingerprint")):
        reasons.append("source_mismatch")
    # As in check --snapshot, unloaded chunks can hide every requested
    # live target. Two empty selections cannot witness an unchanged machine.
    if (selected == 0 or not any(counts)) and any(side["source"] == "live" for side in selectors):
        reasons.append("live_coverage")
    if one_sided:
        for selected in selectors:
            if selected["source"] == "live":
                reasons.append("live_coverage")
            if selected["machine"] or selected["where"]:
                reasons.append("filtered_scope")
    recorded = {side: scope["dims"] for side, scope in (("a", left), ("b", right))
                if scope.get("recorded_dims_only")}
    return {
        **({"recorded_dims_only": recorded} if recorded else {}),
        "status": "unknown" if unknown else "partial" if reasons else "comparable",
        "reasons": list(dict.fromkeys(reasons)),
        "allow_partial": bool(allow_partial), "legacy": "scope" not in a_meta and "scope" not in b_meta,
        "duplicates": {"a": left["duplicates"], "b": right["duplicates"]},
        "invalid": {"a": left["invalid"], "b": right["invalid"]},
        "unobserved": {"a_only": 0, "b_only": 0}, "compared": 0,
        "projected_fields": _shared_projection(selectors[0]["field"], selectors[1]["field"]),
    }
