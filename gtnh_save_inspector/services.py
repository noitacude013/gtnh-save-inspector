"""Read-only operations shared by the CLI and the GUI API.

Keeping this layer separate from argparse/HTTP makes the GUI and the CLI use exactly the
same scan/diff/live logic (and lets tests exercise it without a browser).
"""

from __future__ import annotations

import os
import re
import tempfile
import zipfile
import zlib
from collections import Counter
from typing import Callable, Iterable, List, Optional

from .core.byte_values import validate_byte_paths
from .core.preview import PREVIEW_KINDS, fingerprint
from .core.scope import capture_scope, project_scope as project_scope, selection_summary
from .core.snapshot import (
    SNAPSHOT_FORMAT,
    Snapshot,
    assess_snapshot,
    collect,
    diff as diff_snapshots,
    filter_diff_changes,
    load as load_snapshot_file,
    matches_machine as matches_machine,
    preserve_machine_identity,
    remember_selector,
    snapshot_entry as snapshot_entry,
)
from .core.world import (
    ScanCancelled as ScanCancelled,
    ScanStats,
    WorldError,
    WorldSource,
    discover_worlds,
    iter_tile_entities_at,
    open_world,
    read_tile_entity,
)
from .dimensions import ambiguous_dimensions, dimension_key, resolve_dim
from .export import write_csv
from .extractors import find_extractor
from .extractors.plugins import plugin_signature
from .filters import normalize_measurements, parse_filters, resolve_field
from .measurements import reading
from .machines import (
    finish_profile_detection, get_active_profile, gt_identity, infer_scan_profile, prepare_scan_profile,
    registry as machine_registry,
    resolve_machine,
    scan_report,
    scan_scope,
)


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def normalize_path(path) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))


def _split_ignore(value) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError("ignore must be a string or a list of strings")
    result = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError("ignore entries must be strings")
        result.extend(part.strip() for part in item.split(",") if part.strip())
    return result


