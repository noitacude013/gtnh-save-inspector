"""Scan and diff result presentation. Saved evidence is independent of display paging."""

from __future__ import annotations

import json
import sys
from dataclasses import replace

from .. import services
from ..core.scope import missing_fields, selection_summary
from ..core.snapshot import Snapshot
from ..field_catalog import unverified_fields
from ..formatting import format_entry, format_table_line
from .checks import compare_changes
from .protocol import EXIT_CODES, _json_text, _write_report, scan_destinations
from .selection import (
    _parse_field_selection, _select_fields, absolute, field_names, group_rows,
    page_of, print_groups, print_rows, scan_world, summarize,
)

# An ordinary query can successfully return partial observations. A requested
# verdict (--strict, --report, or assertions) always uses the four test codes.
QUERY_CODES = {**EXIT_CODES, "PARTIAL": 0}


def _parse_meta(pairs):
    meta = {}
    for item in pairs or []:
        key, separator, value = item.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ValueError("--meta requires KEY=VALUE with a non-empty key")
        if key in meta and meta[key] != value.strip():
            raise ValueError("conflicting values for --meta key %r" % key)
        meta[key] = value.strip()
    return meta


def _report_profile(result):
    pack = result.get("profile")
    if pack:
        source = "pinned" if result.get("profile_source") == "pinned" else "auto-detected from this save"
        print("machine profile: GTNH %s (%s)" % (pack, source))
    elif result.get("ambiguous"):
        print("machine profile: %d records match multiple packs" % result["ambiguous"])
        ids = (result.get("scope") or {}).get("ambiguous_ids")
        if ids:
            print("machine IDs with different definitions: %s. Use --profile to select a pack." %
                  ", ".join(map(str, ids)))


def _print_scan(args, result, data, rows):
    if args.count:
        print(data["count"])
    elif not args.quiet:
        if not summarize(args):
            for entry in rows:
                if args.detail:
                    print(format_entry(entry, world_name=result["world"]["name"]))
                    print()
                else:
                    print(format_table_line(entry))
        print("scanned %s: %d machine(s) in dims: %s" % (
            result["world"]["name"], data["count"], ", ".join(result["dims"])))
        print_groups(args, data)
        _report_profile(result)
    if data["reason"] not in ("scanned", "no_match"):
        print("scan coverage: %s" % data["reason"], file=sys.stderr)
    if result["stats"] is not None:
        print("scan stats: regions=%(regions)d chunks=%(chunks)d skipped=%(chunks_skipped)d "
              "parsed=%(chunks_parsed)d parse_errors=%(parse_errors)d tile_entities=%(tile_entities)d"
              % result["stats"])
    if args.out:
        print("snapshot written to %s" % args.out)
    if args.csv:
        print("csv written to %s (%d rows)" % (args.csv, data["count"]))
    if args.report:
        print("report written to %s" % args.report)


