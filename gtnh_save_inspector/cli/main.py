"""Command line interface for gtnh-save-inspector."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
import zipfile
import zlib
from contextlib import suppress
from functools import wraps
from pathlib import Path

from .checks import cmd_check
from .discovery import _describe_command as _describe_command
from .discovery import cmd_config, cmd_machines, describe_cli
from .options import add_config_commands, add_offline_commands, page_options, runtime_options
from .queries import cmd_diff, cmd_scan
from .selection import _parse_field_selection, _select_fields, parse_pos, validate_options
from .protocol import (
    _check_output_paths, _error, _json_text, _write_report,
    configure_stdio, prepare_outputs,
)
from ..live.attach import probe_integer, probe_paths, session_stop_path, stop_session
from ..live.evidence import scoped_sample, valid_matches
from ..live.convert import live_candidates, multiblocks_only, probe_machine_options, selects_all
from ..live.findgame import process_alive
from ..machines import get_active_profile
from ..measurements import valid_inventory_summary
from .. import __version__
from ..core import nbt
from ..core.nbt import NbtError
from ..core.preview import selected_invalid_fields
from ..core.region import RegionError
from ..core.snapshot import Snapshot
from ..core.world import (
    WorldError,
    open_world,
    read_tile_entity,
)
from .. import config as config_module
from ..dimensions import dimension_id_of
from ..extractors import EXTRACTORS
from ..filters import filter_entries, parse_filters, resolve_field
from ..formatting import format_entry, format_table_line
from ..machines import (
    profile_for_pack,
    registry as machine_registry,
    set_active_profile,
    set_global_profile,
)
from .. import services

DEFAULT_SAVES = os.path.join(os.getcwd(), "saves")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def cmd_worlds(args) -> int:
    directory = args.dir or DEFAULT_SAVES
    payload = services.list_worlds(directory)
    if not payload:
        return _error(args, "no worlds found below %s" % directory, reason="no_worlds")
    if args.json:
        print(_json_text(args, payload))
        return 0
    for item in payload:
        print("%s  [%s]" % (item["name"], item["kind"]))
        print("  path        : %s" % item["path"])
        print("  level name  : %s" % item["level_name"])
        print("  version     : %s" % item["version"])
        print("  dimensions  : %s" % ", ".join(item["dims"]))
    return 0


def _point_query(args, *, raw):
    from ..dimensions import ambiguous_dimensions

    pos = parse_pos(args.pos)
    world = open_world(args.world)
    ambiguous = ambiguous_dimensions(args.dim or (), world.dimension_choices(args.dim))
    if ambiguous:
        return _error(args, "multiple dimension folders for %s, specify the folder name" %
                      ", ".join(ambiguous), 3, reason="ambiguous_dims")
    dims = services.dims_of(world, args.dim)
    found, verification, entry = [], None, None
    if args.strict:
        missing = [dim for dim in dims if dim not in world.dims() and not world.region_entries(dim)]
        if missing or not dims:
            return _error(args, "missing dimension(s): %s" % ", ".join(missing),
                          3, reason="missing_dims")
        found, verification, entry = services.verify_position(world, dims, pos, raw=raw)
    else:
        for dim in dims:
            item = read_tile_entity(world, dim, pos)
            if item is not None:
                found.append((dim, item))
                if not raw:
                    entry = services.describe_tile_entity(world, dim, pos, item, scan_dims=dims)
                break
    if len(found) > 1:
        if found[0][0] == found[1][0]:
            return _error(args, "duplicate position %s in %s" % (list(pos), found[0][0]),
                          3, reason="duplicate_positions")
        return _error(args, "position matches %s, specify a single --dim" %
                      ", ".join(dim for dim, _ in found), 3, reason="ambiguous_position")
    if entry and entry.get("ambiguous_ids"):
        warning = "ambiguous machine ID %s, specify --profile" % entry["ambiguous_ids"][0]
        if args.strict:
            return _error(args, warning, 3, reason="ambiguous_profile")
        if not args.json:
            print("warning: " + warning, file=sys.stderr)
    if verification and verification.parse_errors:
        return _error(args, "position coverage incomplete: %d invalid or misplaced records" %
                      verification.parse_errors, 3, reason="parse_errors")
    if verification and verification.invalid_positions:
        return _error(args, "position coverage incomplete: %d possible matches lack valid coordinates" %
                      verification.invalid_positions, 3, reason="invalid_positions")
    if not found:
        return _error(args, "no tile entity at %s in %s" % (list(pos), ", ".join(dims)),
                      reason="no_match")
    dim, item = found[0]
    if raw:
        payload = {"dim": dim, "pos": list(pos), "nbt": nbt.squash(item, max_items=args.max_items)}
    else:
        names = _parse_field_selection(args.fields)
        invalid = selected_invalid_fields(entry, names)
        if invalid:
            warning = "invalid fields unavailable: %s" % ", ".join(invalid)
            if args.strict:
                return _error(args, warning, 3, reason="invalid_fields")
            if not args.json:
                print("warning: " + warning, file=sys.stderr)
        if names and args.strict:
            missing = sorted(name for name in names if resolve_field(entry, name) is None)
            if missing:
                return _error(args, "fields not available: %s" % ", ".join(missing),
                              3, reason="missing_fields")
        payload = _select_fields(entry, names)
    if args.json:
        print(_json_text(args, payload))
    elif raw:
        print("dim=%s pos=%s" % (dim, list(pos)))
        print(_json_text(args, payload["nbt"]))
    else:
        print(format_entry(payload, world_name=world.name))
    return 0


def cmd_show(args) -> int:
    return _point_query(args, raw=False)


def cmd_dump(args) -> int:
    return _point_query(args, raw=True)


def cmd_extractors(args) -> int:
    registry = machine_registry()
    packs = [
        {
            "pack": profile.pack,
            "classes": profile.class_count,
            "ids": len(profile._machines),
            "gt_jar": profile.gt_jar,
            "generated": profile.generated,
        }
        for profile in registry.profiles
    ]
    if getattr(args, "json", False):
        print(
            _json_text(
                args,
                {
                    "extractors": [
                        {
                            "name": extractor.name,
                            "priority": extractor.priority,
                            "description": extractor.description,
                        }
                        for extractor in EXTRACTORS
                    ],
                    "profiles": packs,
                },
            )
        )
        return 0
    for extractor in EXTRACTORS:
        print("%-20s priority=%-3d %s" % (extractor.name, extractor.priority, extractor.description))
    if packs:
        print("\nmachine profiles:")
        for item in packs:
            print("  GTNH %-7s %4d classes, %4d ids  (%s)" % (
                item["pack"], item["classes"], item["ids"], item["gt_jar"]))
    else:
        print("\nno machine profiles installed; run scripts/build_gtnh_schema.py")
    return 0


class _DescribedCommands(argparse._SubParsersAction):
    def add_parser(self, name, **kwargs):
        kwargs.setdefault("description", kwargs.get("help"))
        return super().add_parser(name, **kwargs)


class _SingleValue(argparse._StoreAction):
    """Check actual option occurrences after argparse binds aliases and values."""

    def __call__(self, parser, namespace, values, option_string=None):
        if option_string:
            if self.dest in parser._seen_values:
                raise argparse.ArgumentError(self, "may only be specified once")
            parser._seen_values.add(self.dest)
        super().__call__(parser, namespace, values, option_string)


def _number_type(converter):
    """Keep Python's source-code digit separators out of CLI numbers."""
    @wraps(converter, updated=())
    def parse(text):
        if "_" in text:
            raise argparse.ArgumentTypeError("unexpected underscore in number %r" % text)
        return converter(text)

    return parse


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that emits JSON usage errors when the caller asked for JSON."""

    _number_types = {kind: _number_type(kind) for kind in (int, float)}

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)
        self.register("action", "parsers", _DescribedCommands)
        self.register("action", None, _SingleValue)
        self.register("action", "store", _SingleValue)
        for kind, parse in self._number_types.items():
            self.register("type", kind, parse)

    def parse_known_args(self, args=None, namespace=None):
        self._seen_values = set()
        return super().parse_known_args(args, namespace)

    def parse_args(self, args=None, namespace=None):
        argv = list(args) if args is not None else sys.argv[1:]
        def bind(parser):
            parser._argv = argv
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for child in action.choices.values():
                        bind(child)
        bind(self)
        return super().parse_args(argv, namespace)

    def error(self, message):
        argv = getattr(self, "_argv", sys.argv[1:])
        requested = any(t == "--report" or t.startswith("--report=") for t in argv)
        if any(flag in argv for flag in ("--json", "--jsonl")):
            # Destinations have not been checked against inputs. Never
            # replace a file using a partially parsed command line.
            error = {"error": message, "code": 2, "status": "ERROR", "exit_code": 2,
                     "reason": "argument_error", "report_written": False}
            print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
            raise SystemExit(2)
        if requested:
            message += " (no report written, ignore any existing report)"
        super().error(message)


def _wait_for_mode(out, mode, timeout, *, session=None, offset=0, pid=None):
    from ..live import follow_samples

    if not timeout:
        return None
    for sample in follow_samples(
        out, timeout_s=timeout, session=session, offset=offset,
        is_alive=(lambda: process_alive(pid)) if pid else None,
    ):
        if sample.get("mode") == mode or sample.get("status"):
            return sample
    return None


def _probe_multiblocks_only(args) -> bool:
    """Whether the probe should skip pipes/hatches inside the JVM.

    The agent's ``max`` budget counts every sampled tile entity, so a base full
    of cables and hatches would otherwise exhaust the quota long before the
    multiblock controllers were reached.  Asking the agent to do the filtering
    keeps the quota for the machines the caller actually wants.
    """
    return multiblocks_only(getattr(args, "machine", None), getattr(args, "all", False))


def _probe_output_path(pid: int, out, save=None):
    if out:
        # The JVM can have a different working directory.
        path = Path(out).expanduser().resolve()
    else:
        # Unique per invocation: a stale agent from an earlier attach must never collide
        # with this run's output file (Windows keeps the old handle open for a while).
        path = Path(tempfile.gettempdir()) / "gtnh-save-inspector" / (
            "probe-%d-%d.jsonl" % (pid, time.time_ns())
        )
    if save:
        target = Path(save).expanduser().resolve()
        for stream in (path, Path(str(path) + ".log")):
            if target == stream.resolve() or (target.exists() and stream.exists() and target.samefile(stream)):
                raise ValueError("--save must be separate from --out and the agent's .log file")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _probe_destination(args):
    from ..live.attach import stop_flag_path

    # A conflict is also a reason not to write an *error* report over a file.
    permitted = getattr(args, "_report_allowed", False)
    args._report_allowed = False
    save = getattr(args, "save", None)
    out = _probe_output_path(args.pid, getattr(args, "out", None), save)
    _check_output_paths(
        out=out, log=str(out) + ".log", save=save, history=getattr(args, "history", None),
        report=getattr(args, "report", None), stop=stop_flag_path(args.pid),
    )
    args._report_allowed = permitted
    return out


def _sampling_options(args, out, stop):
    interval = max(100, getattr(args, "interval", 500))
    options = probe_paths(out, stop) + ";interval=%d" % interval
    # The sampler starts inside the target JVM before attach_agent returns.
    # Pass its own monotonic budget as well as bounding the Python reader.
    timeout = getattr(args, "timeout", 0)
    if 0 < timeout < (1 << 63) / 1_000_000_000:
        options += ";timeoutNanos=%d" % max(1, int(timeout * 1_000_000_000))
    if args.out:
        options += ";session=" + stop.name
    machine_options, args.class_id_prefilter = probe_machine_options(args.machine, args.all, get_active_profile())
    options += machine_options
    if args.dim:
        options += ";dim=" + ",".join(str(d) for d in args.dim)
    if args.max:
        options += ";max=%d" % args.max
    if getattr(args, "samples", 0):
        options += ";samples=%d" % args.samples
    return options


def _stop_probe(pid, stop, out, *, offset=0):
    """A dead JVM cannot consume a stop request."""
    if not process_alive(pid):
        return
    if not stop_session(stop, out, timeout=0.3, offset=offset) and not process_alive(pid):
        stop.unlink(missing_ok=True)


def _probe_offset(path):
    # The agent appends JSONL. Ignore samples and terminal statuses from a
    # previous session when the caller chooses to reuse an output file.
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _dim_label_map(world_path):
    if not world_path:
        return {}, ""
    world = open_world(world_path)
    folders = list(world.dims().keys())
    labels = {}
    for folder in folders:
        dimension_id = dimension_id_of(folder)
        if dimension_id is not None:
            labels[dimension_id] = folder
    if "overworld" in folders:
        labels[0] = "overworld"
    return labels, world.name


def _live_metadata(args, world_name, sample, candidates, entries, role):
    meta = services.live_metadata(
        sample=sample, dims=args.dim, machine=args.machine,
        where=args.where if role != "history" else None, include_fallback=args.all,
        max_machines=args.max or 500, candidates=candidates, entries=entries, pid=args.pid,
        world=world_name or None, role=role,
        until=getattr(args, "until", None) if role != "history" else None,
    )
    if getattr(args, "class_id_prefilter", False) and sample.get("classIdExcluded") is False:
        meta["scope"]["class_id_prefilter"] = True
    return meta


def _save_live_snapshot(args, entries, world_name, meta):
    if not args.save:
        return
    path = Path(args.save).expanduser()
    snapshot = Snapshot(source="live:%d" % args.pid, world_name=world_name or "live",
                        entries=list(entries), meta=meta)
    snapshot.save(path)
    if not args.json and not getattr(args, "jsonl", False):
        print("live snapshot written to %s" % path, file=sys.stderr)


def _sample_rows(sample, dim_labels=None):
    from ..live import machine_to_entry

    machines = sample.get("machines")
    if not isinstance(machines, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("fields") or {}, dict)
        for item in machines
    ):
        raise ValueError("invalid probe sample: expected a list of machines")
    return [machine_to_entry(item, dim_labels=dim_labels, protocol=sample.get("probeProtocol"))
            for item in machines]


def _sample_candidates(entries, include_fallback, machine):
    return live_candidates(entries, machine, include_fallback, get_active_profile())


def _sample_entries(sample, dim_labels=None, rules=None, include_fallback=False,
                    machine=None):
    rows = _sample_rows(sample, dim_labels)
    return filter_entries(_sample_candidates(rows, include_fallback, machine), rules)


def _print_live_entries(entries, detail):
    for entry in entries:
        if detail:
            print(format_entry(entry))
            print()
        else:
            print(format_table_line(entry))


def cmd_probe_dump(args) -> int:
    from ..live import AttachError, attach_agent, clear_stop_flag, follow_samples

    rules = parse_filters(args.where)
    field_names = _parse_field_selection(args.fields)
    dim_labels, world_name = _dim_label_map(args.world)
    out = _probe_destination(args)
    offset = _probe_offset(out)
    stop = session_stop_path(args.pid)
    options = _sampling_options(args, out, stop)
    clear_stop_flag(args.pid)
    try:
        output = attach_agent(args.pid, options, java=args.java)
    except AttachError as exc:
        return _error(args, str(exc), reason="attach_failed")

    finished = False
    sample = None
    status = None
    error = None
    try:
        if output and not args.json:
            print(output, file=sys.stderr)
        # Unlike watch, a zero dump timeout means no waiting.
        if args.timeout:
            for item in follow_samples(
                out, timeout_s=args.timeout, offset=offset, session=stop.name,
                is_alive=lambda: process_alive(args.pid),
            ):
                if item.get("status") == "stopped" and item.get("timedOut") is True:
                    finished = True
                    break
                status = item.get("status")
                if status == "incomplete_sample":
                    break
                if status in ("stopped", "done"):
                    finished = True
                    break
                if status == "error":
                    error = item.get("message") or "probe error"
                    break
                if "machines" in item:
                    sample = item
                    if sample["machines"]:
                        break
    except ProcessLookupError:
        finished = True
        status = "process_exit"
    finally:
        if not finished:
            _stop_probe(args.pid, stop, out, offset=offset)

    if error:
        return _error(args, error, reason="agent_error")
    if status == "incomplete_sample":
        return _error(args, "probe returned an incomplete sample", 3, reason=status)
    empty_reason = {"stopped": "stopped_or_superseded", "no-server": "no_server",
                    "process_exit": "process_exit"}.get(status, "no_target" if sample else "timeout")
    empty_message = "no machines returned within %.2gs (probe file: %s)" % (args.timeout, out)
    if sample is None:
        return _error(args, empty_message, 1, reason=empty_reason)
    sample = scoped_sample(sample, args.dim)
    candidates = _sample_entries(sample, dim_labels, include_fallback=args.all, machine=args.machine)
    entries = filter_entries(candidates, rules)
    meta = _live_metadata(args, world_name, sample, candidates, entries, "dump")
    if entries:
        reason = "sample_received"
        _save_live_snapshot(args, entries, world_name, meta)
    elif sample["machines"]:
        reason = "filtered_out"
        empty_message = ("machines returned but all were filtered out "
                         "(use --all to include fallback machines; check --where)")
    else:
        reason = empty_reason
    scope = meta["scope"]
    incomplete = "incomplete_sample" in scope["reasons"]
    if incomplete:
        reason = "incomplete_sample"
        empty_message = "probe did not read the entire sample"
    elif "identity_conflict" in scope["reasons"]:
        incomplete = True
        reason = "identity_conflict"
        empty_message = "conflicting live machine IDs; check the selected --profile"
    elif "invalid_fields" in scope["reasons"]:
        incomplete = True
        reason = "invalid_fields"
        empty_message = "probe could not read fields: " + ", ".join(scope["invalid_fields"])
    elif scope["missing_dims"] and set(scope["dims"]) != set(scope["missing_dims"]):
        # Keep the established no_target exit for a wholly unloaded request.
        # A mixed result must not look like a complete multi-world capture.
        incomplete = True
        reason = "missing_dims"
        empty_message = "dimensions not loaded: " + ", ".join(scope["missing_dims"])
    code = 3 if incomplete else (0 if entries else 1)
    if args.report:
        _write_report(args, {
            "status": "INCONCLUSIVE" if incomplete else ("PASS" if entries else "FAIL"), "exit_code": code,
            "reason": reason,
            "source": "live:%d" % args.pid, "session": stop.name, "scope": meta["scope"],
            "expectations": {"timeout": args.timeout, "max_machines": args.max or 500},
            "observations": {"count": len(entries), "tick": sample.get("tick"),
                             "time": sample.get("time"), "raw_count": len(sample["machines"])},
            "evidence": ({"snapshot": str(Path(args.save).expanduser().resolve())}
                         if entries and args.save else {}),
        })
    if not entries:
        return _error(args, empty_message, code, reason=reason)
    if field_names:
        entries = [_select_fields(entry, field_names) for entry in entries]
    if args.json:
        print(_json_text(args, entries))
    else:
        print("live sample from pid %d (%d machine(s))" % (args.pid, len(entries)))
        _print_live_entries(entries, args.detail)
    if incomplete:
        return _error(args, empty_message, code, reason=reason)
    return 0


def _watch_frame(sample, scope, entries, matched, until_rules, changes):
    from .watch import evidence

    frame = {"tick": sample.get("tick")}
    # Legacy recordings without time or count retain their original two-key shape.
    if ("time" in sample or "count" in sample or until_rules
            or sample.get("failedDims") or sample.get("missingDims")):
        frame.update(time=sample.get("time"), scope=scope)
    if changes is not None:
        frame["changes"] = changes
    else:
        frame["machines"] = entries
    if until_rules:
        frame.update(matched=bool(matched), matches=evidence(matched, until_rules))
    return frame


def _watch_history(args, stream, result, world_name, sample, rows, entries):
    meta = _live_metadata(args, world_name, sample, rows, rows, "history")
    result.annotate_scope(meta["scope"])
    stream.append({
        "session": result.session, "sample": result.samples, "source": "live:%d" % args.pid,
        "tick": sample.get("tick"), "time": sample.get("time"), "scope": meta["scope"],
        "selection": {"where": args.where or [], "until": args.until or [],
                      "count": len(entries), "match_count": result.match_count},
        "machines": rows,
    })


def cmd_probe_watch(args) -> int:
    from .watch import WatchOutput, WatchResult, change_fields
    from ..live import AttachError, attach_agent, clear_stop_flag, follow_samples
    from ..live.changes import diff_entries, filter_changes, format_changes

    until_rules = parse_filters(args.until)
    rules = parse_filters(args.where)
    field_names = _parse_field_selection(args.fields)
    dim_labels, world_name = _dim_label_map(args.world)
    out = _probe_destination(args)
    offset = _probe_offset(out)
    stop = session_stop_path(args.pid)
    options = _sampling_options(args, out, stop)
    result = WatchResult(args, stop.name)
    previous = []
    previous_partial = False
    finished = False
    text_mode = not (args.json or args.jsonl)
    end = "timeout"
    message = None

    def stop_at_deadline():
        # The reader freezes its byte boundary before requesting a stop, so
        # the resulting terminal record cannot masquerade as an external stop.
        # Keep the sampler bounded even while a snapshot write is blocked.
        nonlocal finished
        _stop_probe(args.pid, stop, out, offset=offset)
        finished = True

    with WatchOutput(args) as stream:
        clear_stop_flag(args.pid)
        try:
            attach_agent(args.pid, options, java=args.java)
        except AttachError as exc:
            return result.finish("attach_failed", str(exc))
        try:
            if text_mode:
                print("watching pid %d (output: %s) - Ctrl+C to stop" % (args.pid, out),
                      file=sys.stderr)
            for sample in follow_samples(
                out, max_machine_samples=args.samples, timeout_s=args.timeout,
                offset=offset, session=stop.name, is_alive=lambda: process_alive(args.pid),
                on_deadline=stop_at_deadline,
            ):
                status = sample.get("status")
                if status:
                    if status == "stopped" and sample.get("timedOut") is True:
                        # Preserve the last meaningful status (e.g. no-server).
                        finished = True
                        end = "timeout"
                        break
                    result.note_status(status)
                    if status == "no-server":
                        # A server reload can reuse coordinates in a new world.
                        previous = []
                        previous_partial = True
                    if text_mode:
                        print("[probe] %s" % status, file=sys.stderr)
                    if status in ("stopped", "done"):
                        finished = True
                        end = "stopped_or_superseded" if status == "stopped" else "agent_done"
                        break
                    if status == "error":
                        end = "agent_error"
                        message = sample.get("message") or "probe error"
                        break
                    continue
                if "machines" not in sample:
                    continue
                sample = scoped_sample(sample, args.dim)
                rows = _sample_rows(sample, dim_labels)
                candidates = _sample_candidates(rows, args.all, args.machine)
                entries = filter_entries(candidates, rules)
                matched = valid_matches(candidates, filter_entries(entries, until_rules)) if until_rules else []
                meta = _live_metadata(args, world_name, sample, candidates, entries, "watch")
                # The window stays incomplete after a disconnect, but later
                # healthy frames still provide valid per-machine changes.
                incomplete_frame = "incomplete_sample" in meta["scope"]["reasons"]
                partial_frame = meta["scope"]["status"] != "complete"
                result.observe(meta["scope"], entries, matched, until_rules)
                if args.history:
                    _watch_history(args, stream, result, world_name, sample, rows, entries)
                    if args.report and "history" not in result.evidence:
                        result.evidence["history"] = str(Path(args.history).expanduser().resolve())
                if args.save:
                    saved_meta = (_live_metadata(args, world_name, sample, candidates,
                                                 matched, "trigger") if matched else meta)
                    result.annotate_scope(saved_meta["scope"])
                    _save_live_snapshot(args, matched or entries, world_name, saved_meta)
                    if args.report and "snapshot" not in result.evidence:
                        result.evidence["snapshot"] = str(Path(args.save).expanduser().resolve())

                display_scope = meta["scope"]
                if field_names:
                    if not text_mode:
                        display_scope = services.project_scope(
                            display_scope, fields=field_names, entries=entries,
                        )
                    select = change_fields if args.changes else _select_fields
                    entries = [select(entry, field_names) for entry in entries]
                changes = None
                if args.changes:
                    # A failed dimension is not a removal. Compare the
                    # next good frame against the last reliable baseline.
                    if incomplete_frame:
                        changes = []
                    else:
                        observed = valid_matches(candidates, entries) if partial_frame else entries
                        changes = filter_changes(diff_entries(previous, observed,
                                                              common_only=partial_frame or previous_partial),
                                                 min_delta=args.min_delta, fields=field_names)
                        previous = observed
                        previous_partial = partial_frame
                if not text_mode:
                    stream.emit(_watch_frame(sample, display_scope, entries, matched,
                                             until_rules, changes))
                elif changes is None:
                    print("tick=%s  machines=%d" % (sample.get("tick"), len(entries)))
                    _print_live_entries(entries, args.detail)
                elif changes:
                    print("tick=%s  changes=%d" % (sample.get("tick"), len(changes)))
                    for line in format_changes(changes):
                        print(line)
                if matched:
                    end = "matched"
                    if text_mode:
                        print("[probe] --until condition met (%d machine(s))" % len(matched),
                              file=sys.stderr)
                        if changes is not None and not changes:
                            print("tick=%s  matches=%d" % (sample.get("tick"), len(matched)))
                            _print_live_entries(matched, args.detail)
                    break
                if args.samples and result.samples >= args.samples:
                    end = "samples_exhausted"
                    break
        except ProcessLookupError:
            finished = True
            end = "process_exit"
        except KeyboardInterrupt:
            end = "interrupted"
            if text_mode:
                print("\nstopping...", file=sys.stderr)
        finally:
            if not finished:
                _stop_probe(args.pid, stop, out, offset=offset)
    return result.finish(end, message)


def _inspect_probe(args, mode, parameters=""):
    from ..live import AttachError, attach_agent, clear_stop_flag

    out = _probe_destination(args)
    offset = _probe_offset(out)
    stop = session_stop_path(args.pid)
    options = probe_paths(out, stop) + ";mode=" + mode + parameters
    if getattr(args, "out", None):
        options += ";session=" + stop.name
    clear_stop_flag(args.pid)
    try:
        attach_agent(args.pid, options, java=args.java)
    except AttachError as exc:
        return None, _error(args, str(exc), reason="attach_failed")
    summary = None
    finished = False
    try:
        summary = _wait_for_mode(out, mode, args.timeout, session=stop.name,
                                 offset=offset, pid=args.pid)
        finished = summary is not None and summary.get("status") in ("done", "stopped")
    except ProcessLookupError:
        finished = True
        return None, _error(args, "game process exited", 1, reason="process_exit")
    finally:
        if not finished:
            _stop_probe(args.pid, stop, out, offset=offset)
    if summary is None:
        label = {"te": "tile entity information", "chunk": "chunk information",
                 "worlds": "world summary"}[mode]
        return None, _error(
            args, "no %s returned within %.2gs" % (label, args.timeout), 1, reason="timeout",
        )
    status = summary.get("status")
    if status == "incomplete_sample":
        return None, _error(args, "probe returned an incomplete sample", 3, reason=status)
    if status == "no-server":
        return None, _error(
            args, "game is on the title screen (no server); load a world first", 1, reason="no_server",
        )
    if status:
        reason = "stopped_or_superseded" if status == "stopped" else "agent_error"
        message = summary.get("message") or "probe stopped before returning a result"
        return None, _error(args, message, 1, reason=reason)
    if mode == "worlds" and any(w.get("incomplete") for w in summary.get("worlds", [])):
        if args.json:
            print(_json_text(args, summary))
        return None, _error(args, "could not read all loaded dimensions", 3, reason="incomplete_sample")
    inventory = summary.get("inventory")
    if mode == "te" and inventory is not None and not valid_inventory_summary(inventory):
        if args.json:
            print(_json_text(args, summary))
        return None, _error(args, "could not read all inventory counts", 3, reason="invalid_fields")
    if args.json:
        print(_json_text(args, summary))
        return None, 0
    return summary, 0


def cmd_probe_worlds(args) -> int:
    summary, code = _inspect_probe(args, "worlds")
    if summary is None:
        return code
    worlds = sorted(summary.get("worlds") or [], key=lambda item: item.get("dim", 0))
    print("%-8s %-8s %-8s %s" % ("dim", "TEs", "GT TEs", "top machine types"))
    for world in worlds:
        classes = world.get("classes") or {}
        top = sorted(classes.items(), key=lambda item: -item[1])[:6]
        top_text = ", ".join("%s x%d" % (name, count) for name, count in top)
        print("%-8s %-8d %-8d %s" % (world.get("dim"), world.get("tes"), world.get("gtTes"), top_text))
    return 0


def cmd_probe_chunk(args) -> int:
    options = ";dim=%d;x=%d;z=%d" % (args.dim, args.x, args.z)
    summary, code = _inspect_probe(args, "chunk", options)
    if summary is None:
        return code
    print(
        "dim=%s block=(%s,%s) chunk=(%s,%s) isModified=%s hasEntities=%s tileEntities=%s"
        % (
            summary.get("dim"),
            summary.get("blockX"),
            summary.get("blockZ"),
            summary.get("chunkX"),
            summary.get("chunkZ"),
            summary.get("isModified"),
            summary.get("hasEntities"),
            summary.get("tileEntities"),
        )
    )
    return 0


def cmd_probe_te(args) -> int:
    try:
        positions = [probe_integer(part.strip(), "--pos") for part in args.pos.split(",")]
    except ValueError:
        positions = []
    if len(positions) != 3:
        return _error(args, "--pos must be x,y,z", reason="invalid_position")
    pos = ",".join(str(value) for value in positions)
    options = ";dim=%d;pos=%s" % (args.dim, pos)
    summary, code = _inspect_probe(args, "te", options)
    if summary is None:
        return code
    print(
        "dim=%s pos=(%s,%s,%s) te=%s mte=%s chunkModified=%s"
        % (
            summary.get("dim"),
            summary.get("x"),
            summary.get("y"),
            summary.get("z"),
            summary.get("teClass"),
            summary.get("mteClass"),
            summary.get("chunkModified"),
        )
    )
    inventory = summary.get("inventory")
    if isinstance(inventory, dict):
        print(
            "inventory: slots=%s used=%s items=%s"
            % (inventory.get("slots"), inventory.get("slotsUsed"), inventory.get("itemCount"))
        )
        for item in (inventory.get("items") or [])[:8]:
            print("  %-32s x%s" % (item.get("name"), item.get("count")))
    for key in sorted((summary.get("fields") or {})):
        print("  %-28s %s" % (key, (summary.get("fields") or {})[key]))
    return 0


def cmd_probe_find(args) -> int:
    from ..live.findgame import find_games

    games = find_games()
    if getattr(args, "json", False):
        print(_json_text(args, {"found": bool(games), "games": games}))
        return 0 if games else 1
    if not games:
        print("no running GTNH game process found", file=sys.stderr)
        return 1
    for game in games:
        print(
            "pid=%d mem=%dMB java=%s instance=%s"
            % (game["pid"], game["memoryMB"], game["java"], game["instance"])
        )
    return 0


def cmd_gui(args) -> int:
    from ..gui.server import GuiServer, run_browser, run_native

    options = dict(host=args.host, port=args.port, profile_override=args._explicit_profile)
    if getattr(args, "_gui_workspace", None):
        options["workspace"] = args._gui_workspace
    if args.host in ("0.0.0.0", "::"):
        print(
            "warning: GUI is bound to %s and is reachable from other machines; "
            "the token is required for API access" % args.host,
            file=sys.stderr,
        )
    elif args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: GUI is bound to %s; only use this on a trusted network" % args.host,
            file=sys.stderr,
        )
    try:
        server = GuiServer(**options)
    except (OSError, OverflowError, ValueError) as exc:
        print("error: cannot start GUI server: %s" % exc, file=sys.stderr)
        return 2
    if args.browser:
        run_browser(server, open_browser=not args.no_open)
        return 0
    if run_native(server):
        return 0
    print(
        "pywebview is unavailable; falling back to the browser "
        "(install with: pip install '.[gui]')",
        file=sys.stderr,
    )
    if getattr(server, "_closed", False):
        try:
            server = GuiServer(**options)
        except (OSError, OverflowError, ValueError) as exc:
            print("error: cannot start GUI server: %s" % exc, file=sys.stderr)
            return 2
    run_browser(server, open_browser=not args.no_open)
    return 0


def cmd_capabilities(args) -> int:
    return describe_cli(args, build_parser())


def cmd_probe_stop(args) -> int:
    from ..live import request_stop

    path = request_stop(args.pid)
    if args.json:
        print(_json_text(args, {"pid": args.pid, "requested": True, "path": str(path)}))
    else:
        print("stop requested for pid %d (%s)" % (args.pid, path))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(
        prog="gtnh-inspect",
        description="Read-only inspector for GTNH (1.7.10) world saves and machines.",
    )
    parser.add_argument("--version", action="version", version="gtnh-save-inspector " + __version__)
    parser.add_argument(
        "--plugin",
        action="append",
        default=[],
        help="load an extractor plugin (.py); repeatable; must precede the subcommand",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    worlds = subparsers.add_parser("worlds", help="list world saves below a path")
    worlds.add_argument("--dir", help="saves folder, world folder or instance (default: config/./saves)")
    worlds.add_argument("--json", action="store_true")
    worlds.set_defaults(func=cmd_worlds)

    show = subparsers.add_parser("show", help="show one machine at a block position")
    show.add_argument("--world", help="world save directory or backup .zip")
    show.add_argument("--dim", action="append", help="dimension name (repeatable, default: all)")
    show.add_argument("--pos", required=True, help="block position x,y,z")
    show.add_argument("--strict", action="store_true",
                      help="check all selected chunks for a unique position and require available fields")
    show.add_argument("--json", action="store_true")
    show.add_argument("--fields", help="comma separated field names to display")
    show.add_argument("--profile", help="pin a pack profile, e.g. 2.9.0 (default: auto)")
    show.set_defaults(func=cmd_show)

    add_offline_commands(subparsers, cmd_scan, cmd_diff, cmd_check)

    dump = subparsers.add_parser("dump", help="dump the raw NBT of one tile entity")
    dump.add_argument("--world")
    dump.add_argument("--dim", action="append")
    dump.add_argument("--pos", required=True)
    dump.add_argument("--strict", action="store_true",
                      help="check all selected chunks for a unique position")
    dump.add_argument("--json", action="store_true")
    dump.add_argument("--max-items", type=int, default=64, help="truncate long arrays to this many entries")
    dump.add_argument("--profile", help="pin a pack profile, e.g. 2.9.0 (default: auto)")
    dump.set_defaults(func=cmd_dump)

    add_config_commands(subparsers, cmd_config)

    gui = subparsers.add_parser("gui", help="open the local web GUI (browser or pywebview)")
    gui.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    gui.add_argument("--port", type=int, default=0, help="port (default: random free port)")
    gui.add_argument("--browser", action="store_true", help="force the browser window")
    gui.add_argument("--no-open", action="store_true", help="do not open a browser automatically")
    gui.add_argument("--profile", help="pin a pack profile, e.g. 2.9.0 (default: auto)")
    gui.set_defaults(func=cmd_gui)

    capabilities = subparsers.add_parser(
        "capabilities", help="machine-readable command/option/exit-code description"
    )
    capabilities.add_argument("--json", action="store_true")
    capabilities.add_argument("--command", dest="describe", help="only describe this command, e.g. 'probe watch'")
    capabilities.set_defaults(func=cmd_capabilities)

    extractors = subparsers.add_parser("extractors", help="list available machine extractors")
    extractors.add_argument("--json", action="store_true")
    extractors.set_defaults(func=cmd_extractors)

    machines = subparsers.add_parser(
        "machines", help="list every machine in the installed pack profiles")
    machines.add_argument("--profile", help="pack version, e.g. 2.9.0 (default: all)")
    machines.add_argument("--category", choices=["multiblock", "machine", "hatch", "pipe",
                                                "storage", "other"],
                          help="only this category")
    machines.add_argument("--query", help="substring or meta id")
    machines.add_argument("--schema", action="store_true", help="show per-pack field definitions for --query")
    machines.add_argument("--field", action="append", help="limit --schema to these names (comma-separated, repeatable)")
    page_options(machines)
    machines.add_argument("--json", action="store_true")
    machines.set_defaults(func=cmd_machines)

    probe = subparsers.add_parser("probe", help="live inspection of a running game JVM")
    probe_sub = probe.add_subparsers(dest="probe_command", required=True)

    def add_probe_common(subparser):
        subparser.add_argument("--pid", type=str,
                               help="JVM process id or 'auto' for one unique candidate (default: config pid)")
        subparser.add_argument("--java", help="path to a JDK 11+ java executable")

    probe_dump = probe_sub.add_parser("dump", help="attach and print one live sample")
    add_probe_common(probe_dump)
    machine_help = ("select IDs, names, classes or categories (multiblock, machine, hatch, pipe, "
                    "storage, other), comma-separated. Use all or * for every category")
    probe_dump.add_argument("--machine", help=machine_help)
    probe_dump.add_argument("--world", help="offline save for dimension name mapping")
    probe_dump.add_argument("--save", help="write the sample as a snapshot JSON")
    probe_dump.add_argument("--report", help="write the final result and sampling scope as JSON")
    probe_dump.add_argument("--out", help="append raw agent records to this JSONL file")
    probe_dump.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for a sample")
    probe_dump.add_argument("--dim", action="append", type=int, help="only sample these dimension ids (repeatable)")
    probe_dump.add_argument("--max", type=int, default=500, help="machine cap (0 = default of 500)")
    probe_dump.add_argument("--json", action="store_true")
    probe_dump.add_argument("--detail", action="store_true")
    probe_dump.add_argument("--where", action="append", help="field filter, e.g. progress>0 (repeatable, AND)")
    probe_dump.add_argument("--fields", help="comma separated field names to display")
    probe_dump.add_argument("--profile", help="pin a pack profile, e.g. 2.9.0")
    probe_dump.add_argument("--all", action="store_true",
                            help="include fallback GTMachine entries (hatches/buses)")
    probe_dump.set_defaults(func=cmd_probe_dump)

    probe_watch = probe_sub.add_parser("watch", help="attach and stream live samples")
    add_probe_common(probe_watch)
    probe_watch.add_argument("--machine", help=machine_help)
    probe_watch.add_argument("--world", help="offline save for dimension name mapping")
    probe_watch.add_argument("--save", help="replace one snapshot with the latest selection or trigger")
    probe_watch.add_argument("--history", help="append complete samples to a separate JSONL file")
    probe_watch.add_argument("--report", help="write the final test result and evidence as JSON")
    probe_watch.add_argument("--changes", action="store_true", help="show changes between samples")
    probe_watch.add_argument("--interval", type=int, default=1000, help="sample interval in ms (minimum 100)")
    probe_watch.add_argument("--out", help="append raw agent records to this JSONL file")
    probe_watch.add_argument("--samples", type=int, default=0, help="stop after N samples (0 = no count limit)")
    probe_watch.add_argument("--timeout", type=float, default=60.0,
                             help="stop after N seconds (default: 60, 0 = unlimited)")
    probe_watch.add_argument("--dim", action="append", type=int, help="only sample these dimension ids (repeatable)")
    probe_watch.add_argument("--max", type=int, default=500, help="machine cap (0 = default of 500)")
    watch_output = probe_watch.add_mutually_exclusive_group()
    watch_output.add_argument("--json", action="store_true",
                              help="one object for a single sample, an array for multiple samples")
    watch_output.add_argument("--jsonl", action="store_true",
                              help="stream one compact JSON object per sample")
    probe_watch.add_argument("--detail", action="store_true")
    probe_watch.add_argument("--where", action="append", help="field filter, e.g. progress>0 (repeatable, AND)")
    probe_watch.add_argument("--fields", help="comma separated field names to display")
    probe_watch.add_argument("--profile", help="pin a pack profile, e.g. 2.9.0")
    probe_watch.add_argument("--all", action="store_true",
                             help="include fallback GTMachine entries (hatches/buses)")
    probe_watch.add_argument("--min-delta", type=int, default=0,
                             help="with --changes: only show numeric deltas >= this")
    probe_watch.add_argument("--until", action="append",
                             help="stop when one machine matches all filters (repeatable)")
    probe_watch.add_argument("--require-match", action="store_true",
                             help="test --until (0 match, 1 no match, 2 error, 3 inconclusive)")
    probe_watch.set_defaults(func=cmd_probe_watch)

    probe_chunk = probe_sub.add_parser("chunk", help="inspect a loaded chunk (isModified, TE count)")
    add_probe_common(probe_chunk)
    probe_chunk.add_argument("--dim", type=int, required=True, help="dimension id")
    probe_chunk.add_argument("--x", type=int, required=True, help="block x")
    probe_chunk.add_argument("--z", type=int, required=True, help="block z")
    probe_chunk.add_argument("--timeout", type=float, default=15.0)
    probe_chunk.add_argument("--json", action="store_true")
    probe_chunk.set_defaults(func=cmd_probe_chunk)

    probe_te = probe_sub.add_parser("te", help="inspect one tile entity (classes, fields, inventory)")
    add_probe_common(probe_te)
    probe_te.add_argument("--dim", type=int, required=True, help="dimension id")
    probe_te.add_argument("--pos", required=True, help="block position x,y,z")
    probe_te.add_argument("--timeout", type=float, default=15.0)
    probe_te.add_argument("--json", action="store_true")
    probe_te.set_defaults(func=cmd_probe_te)

    probe_worlds = probe_sub.add_parser("worlds", help="list loaded worlds and machine counts")
    add_probe_common(probe_worlds)
    probe_worlds.add_argument("--out", help="append raw agent records to this JSONL file")
    probe_worlds.add_argument("--timeout", type=float, default=20.0, help="seconds to wait for the summary")
    probe_worlds.add_argument("--json", action="store_true")
    probe_worlds.set_defaults(func=cmd_probe_worlds)

    probe_find = probe_sub.add_parser("find", help="find the running GTNH game JVM")
    probe_find.add_argument("--json", action="store_true")
    probe_find.set_defaults(func=cmd_probe_find)

    probe_stop = probe_sub.add_parser("stop", help="ask a running probe to stop")
    add_probe_common(probe_stop)
    probe_stop.add_argument("--json", action="store_true")
    probe_stop.set_defaults(func=cmd_probe_stop)

    runtime_options(parser, root=True)
    return parser


def _validate_probe_options(args):
    if getattr(args, "machine", None) is not None:
        args.machine = args.machine.strip()
        if not any(token.strip() for token in args.machine.split(",")):
            raise ValueError("--machine requires at least one machine")
        if selects_all(args.machine):
            args.all = True
    if getattr(args, "require_match", False) and not getattr(args, "until", None):
        raise ValueError("--require-match requires --until")
    if getattr(args, "until", None):
        try:
            parse_filters(args.until)
        except ValueError as exc:
            raise ValueError(str(exc).replace("--where", "--until", 1)) from exc
    timeout = getattr(args, "timeout", 0)
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("--timeout must be a finite, non-negative number")
    for name in ("max", "samples"):
        if hasattr(args, name):
            probe_integer(getattr(args, name), "--" + name, minimum=0)
    if hasattr(args, "interval"):
        probe_integer(args.interval, "--interval", minimum=0, maximum=(1 << 63) - 1)
    if hasattr(args, "min_delta"):
        probe_integer(args.min_delta, "--min-delta", minimum=0, maximum=None)
    for name in ("dim", "x", "z"):
        value = getattr(args, name, None)
        if value is not None:
            for number in (value if isinstance(value, list) else [value]):
                probe_integer(number, "--" + name)


def _stop_shutdown_retry(stream, original, native):
    # Python retries a failed buffered write on shutdown and exits with 120.
    # Only close a native stream, never a caller's redirected file or buffer.
    if native and stream is not None and stream is original:
        with suppress(OSError, ValueError):
            stream.close()


def main(argv=None) -> int:
    if argv is None:
        configure_stdio()
    parser = build_parser()
    # argparse treats a negative x coordinate in "-1,64,0" as an option.
    tokens = list(argv) if argv is not None else sys.argv[1:]
    for index in range(len(tokens) - 2, -1, -1):
        value = tokens[index + 1]
        if tokens[index] in ("--pos", "--box") and value.startswith("-") and "," in value:
            tokens[index:index + 2] = [tokens[index] + "=" + value]
    native = argv is None
    try:
        args = parser.parse_args(tokens)
    except OSError:
        # A JSON usage diagnostic can hit a closed stderr before args exist.
        _stop_shutdown_retry(sys.stderr, sys.__stderr__, native)
        return 2
    try:
        code = _run_command(args)
    except (OSError, ValueError) as exc:
        # _run_command handles execution errors. Its own diagnostic can
        # also fail if the caller has already closed the stderr pipe.
        if not getattr(args, "_error_emitted", False):
            raise
        _stop_shutdown_retry(sys.stderr, sys.__stderr__, native)
        code = _error(args, str(exc), emit=False)
    try:
        try:
            if sys.stdout is not None:
                sys.stdout.flush()
        except (OSError, ValueError) as exc:
            _stop_shutdown_retry(sys.stdout, sys.__stdout__, native)
            code = _error(args, str(exc), emit=not getattr(args, "_error_emitted", False))
        log = getattr(args, "_plugin_log", None)
        if log and log.tell() and not getattr(args, "_error_emitted", False):
            print(json.dumps({"warning": "plugin output", "text": log.getvalue()}), file=sys.stderr)
        if sys.stderr is not None and not getattr(sys.stderr, "closed", False):
            sys.stderr.flush()
    except (OSError, ValueError) as exc:
        _stop_shutdown_retry(sys.stderr, sys.__stderr__, native)
        return _error(args, str(exc), emit=False)
    return code


def _run_command(args):
    from ..extractors import EXTRACTORS
    initial_extractors = EXTRACTORS.copy()
    try:
        from ..extractors.plugins import PluginError, PluginLog, load_config_plugins

        explicit_profile = getattr(args, "profile", None)
        args._explicit_profile = "auto" if (explicit_profile or "").lower() == "auto" else explicit_profile
        defaults = ("world", "snapshot", "dir", "profile", "pid", "java")
        explicit = {name for name in defaults if getattr(args, name, None) is not None}
        if not args.no_config and getattr(args, "snapshot", None) is None and args.command != "gui":
            config_module.apply_defaults(args)
        args.option_sources = {
            name: "cli" if name in explicit else "config"
            for name in defaults if getattr(args, name, None) is not None
        }
        if (getattr(args, "profile", None) or "").lower() == "auto":
            args.profile = None
        prepare_outputs(args)
        validate_options(args)
        if getattr(args, "json", False) or getattr(args, "jsonl", False):
            args._plugin_log = PluginLog()
        load_config_plugins(getattr(args, "plugin", None), log=getattr(args, "_plugin_log", None))
        set_active_profile(None)
        set_global_profile(None)
        requested_profile = getattr(args, "profile", None)
        if requested_profile:
            profile = profile_for_pack(requested_profile)
            if profile is None:
                return _error(
                    args,
                    "unknown pack profile %r (installed: %s)" % (
                        requested_profile, ", ".join(machine_registry().packs) or "none"),
                )
            set_active_profile(profile)
            if args.command != "gui" or explicit_profile:
                set_global_profile(profile)
        if (args.command in ("show", "scan", "check", "dump")
                and not getattr(args, "snapshot", None) and not getattr(args, "world", None)):
            return _error(
                args, "no world; pass --world or run 'gtnh-inspect config set world PATH'"
            )
        if args.command == "probe" and args.probe_command != "find":
            _validate_probe_options(args)
            pid = getattr(args, "pid", None)
            if pid is not None:
                if isinstance(pid, str) and pid.lower() == "auto":
                    from ..live.findgame import AmbiguousGameError, find_game_pid

                    try:
                        found = find_game_pid(force=True)
                    except AmbiguousGameError as exc:
                        return _error(args, str(exc), reason="ambiguous_pid", candidate_pids=exc.pids)
                    if not found:
                        return _error(
                            args,
                            "no running GTNH game found; run 'gtnh-inspect probe find'",
                            reason="no_game",
                        )
                    args.pid = int(found["pid"])
                    if not (getattr(args, "json", False) or getattr(args, "jsonl", False)):
                        print("using pid %d (%s)" % (args.pid, found.get("instance") or "GTNH"),
                              file=sys.stderr)
                else:
                    args.pid = probe_integer(pid, "--pid", minimum=1)
            if getattr(args, "pid", None) is None:
                return _error(
                    args,
                    "no pid; pass --pid, --pid auto, or 'gtnh-inspect config set pid N'",
                )
        if args.command == "gui" and args.no_config:
            name = "GTNH_INSPECTOR_CONFIG"
            old_path = os.environ.get(name)
            # Temporary preferences must never own a user's manual exports.
            args._gui_workspace = str(config_module.workspace_path())
            with tempfile.TemporaryDirectory(prefix="gtnh-settings-") as directory:
                try:
                    os.environ[name] = os.path.join(directory, "config.json")
                    return args.func(args)
                finally:
                    if old_path is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = old_path
        return args.func(args)
    except PluginError as exc:
        return _error(args, "plugin error: %s" % exc, reason="plugin_error")
    except (WorldError, RegionError, NbtError, OSError, ValueError,
            zipfile.BadZipFile, zlib.error, EOFError) as exc:
        return _error(args, str(exc))
    except Exception as exc:
        if not (getattr(args, "json", False) or getattr(args, "jsonl", False)):
            raise
        return _error(args, "%s: %s" % (type(exc).__name__, exc), reason="execution_error")
    finally:
        EXTRACTORS[:] = initial_extractors


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