def validate_snapshot(payload, label="snapshot") -> dict:
    if not isinstance(payload, dict):
        raise ValueError("%s is not a JSON object" % label)
    snapshot = payload.get("snapshot", {})
    if not isinstance(snapshot, dict):
        raise ValueError("%s header is not an object" % label)
    if snapshot.get("meta") is not None and not isinstance(snapshot["meta"], dict):
        raise ValueError("%s metadata is not an object" % label)
    entries = payload.get("entries")
    if not isinstance(entries, list):
        raise ValueError("%s has no entries list" % label)
    fmt = payload.get("format")
    if fmt is not None and type(fmt) is not int:
        raise ValueError("%s format is invalid" % label)
    if fmt is not None and fmt != SNAPSHOT_FORMAT:
        raise ValueError("%s uses unsupported snapshot format %s" % (label, fmt))
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError("%s entry %d is not an object" % (label, index))
        fields = entry.get("fields", {})
        if not isinstance(fields, dict):
            raise ValueError("%s entry %d fields is not an object" % (label, index))
        if "byte_paths" in entry or "byte_count" in entry:
            validate_byte_paths(entry)
        previews = entry.get("preview_hashes", {})
        if not isinstance(previews, dict) or any(
                not isinstance(name, str) or not name or not isinstance(value, str)
                or not re.fullmatch(r"[0-9a-f]{64}", value) for name, value in previews.items()):
            raise ValueError("%s entry %d invalid preview hashes" % (label, index))
        if "preview_count" in entry and (type(entry["preview_count"]) is not int
                                         or entry["preview_count"] < 0):
            raise ValueError("%s entry %d invalid preview count" % (label, index))
        kinds = entry.get("preview_kinds", {})
        if not isinstance(kinds, dict) or any(
                not isinstance(name, str) or not name or kind not in PREVIEW_KINDS
                for name, kind in kinds.items()):
            raise ValueError("%s entry %d invalid preview kinds" % (label, index))
        if "preview_equality" in entry:
            info = entry["preview_equality"]
            if (not isinstance(info, dict) or not isinstance(info.get("mode"), str)
                    or not isinstance(info.get("checksum"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", info["checksum"])
                    or not isinstance(info.get("legacy"), dict)
                    or any(not name or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                           for name, value in info["legacy"].items())):
                raise ValueError("%s entry %d invalid preview equality metadata" % (label, index))
        gaps = entry.get("invalid_fields", [])
        if not isinstance(gaps, list) or any(not isinstance(name, str) or not name for name in gaps):
            raise ValueError("%s entry %d invalid field metadata" % (label, index))
        if "dim" in entry and not isinstance(entry["dim"], str):
            raise ValueError("%s entry %d dim is not a string" % (label, index))
        if "machine" in entry and not isinstance(entry["machine"], str):
            raise ValueError("%s entry %d machine is not a string" % (label, index))
        if "duplicate_position" in entry and type(entry["duplicate_position"]) is not bool:
            raise ValueError("%s entry %d has invalid duplicate_position" % (label, index))
        if entry.get("chunk_modified") is not None and type(entry["chunk_modified"]) is not bool:
            raise ValueError("%s entry %d has invalid chunk_modified" % (label, index))
        for key in ("machine_alias", "extractor", "runtime_class", "runtime_full_class"):
            if key in entry and (not isinstance(entry[key], str) or not entry[key].strip()):
                raise ValueError("%s entry %d has invalid %s" % (label, index, key))
        if "source_identity" in entry:
            source = entry["source_identity"]
            if (not isinstance(source, dict) or entry.get("extractor") != entry.get("machine")
                    or not entry.get("extractor")
                    or ("mID" in source and type(source["mID"]) is not int)
                    or any(k in source and not isinstance(source[k], str)
                           for k in ("machineName", "machineClass", "machineCategory"))
                    or not isinstance(source.get("aliases", []), list)
                    or any(not isinstance(v, str) for v in source.get("aliases", []))):
                raise ValueError("%s entry %d has invalid source identity" % (label, index))
        if "pos" in entry:
            pos = entry["pos"]
            if not (isinstance(pos, list) and len(pos) == 3):
                raise ValueError("%s entry %d pos is invalid" % (label, index))
            if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                       or value is None for value in pos):
                raise ValueError("%s entry %d pos elements must be numbers" % (label, index))
    return payload


def _dimension_selection(world: WorldSource, requested: Optional[Iterable[str]], *, folders=None):
    requested = _as_list(requested)
    if folders is None:
        folders = world.dimension_choices(requested)
    if requested:
        selected, aliases = {}, {}
        ambiguous = ambiguous_dimensions(requested, folders)
        for name in requested:
            if name in ambiguous:
                # A bare alias cannot choose one of the physical dimensions by
                # iteration order. Return the evidence and mark it ambiguous.
                selected.update((folder, None) for folder in folders
                                if dimension_key(folder) == dimension_key(name))
                continue
            logical = resolve_dim(name, folders)
            physical = world.physical_dimension(logical)
            selected[physical] = None
            # An NTFS short name cannot be resolved after moving a snapshot.
            # Store just the observed mapping, never consult the source on replay.
            if (dimension_key(physical) != dimension_key(logical)
                    and dimension_key(logical)[0] == "label"):
                aliases[logical] = physical
        return list(selected), aliases
    ordered = []
    if "overworld" in folders:
        ordered.append("overworld")
    ordered.extend(name for name in folders if name != "overworld")
    return ordered, {}


def dims_of(world: WorldSource, requested: Optional[Iterable[str]]) -> List[str]:
    return _dimension_selection(world, requested)[0]


def world_summary(world: WorldSource) -> dict:
    try:
        dims = sorted(world.dims())
    except Exception:
        dims = []
    try:
        info = world.level_info()
    except Exception:
        info = {}
    version = info.get("version") or info.get("Version")
    if isinstance(version, dict):
        version = version.get("Name") or version.get("name")
    if not isinstance(version, str):
        version = None
    return {
        "name": world.name,
        "path": os.path.abspath(world.path),
        "kind": world.kind,
        "dims": dims,
        "last_played": info.get("LastPlayed"),
        "level_name": info.get("LevelName") if isinstance(info.get("LevelName"), str) else None,
        "version": version,
    }


def list_worlds(directory: str) -> List[dict]:
    directory = os.path.abspath(os.path.expanduser(directory))
    if not os.path.exists(directory):
        raise WorldError("path does not exist: %s" % directory)
    if os.path.isfile(directory) and not directory.lower().endswith(".zip"):
        raise WorldError("not a save directory or backup zip: %s" % directory)
    try:
        worlds = discover_worlds(directory)
    except (WorldError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile):
        return []
    result = [world_summary(world) for world in worlds]
    # Backups are plain .zip files next to the save folders; list them too.
    if os.path.isdir(directory):
        known = {item["path"] for item in result}
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if not (os.path.isfile(path) and name.lower().endswith(".zip")):
                continue
            if os.path.abspath(path) in known:
                continue
            try:
                result.append(world_summary(open_world(path)))
            except (WorldError, OSError, zipfile.BadZipFile, zipfile.LargeZipFile):
                continue
    return result


def scan(
    world_path: str,
    dims: Optional[Iterable[str]] = None,
    mte: Optional[str] = None,
    where: Optional[Iterable[str]] = None,
    sort: Optional[str] = None,
    top: Optional[int] = None,
    limit: Optional[int] = None,
    include_fallback: bool = False,
    fast: bool = False,
    jobs: int = 1,
    with_stats: bool = False,
    progress: Optional[Callable[[float, str, int], None]] = None,
    cancel=None,
    bounds=None,
    verify_coverage: bool = False,
) -> dict:
    if (limit is not None and limit < 0) or (top is not None and top < 0):
        raise ValueError("limit and top must be non-negative")
    if bounds is not None:
        if (not isinstance(bounds, (list, tuple)) or len(bounds) != 6
                or any(type(value) is not int for value in bounds)
                or any(bounds[i] > bounds[i + 3] for i in range(3))):
            raise ValueError("bounds must be six integers (x1,y1,z1,x2,y2,z2) in ascending order")
    world = open_world(world_path)
    requested_dims = _as_list(dims)
    folders = world.dimension_choices(requested_dims)
    ambiguous_dims = ambiguous_dimensions(requested_dims, folders)
    selected, dimension_inputs = _dimension_selection(world, requested_dims, folders=folders)
    expressions = _as_list(where)
    rules = parse_filters(expressions)
    requested = (mte or "").strip().lower()
    include_fallback = include_fallback or requested in ("gtmachine", "all", "*")
    # Retain legacy progress-only compounds as well as non-processing GT machines.
    plugins = plugin_signature()
    # A third-party matcher may use no GT markers. A proof must also
    # distinguish marker-free damaged chunks from well-formed empty ones.
    needle = (b"mID", b"mMaxProgresstime") if fast and not plugins and not verify_coverage else None
    # The top-level stats remain opt-in. Scope must always report skipped data.
    stats = ScanStats()
    report: dict = {}
    # A larger --top cannot widen an unsorted --limit. Ordered queries
    # still need the whole result set before selecting the highest values.
    bound = min((n for n in (top, limit) if n), default=None)
    cap = None if sort else bound
    snapshot = collect(
        world, selected, find_extractor, machine_filter=mte, limit=cap, needle=needle,
        jobs=jobs, filter_rules=rules, include_fallback=include_fallback, stats=stats,
        cancel=cancel, dimension_progress=progress, report=report, bounds=bounds,
        verify_coverage=verify_coverage,
    )
    entries = snapshot.entries
    if len(selected) > 1:
        order = {dim: index for index, dim in enumerate(selected)}
        entries.sort(key=lambda entry: order[entry["dim"]])
    if progress is not None and cap and len(entries) >= cap:
        progress(1.0, entries[-1]["dim"], len(entries))
    if sort:
        if not any(resolve_field(entry, sort) is not None for entry in entries):
            raise ValueError("no machine has field %r, cannot sort" % sort)

        def sort_key(entry):
            value = resolve_field(entry, sort)
            if isinstance(value, (int, float)):
                return (0, -reading(value))
            return (1, str(value))

        entries.sort(key=sort_key)
    # A serial early stop intentionally does not read the next chunk merely to
    # prove that the last matching entry was also the last in the save.
    truncated = bool(bound and (len(entries) > bound or (cap and len(entries) == cap)))
    if bound and len(entries) > bound:
        entries = entries[:bound]
    # Which pack actually named these machines, and why: a pinned profile is a
    # decision, a detected one is an inference, and neither is "null profile".
    pinned = get_active_profile()
    detected = report.get("profile")
    if pinned is not None:
        effective, source = pinned.pack, "pinned"
    elif detected:
        effective, source = detected, "detected"
    else:
        effective, source = None, "auto"
    summary = world_summary(world)
    try:
        root = world.level_root
        info = world.level_info()
        has_header = bool({"LevelName", "RandomSeed", "LastPlayed", "SpawnX", "GameType",
                           "version", "Version", "DataVersion", "Time"}.intersection(info))
        if not has_header and isinstance(root.get("FML"), dict):
            mods = root["FML"].get("ModList")
            has_header = isinstance(mods, list) and any(
                isinstance(mod, dict) and mod.get("ModId") for mod in mods)
        seed = info.get("RandomSeed")
    except (OSError, ValueError, EOFError, zipfile.BadZipFile, zlib.error):
        has_header, seed = False, None
    # Store no raw seed or path-derived identity. Copies in a directory and
    # a backup should compare, different seeds with the same name should not.
    source_id = fingerprint(["gtnh-world-v1", seed]) if type(seed) is int else None
    # Explicit nested dimension folders are supported despite being omitted by
    # discovery. Never enumerate another known dimension just to check a cap.
    missing = [dim for dim in selected if dim not in summary["dims"] and not world.region_entries(dim)]
    counters = stats.to_dict()
    folder_counts = Counter(map(dimension_key, folders))
    scope = capture_scope(
        kind="offline", profile=effective, profile_source=source, dims=selected,
        machine=mte, where=expressions, include_fallback=include_fallback, bounds=bounds,
        sort=sort, limit=limit, top=top, fast=bool(needle), truncated=truncated,
        plugins=plugins, fast_requested=bool(fast),
        position_pruned=report.get("position_pruned", False),
        identity_observed=report["identity_observed"],
        selector_exceptions=report["selector_exceptions"],
        ambiguous_dims=ambiguous_dims, unverified_world=not has_header,
        all_dimensions=not requested_dims,
        world_fingerprint=source_id,
        dimension_aliases=[folder for folder in folders if folder_counts[dimension_key(folder)] > 1],
        count=len(entries), stats=counters, selection=report["selection"], missing_dims=missing,
        ambiguous=report.get("ambiguous") or 0, ambiguous_ids=report["ambiguous_ids"],
        level_name=summary["level_name"], duplicates=report["duplicates"], invalid=report["invalid"],
    )
    if dimension_inputs:
        scope["dimension_inputs"] = dimension_inputs
    return {
        "world": summary,
        "dims": selected,
        "entries": entries,
        "stats": counters if with_stats else None,
        "scope": scope,
        "profile": effective,
        "profile_source": source,
        "profile_votes": report.get("votes") or {},
        "ambiguous": report.get("ambiguous") or 0,
    }


def entry_detail(world_path: str, dim: str, pos, *, scan_dims=None, infer_profile=True,
                 strict=False, local_preview=False) -> Optional[dict]:
    world = open_world(world_path)
    folders = world.dimension_choices([dim])
    if ambiguous_dimensions([dim], folders):
        raise ValueError("ambiguous dimension %s, specify an exact folder" % dim)
    dim = world.physical_dimension(resolve_dim(dim, folders))
    if dim not in folders and not world.region_entries(dim):
        return None
    point = tuple(int(value) for value in pos)
    if strict:
        stats = None if local_preview else ScanStats()
        matches = iter_tile_entities_at(world, dim, point, verify=stats, check_header=True)
        te = next(matches, None)
        if te is not None and next(matches, None) is not None:
            raise ValueError("duplicate position %s in %s" % (list(point), dim))
        if stats and stats.parse_errors:
            raise WorldError("could not verify position in %s: invalid or misplaced chunks" % dim)
        if stats and stats.invalid_positions:
            raise WorldError("could not verify position in %s: incomplete coordinates" % dim)
    else:
        te = read_tile_entity(world, dim, point)
    if te is None:
        return None
    entry = describe_tile_entity(world, dim, point, te, scan_dims=scan_dims, infer_profile=infer_profile)
    entry["raw"] = _squash(te)
    if local_preview:
        entry["position_scope"] = "chunk"
    return entry


def verify_position(world, dims, pos, *, raw):
    """Use one pass for uniqueness, physical placement and profile votes."""
    found, stats = [], ScanStats()
    with scan_scope():
        detecting = not raw and prepare_scan_profile(world)

        def vote(te):
            nonlocal detecting
            if detecting and type(te.get("mID")) is int:
                resolve_machine(te)
                detecting = not finish_profile_detection()

        for dim in dims:
            for te in iter_tile_entities_at(world, dim, pos, verify=stats, observe_vote=vote):
                found.append((dim, te))
                if len(found) == 2:
                    return found, stats, None
        entry = None
        if found and not raw:
            entry = _decode_tile(found[0][0], pos, found[0][1])
        return found, stats, entry


def describe_tile_entity(world, dim, pos, te, *, scan_dims=None, infer_profile=True):
    """Decode an observation read outside a full verification pass."""
    with scan_scope():
        if infer_profile and type(te.get("mID")) is int and gt_identity(te):
            infer_scan_profile(world, scan_dims or dims_of(world, None))
        return _decode_tile(dim, pos, te)


def _decode_tile(dim, pos, te):
    before = scan_report()["ambiguous"]
    # The inference walk already counted eligible blocks, including this one.
    machine, profile = resolve_machine(te, vote=False)
    report = scan_report()
    ambiguous = []
    mid = te.get("mID")
    if (not get_active_profile() and not report["profile"]
            and report["ambiguous"] > before and type(mid) is int):
        variants = {(m.class_name, m.label) for pack in machine_registry().profiles
                    if (m := pack.machine_for_id(mid)) is not None}
        if len(variants) > 1:
            ambiguous.append(mid)
    extractor = find_extractor(te, machine, profile)
    if extractor is not None:
        fields = extractor.extract_resolved(te, machine, profile)
        if fields is None:
            fields = extractor.extract(te)
        fields = preserve_machine_identity(fields, te, machine, extractor)
        label = (machine.label if machine is not None and getattr(extractor, "builtin", False)
                 else extractor.name)
    else:
        fields, label = {"raw": _squash(te)}, "unknown"
    entry = normalize_measurements({
        "dim": dim,
        "chunk": [int(pos[0]) >> 4, int(pos[2]) >> 4],
        "pos": [te.get("x"), te.get("y"), te.get("z")],
        "machine": label,
        "fields": fields,
    })
    remember_selector(entry, te, machine, extractor, profile)
    if ambiguous:
        entry.update(ambiguous_ids=ambiguous, reason="ambiguous_profile")
    return entry


def machine_catalog(pack: Optional[str] = None) -> List[dict]:
    """Every machine the installed profiles know about (for the GUI/CLI).

    A merged row retains the newest label and union of ids for browsing. The
    authoritative ID sets for each version are available under ids_by_pack.
    """
    registry = machine_registry()
    profile = registry.profile_named(pack) if pack else None
    if pack and profile is None:
        raise ValueError("unknown pack profile %r (installed: %s)" % (
            pack, ", ".join(registry.packs) or "none"))
    profiles = [profile] if profile is not None else list(reversed(registry.profiles))
    catalog = {}
    for item in profiles:
        # IDs known only from the registration table can be scanned by ID
        # and have the common tile schema, but no dedicated machine class.
        for number in item._id_names:
            mid = int(number)
            machine = item.compatibility_machine(mid)
            if machine is None:
                continue
            key = ("compatibility", mid, machine.label)
            if key not in catalog:
                catalog[key] = {
                    "class": "", "label": machine.label, "name": _catalog_display(machine.label),
                    "nameZh": "", "category": machine.category, "ids": [mid], "ids_by_pack": {},
                    "pack": item.pack, "compatibility_only": True,
                }
            catalog[key]["ids_by_pack"][item.pack] = [mid]
        for class_name, machine in item._by_class.items():
            if machine.abstract:
                continue
            if machine.factory and item._id_names:
                # One class, many machines (MTEBasicMachineWithRecipe and
                # friends): the meta id carries the identity. Profiles are
                # walked newest-first, so the first pack to name an id wins and
                # an older pack only fills the ids the newer one does not know.
                for mte_id in machine.ids:
                    registered = item._id_names.get(str(mte_id))
                    if not registered:
                        continue
                    key = "%s#%d" % (class_name, mte_id)
                    if key in catalog:
                        catalog[key]["ids_by_pack"][item.pack] = [mte_id]
                        continue
                    catalog[key] = {
                        "class": machine.class_name,
                        "label": registered,
                        "name": _catalog_display(registered),
                        "nameZh": "",
                        "category": machine.category,
                        "ids": [mte_id],
                        "ids_by_pack": {item.pack: [mte_id]},
                        "pack": item.pack,
                    }
                continue
            entry = catalog.get(class_name)
            if entry is None:
                catalog[class_name] = {
                    "class": machine.class_name,
                    "label": machine.label,
                    "name": machine.display or machine.label,
                    "nameZh": machine.display_zh or "",
                    "category": machine.category,
                    "ids": list(machine.ids),
                    "ids_by_pack": {item.pack: sorted(machine.ids)},
                    "pack": item.pack,
                }
            else:
                entry["ids_by_pack"][item.pack] = sorted(machine.ids)
                for mte_id in machine.ids:
                    if mte_id not in entry["ids"]:
                        entry["ids"].append(mte_id)
    result = list(catalog.values())
    for entry in result:
        entry["ids"].sort()
    result.sort(key=lambda entry: (entry["category"] != "multiblock", entry["name"].lower()))
    return result


def _catalog_display(registration):
    from .machines import display_from_registration
    return display_from_registration(registration) or registration


def installed_packs() -> List[str]:
    return machine_registry().packs


def _squash(te):
    from .core import nbt

    return nbt.squash(te)


def scan_metadata(result, custom=None):
    """Keep user tags at their original keys unless they collide with provenance."""
    reserved = ("profile", "profile_source", "profile_votes", "ambiguous", "dims", "scope")
    meta = dict(custom or {})
    if any(key in meta for key in reserved):
        meta["user"] = {key: meta.pop(key) for key in (*reserved, "user") if key in meta}
    meta.update({key: result[key] for key in reserved if result.get(key) is not None})
    return meta


def live_metadata(*, sample=None, dims=None, machine=None, where=None, include_fallback=False,
                  max_machines=None, entries=None, candidates=None, pid=None, world=None,
                  role=None, until=None, level_name=None):
    """Describe one sample of machines loaded by the JVM.

    Candidates are converted entries before filtering. Entries are exactly
    those included in the snapshot (the matching subset for a trigger).
    """
    pinned = get_active_profile()
    meta = {"live": True, "profile": pinned.pack if pinned else None,
            "profile_source": "pinned" if pinned else "auto"}
    if sample is None and entries is None:
        return meta
    sample = sample or {}
    machines = sample.get("machines") or []
    raw_count = sample.get("count")
    if type(raw_count) is not int or raw_count < 0:
        raw_count = len(machines)
    expressions = _as_list(where)
    conditions = _as_list(until)
    if candidates is None and machines and (entries is None or expressions or conditions):
        from .live.convert import machine_to_entry
        candidates = [machine_to_entry(row, protocol=sample.get("probeProtocol")) for row in machines]
    if candidates is None:
        candidates = entries or []
    rules = parse_filters(expressions)
    selection = selection_summary(candidates, (rule[0] for rule in rules), rules)
    # A trigger saves just the matching witnesses, but coverage of the
    # condition still describes all rows tested after --where.
    tested = entries
    if entries is None or role == "trigger":
        from .filters import filter_entries
        tested = filter_entries(candidates, rules)
    if entries is None:
        entries = tested
    until_rules = parse_filters(conditions)
    until_selection = selection_summary(tested, (rule[0] for rule in until_rules), until_rules)
    # A filtered result or trigger can hide one half of a duplicate position.
    # Preserve the evidence from the candidate set in every derived snapshot.
    from .live.convert import selects_all
    from .live.evidence import capture_identity_conflicts, position_counts
    positions = position_counts(candidates)
    invalid = positions.pop(None, 0)
    duplicates = sum(n > 1 for n in positions.values())
    # Only the server's loaded-world census can prove a dimension was
    # absent. Older recordings and empty or capped machine lists cannot.
    missing = sample.get("missingDims", [])
    valid_missing = isinstance(missing, list) and all(type(dim) is int for dim in missing)
    missing_dims = [str(dim) for dim in sorted(set(missing))] if valid_missing else []
    meta["scope"] = capture_scope(
        kind="live", profile=meta["profile"], profile_source=meta["profile_source"],
        missing_dims=missing_dims,
        dims=[str(dim) for dim in _as_list(dims)], machine=machine, where=expressions,
        include_fallback=include_fallback or selects_all(machine), count=len(entries), selection=selection,
        truncated=bool(max_machines and max(raw_count, len(machines)) >= max_machines),
        raw_count=raw_count, max_machines=max_machines, pid=pid, world=world,
        tick=sample.get("tick"), time=sample.get("time"), role=role,
        until=conditions, until_selection=until_selection,
        level_name=level_name, duplicates=duplicates, invalid=invalid,
    )
    conflicts = capture_identity_conflicts(sample, candidates, meta["profile"], machine)
    if conflicts:
        scope = meta["scope"]
        scope["identity_conflicts"] = conflicts
        scope["status"] = "partial"
        scope["reasons"].append("identity_conflict")
    if type(sample.get("elapsedMs")) is int:
        meta["scope"]["elapsed_ms"] = sample["elapsedMs"]
    failed = sample.get("failedDims", [])
    count_mismatch = ("count" in sample and
                      (type(sample["count"]) is not int or sample["count"] != len(machines)))
    if type(sample.get("probeProtocol")) is int and sample["probeProtocol"] == 21:
        meta["scope"]["probe_protocol"] = 21
        excluded = sample.get("excludedClasses")
        if (isinstance(excluded, list) and len(excluded) <= 512
                and all(isinstance(name, str) and name and name == name.strip() for name in excluded)):
            meta["scope"]["excluded_runtime_classes"] = sorted(set(excluded))
    if (failed or not isinstance(failed, list) or count_mismatch or not valid_missing
            or sample.get("dimensionConflict") or sample.get("protocolConflict")):
        scope = meta["scope"]
        scope["status"] = "partial"
        scope["reasons"].append("incomplete_sample")
        scope["failed_dims"] = sorted({d for d in failed if type(d) is int}) if isinstance(failed, list) else []
        scope["received_count"] = len(machines)
    return meta


def capture_snapshot(
    world_path: str,
    dims: Optional[Iterable[str]] = None,
    mte: Optional[str] = None,
    where: Optional[Iterable[str]] = None,
    include_fallback: bool = False,
    fast: bool = False,
    jobs: int = 1,
    meta: Optional[dict] = None,
    progress=None,
    cancel=None,
    bounds=None,
    sort=None,
    top=None,
    limit=None,
) -> Snapshot:
    result = scan(
        world_path,
        dims=dims,
        mte=mte,
        where=where,
        include_fallback=include_fallback,
        fast=fast,
        jobs=jobs,
        progress=progress,
        cancel=cancel,
        bounds=bounds,
        sort=sort,
        top=top,
        limit=limit,
    )
    snapshot = Snapshot(
        source=result["world"]["path"],
        world_name=result["world"]["name"],
        entries=result["entries"],
        meta=scan_metadata(result, meta),
    )
    return snapshot


def save_snapshot(snapshot: Snapshot, path: str, compact: bool = False) -> str:
    path = os.path.realpath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    snapshot.save(path, compact=compact)
    return path


def load_snapshot(path: str) -> dict:
    from .core.legacy import prepare_legacy

    path = os.path.expanduser(str(path))
    data = validate_snapshot(load_snapshot_file(path), str(path))
    prepare_legacy(data)
    return data


def diff_files(
    path_a: str,
    path_b: str,
    ignore: Optional[Iterable[str]] = None,
    machine: Optional[str] = None,
    allow_partial: bool = False,
    *,
    allowed: Iterable[str] = (),
) -> dict:
    if not isinstance(path_a, str) or not isinstance(path_b, str):
        raise ValueError("a and b snapshot paths are required")
    if machine is not None and not isinstance(machine, str):
        raise ValueError("machine must be a string")
    ignored = _split_ignore(ignore)
    masks = set(ignored).union(allowed)
    first = load_snapshot(path_a)
    second = load_snapshot(path_b)
    result = diff_snapshots(first, second, machine=machine, allow_partial=allow_partial,
                            preserve_legacy=False, masks=masks, ignored=ignored)
    changes = result["changes"]
    if ignored:
        changes = filter_diff_changes(changes, ignored)
    return dict(result, changes=changes)


def export_csv(entries: List[dict], path: str) -> int:
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return write_csv(path, entries)


def snapshot_summary(path: str) -> dict:
    payload = load_snapshot(path)
    snapshot = payload.get("snapshot") or {}
    entries = payload.get("entries") or []
    return {
        "path": os.path.realpath(path),
        "captured": snapshot.get("captured"),
        "source": snapshot.get("source"),
        "world": snapshot.get("world"),
        "meta": snapshot.get("meta") or {},
        "scope": assess_snapshot(payload),
        "entries": len(entries),
    }


def new_workspace() -> str:
    return tempfile.mkdtemp(prefix="gtnh-save-inspector-gui-")