def cmd_scan(args):
    custom = _parse_meta(args.meta)
    names = _parse_field_selection(args.fields)
    result = scan_world(args)
    entries = result["entries"]
    scope = result["scope"]
    snapshot = Snapshot(source=result["world"]["path"], world_name=result["world"]["name"],
                        entries=entries, meta=services.scan_metadata(result, custom))
    limit = min((value for value in (args.limit, args.top) if value), default=None)
    rows, page = page_of(entries, args.offset, limit, more=scope["truncated"])
    display = services.project_scope(scope, fields=names, offset=page["offset"],
                                     limit=limit if args.offset is not None else None,
                                     count=len(rows), entries=rows)
    grouped = group_rows(entries, args.group_by)
    reasons = list(scope["reasons"])
    requested = set(names or ())
    if args.group_by:
        requested.add(args.group_by)
    if args.sort:
        requested.add(args.sort)
    # A page that happens to contain only valid values cannot hide missing
    # fields elsewhere in the selection. Projection itself remains opt-in.
    if requested:
        coverage = selection_summary(entries, sorted(requested))
        missing = (missing_fields(coverage) if entries else
                   unverified_fields(requested, scope.get("machine"), scope.get("profile")))
        if any(group.get("unverified_members") for group in grouped.get("groups", ())):
            missing.append(args.group_by)
        display["missing_fields"] = sorted(set(display["missing_fields"]) | set(missing))
    if display["missing_fields"] and "missing_fields" not in reasons:
        reasons.append("missing_fields")
    if "missing_fields" in reasons and "missing_fields" not in display["reasons"]:
        display["reasons"] = display["reasons"] + ["missing_fields"]
        display["status"] = "partial"
    reason = reasons[0] if reasons else "scanned" if entries else "no_match"
    status = "PASS"
    if reasons:
        status = "INCONCLUSIVE" if args.strict or args.report else "PARTIAL"
    evidence = {key: absolute(value) for key, value in (
        ("snapshot", args.out), ("csv", args.csv)) if value}
    data = {
        "status": status, "reason": reason, "exit_code": QUERY_CODES[status],
        "count": len(entries), "page": page, "evidence": dict(evidence), **grouped,
        "option_sources": args.option_sources,
        "profile": result["profile"], "profile_source": result["profile_source"],
        "profile_votes": result["profile_votes"], "ambiguous": result["ambiguous"],
    }
    if args.report:
        data["evidence"]["report"] = absolute(args.report)
    if result["stats"] is not None:
        data["stats"] = result["stats"]
    # Validate the response before publishing a successful verdict. A report
    # includes only a summary and can otherwise encode when a full row cannot.
    if args.json and summarize(args):
        if args.count:
            data = {key: data[key] for key in ("count", "status", "reason", "exit_code", "page", "evidence")}
            data.update(complete=not reasons, reasons=reasons)
            if args.stats:
                data["stats"] = result["stats"]
        else:
            data.update(source=snapshot.source, scope=display)
    else:
        if names:
            rows = [_select_fields(row, names) for row in rows]
        if args.json or args.jsonl:
            view = replace(snapshot, entries=rows, meta=dict(snapshot.meta, scope=display))
            payload = view.to_dict(compact=args.compact)
            if args.jsonl:
                rows = payload["entries"]
                if args.report:
                    for row in rows:
                        _json_text(args, row)  # Keep JSONL memory bounded.
            else:
                data = dict(payload, **data)
    encoded = _json_text(args, data) if args.json else None
    with scan_destinations(args) as paths:
        if args.csv:
            services.export_csv(entries, paths["csv"])
        if args.out:
            snapshot.save(paths["out"], compact=args.compact)
        if args.report:
            _write_report(args, {
                "status": status, "reason": reason, "exit_code": EXIT_CODES[status],
                "scope": scope, "source": snapshot.source, "observations": {
                    "count": len(entries), "missing_fields": display["missing_fields"], **grouped},
                "evidence": evidence,
            }, destination=paths["report"])
    if isinstance(snapshot.meta.get("user"), dict):
        message = ("conflicting --meta keys saved under snapshot.meta.user: %s"
                   % ", ".join(sorted(snapshot.meta["user"])))
        if args.json or args.jsonl:
            print(json.dumps({"warning": message}, ensure_ascii=False), file=sys.stderr)
        else:
            print("warning: " + message, file=sys.stderr)
    if args.json:
        print(encoded)
    elif args.jsonl:
        print_rows(args, rows)
        if reasons:
            print(_json_text(args, {"status": status, "reason": reason, "scope": display}), file=sys.stderr)
    else:
        _print_scan(args, result, data, rows)
    return QUERY_CODES[status]


def _print_diff(args, result, data, rows):
    if args.count:
        print(data["count"])
        return
    for side in ("a", "b"):
        print("%s: %s (%s)" % (side.upper(), result[side]["source"], result[side]["captured"]))
    comparison = result["comparison"]
    for side, dims in comparison.get("recorded_dims_only", {}).items():
        print("%s coverage limited to recorded dimensions: %s" % (side.upper(), ", ".join(dims)))
    if comparison["status"] != "comparable":
        print("coverage %s: %s" % (comparison["status"], ", ".join(comparison["reasons"])))
        print("unobserved: %s" % comparison["unobserved"])
    if not summarize(args):
        if result.get("meta_diff"):
            print("metadata differs:")
        for key, pair in sorted(result.get("meta_diff", {}).items()):
            print("  %s: %r -> %r" % (key, pair["a"], pair["b"]))
    if not data["count"]:
        print("no differences" if comparison["status"] == "comparable"
              else "no differences in the shared observations (coverage incomplete)")
    else:
        print("%d change(s): " % data["count"] +
              "%(added)d added, %(removed)d removed, %(changed)d changed" % data["counts"])
    print_groups(args, data)
    if not summarize(args):
        for change in rows:
            print("\n[%s] %s pos=%s %s" % (
                change["status"], change.get("dim"), tuple(change.get("pos") or ()), change.get("machine") or ""))
            if change.get("machine_before") != change.get("machine_after"):
                print("  machine: %s -> %s" % (change["machine_before"], change["machine_after"]))
            if "runtime_class_before" in change:
                print("  runtime class: %s -> %s" % (change["runtime_class_before"], change["runtime_class_after"]))
            if change.get("selection_changed"):
                print(f"  matched: {change['matched_before']} -> {change['matched_after']}")
            if "machine_id_before" in change and "mID" not in change.get("fields", {}):
                print("  mID: %s -> %s" % (change["machine_id_before"], change["machine_id_after"]))
            for name, values in change.get("fields", {}).items():
                delta = values.get("delta")
                suffix = "  (%+d)" % delta if isinstance(delta, int) else ""
                before, after = (json.dumps(values[key], ensure_ascii=False, default=str)
                                 for key in ("before", "after"))
                print("  %-14s : %s -> %s%s" % (name, before, after, suffix))
        if data["next_offset"] is not None:
            print("... continue with --offset %d" % data["next_offset"])
    if args.strict or args.report or args.max_changes is not None or args.allow_field:
        print("%s  %s" % (data["status"], data["reason"]))


def cmd_diff(args):
    ignored = field_names(args.ignore, "--ignore")
    allowed = set(field_names(args.allow_field, "--allow-field"))
    if args.group_by and args.group_by not in ("status", "machine", "dim"):
        raise ValueError("diff --group-by must be status, machine or dim")
    result = services.diff_files(args.a, args.b, machine=args.machine, ignore=ignored,
                                 allow_partial=args.allow_partial, allowed=allowed)
    changes = result["changes"]
    comparison = result["comparison"]
    status, reason, observed, examples = compare_changes(
        changes, comparison, strict=bool(args.strict or args.report), max_changes=args.max_changes, allowed=allowed)
    limit = args.limit if args.limit is not None or args.json or args.jsonl else 30
    rows, page = page_of(changes, args.offset, limit)
    data = {
        "status": status, "reason": reason, "exit_code": QUERY_CODES[status], **observed,
        "comparison": comparison, "total_changes": len(changes), "page": page,
        "truncated": page["truncated"], "next_offset": page["next_offset"],
        **group_rows(changes, args.group_by),
    }
    if args.report:
        _write_report(args, {
            "status": status, "reason": reason, "exit_code": EXIT_CODES[status],
            "target": {"machine": args.machine, "ignore": ignored},
            "expectations": {"allow_fields": sorted(allowed), "max_changes": args.max_changes},
            "observations": observed, "comparison": comparison,
            "evidence": {"a": absolute(args.a), "b": absolute(args.b), "changes": examples},
        })
        data["report"] = absolute(args.report)
    if args.jsonl:
        print_rows(args, rows)
        if status != "PASS":
            print(_json_text(args, data), file=sys.stderr)
    elif args.json:
        if not summarize(args):
            data.update(result, changes=rows)
        print(_json_text(args, data))
    else:
        _print_diff(args, result, data, rows)
    return QUERY_CODES[status]
