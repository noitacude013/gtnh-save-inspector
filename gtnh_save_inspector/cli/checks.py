"""Evidence-based assertions for offline and captured observations."""

from __future__ import annotations

from .. import services
from ..core.legacy import (
    capture_version, legacy_folders, query_uncertainty, unverified_empty_world,
    unverified_nested_alias,
)
from ..core.preview import preview_unknown, selected_invalid_fields
from ..core.scope import covers_snapshot_query, missing_fields, selection_summary
from ..core.snapshot import changed_paths, identity_changed, remaining_fields
from ..dimensions import ambiguous_dimensions, dimension_key, resolve_dim
from ..field_catalog import incompatible_operands, unverified_fields
from ..filters import evaluate_rule, filter_entries, parse_filters, resolve_field
from ..machines import validate_offline_machine
from .protocol import EXIT_CODES, _json_text, _write_report
from .selection import absolute, bounds_of, field_names, scan_world, selected_byte_paths

EXAMPLE_LIMIT = 10


def _within(pos, bounds):
    return bool(pos and len(pos) == 3 and all(
        (type(value) is int or type(value) is float and value.is_integer())
        and bounds[i] <= value <= bounds[i + 3]
        for i, value in enumerate(pos)))


def _snapshot_selection(args, rules, required, expectations):
    if args.fast or args.jobs != 1 or args.all or getattr(args, "_explicit_profile", None):
        raise ValueError("--fast, --jobs, --all and --profile apply to world scans, not --snapshot")
    data = services.load_snapshot(args.snapshot)
    scope = services.assess_snapshot(data)
    version = capture_version(scope, data.get("tool_version"))
    header = data.get("snapshot") or {}
    entries = data["entries"]
    reasons = list(scope.get("reasons") or ())
    bounds = bounds_of(args)
    spatial = bool(args.dim)
    if args.dim:
        if scope.get("kind") == "live":
            dims = {dimension_key(dim) for dim in args.dim}
            known = {dimension_key(dim) for dim in scope.get("dims") or ()}
            present = {dimension_key(entry.get("dim")) for entry in entries}
            if not dims.issubset(known | present):
                reasons.append("missing_dims")
            entries = [entry for entry in entries if dimension_key(entry.get("dim")) in dims]
        else:
            captured = set(scope.get("dims") or ())
            if unverified_nested_alias(scope, version, args.dim):
                reasons.append("legacy_dimensions_unverified")
            inputs = scope.get("dimension_inputs", {})
            folders = captured | set(scope.get("dimension_aliases") or ()) | set(inputs)
            ambiguous = ambiguous_dimensions(args.dim, folders)
            if ambiguous:
                reasons.append("ambiguous_dims")
                scope["ambiguous_dims"] = ambiguous
            selected = {resolve_dim(dim, folders) for dim in args.dim if dim not in ambiguous}
            selected = {inputs.get(dim, dim) for dim in selected}
            # An identical dimension or box does not narrow a repeated
            # filter. A spatial-only request must still prove coverage
            # when it omits a previously captured filter altogether.
            spatial = not rules or selected != captured
            if not selected.issubset(captured):
                reasons.append("missing_dims")
            aliases = set(scope.get("dimension_aliases") or ()) | legacy_folders(scope, version)
            unambiguous = {dimension_key(item) for item in selected - aliases}
            entries = [entry for entry in entries if entry.get("dim") in selected
                       or (entry.get("dim") not in aliases and dimension_key(entry.get("dim")) in unambiguous)]
    if bounds:
        original = scope.get("bounds")
        spatial = spatial or not rules or tuple(bounds) != tuple(original or ())
        if original and not (_within(bounds[:3], original) and _within(bounds[3:], original)):
            reasons.append("outside_capture")
        entries = [entry for entry in entries if _within(entry.get("pos"), bounds)]
    if args.mte:
        if scope.get("kind") != "live":
            validate_offline_machine(args.mte)
        entries = [entry for entry in entries if services.matches_machine(
            entry, args.mte, profile=scope.get("profile"), live=scope["kind"] == "live")]
    selector_seen = bool(args.mte and entries)
    if rules:
        legacy_reason = query_uncertainty(entries, version, scope, (), rules)
        if legacy_reason:
            reasons.append(legacy_reason)
        selection = selection_summary(entries, (key for key, _, _ in rules), rules)
        scope["query_selection"] = selection
        missing = (missing_fields(selection) if entries else
                   unverified_fields(selection["available"], args.mte or scope.get("machine"), scope.get("profile")))
        if not entries and missing:
            # A filter can intentionally leave no rows. Preserve evidence
            # that the saved scan actually observed a plugin-only field.
            seen = scope.get("selection", {}).get("available", {})
            missing = [name for name in missing if not seen.get(name)]
        if not entries:
            missing.extend(incompatible_operands(rules, args.mte or scope.get("machine"), scope.get("profile")))
        if missing:
            scope["missing_fields"] = sorted(set(scope["missing_fields"]) | set(missing))
            reasons.append("missing_fields")
        entries = filter_entries(entries, rules)
    # Certifying absence across the entire world needs the full dimension
    # census, even when other rows survived the original scan.
    if args.expect_count == 0 and not args.dim and unverified_empty_world(scope, version, len(entries)):
        reasons.append("legacy_dimensions_unverified")
    legacy_reason = query_uncertainty(entries, version, scope, required, expectations)
    if legacy_reason:
        reasons.append(legacy_reason)
    if not covers_snapshot_query(scope, args.mte, args.where, rules,
                                 spatial=spatial, found=bool(entries),
                                 selector_seen=selector_seen):
        reasons.append("target_not_covered")
    if reasons:
        scope["reasons"] = list(dict.fromkeys(reasons))
        if scope.get("status") == "complete":
            scope["status"] = "partial"
    return entries, scope, header.get("source"), header.get("captured")


def _example(entry, names):
    example = {
        "dim": entry.get("dim"), "pos": entry.get("pos"), "machine": entry.get("machine"),
        "values": {name: resolve_field(entry, name) for name in names},
    }
    paths = [p for name in names for p in selected_byte_paths(entry, name, name)]
    if paths:
        example["byte_paths"] = paths  # Relative to values, whose keys are the exact selectors.
    return example


def _observe(entries, required, rules):
    names = list(dict.fromkeys(required + [key for key, _, _ in rules]))
    observations = {"count": len(entries), "missing_required": 0,
                    "failed_expectations": 0, "unavailable": 0}
    failures, successful = [], []
    for entry in entries:
        absent, unknown = [], []
        for name in required:
            if resolve_field(entry, name) is None:
                omitted = preview_unknown(entry, name) or selected_invalid_fields(entry, (name,))
                (unknown if omitted else absent).append(name)
        failed = []
        for rule in rules:
            result = evaluate_rule(entry, rule, expectation=True)
            if result is None:
                unknown.append(rule[0])
            elif not result:
                failed.append(rule[0])
        observations["missing_required"] += int(bool(absent))
        observations["unavailable"] += int(bool(unknown))
        observations["failed_expectations"] += int(bool(failed))
        if absent or unknown or failed:
            if len(failures) < EXAMPLE_LIMIT:
                failures.append(dict(_example(entry, names), missing_required=absent,
                                     unavailable=unknown, failed=failed))
        elif len(successful) < EXAMPLE_LIMIT:
            successful.append(_example(entry, names))
    return observations, failures or successful


def _verdict(scope, observed, expected_count):
    if scope.get("status") != "complete":
        return "INCONCLUSIVE", (scope.get("reasons") or ["incomplete_scope"])[0]
    if observed["count"] == 0 and scope.get("kind") == "live":
        # Unloaded chunks can hide a target in live samples.
        return "INCONCLUSIVE", "no_target"
    if expected_count is not None and observed["count"] != expected_count:
        return "FAIL", "count_mismatch"
    if expected_count is None and not observed["count"]:
        return "FAIL", "no_match"
    if observed["missing_required"]:
        return "FAIL", "required_field_missing"
    if observed["failed_expectations"]:
        return "FAIL", "expectation_failed"
    if observed["unavailable"]:
        return "INCONCLUSIVE", "missing_fields"
    return "PASS", "expectations_met"


def cmd_check(args):
    required = field_names(args.require_field, "--require-field")
    try:
        rules = parse_filters(args.expect)
    except ValueError as exc:
        raise ValueError(str(exc).replace("--where", "--expect", 1)) from exc
    where = parse_filters(args.where)
    if args.expect_count == 0 and (rules or required):
        raise ValueError("--expect-count 0 cannot verify fields, use --where to select violations")
    if args.snapshot:
        entries, scope, source, captured = _snapshot_selection(args, where, required, rules)
    else:
        result = scan_world(args)
        entries, scope, source, captured = result["entries"], result["scope"], result["world"]["path"], None
    observed, examples = _observe(entries, required, rules)
    status, reason = _verdict(scope, observed, args.expect_count)
    report = _write_report(args, {
        "status": status, "exit_code": EXIT_CODES[status], "reason": reason,
        "source": source, "scope": scope,
        "target": {"dims": args.dim, "machine": args.mte, "bounds": bounds_of(args),
                   "where": args.where or []},
        "expectations": {"count": args.expect_count, "min_count": 1 if args.expect_count is None else None,
                         "require_field": required, "expect": args.expect or []},
        "observations": observed,
        "evidence": {"snapshot": absolute(args.snapshot), "captured": captured, "machines": examples},
    })
    if args.json:
        print(_json_text(args, report))
    else:
        print("%s  %s  (%d matches)" % (status, reason, observed["count"]))
        if scope.get("recorded_dims_only"):
            print("coverage limited to recorded dimensions: %s" % ", ".join(scope["dims"]))
        for item in examples:
            print("  %s %s %s  %s" % (item["dim"], item["pos"], item["machine"], item["values"]))
        if args.report:
            print("report written to %s" % args.report)
    return EXIT_CODES[status]


def compare_changes(changes, comparison, *, strict, max_changes, allowed):
    """Evaluate the entire comparison before display limits or summaries."""
    totals = {"added": 0, "removed": 0, "changed": 0}
    failures = []
    disallowed = 0
    for change in changes:
        totals[change["status"]] += 1
        if not allowed:
            continue
        unexpected = sorted(changed_paths(remaining_fields(change.get("fields", {}), allowed)))
        if unexpected or change["status"] != "changed" or identity_changed(change):
            disallowed += 1
            if len(failures) < EXAMPLE_LIMIT:
                failures.append(dict(change, unexpected_fields=unexpected))
    observed = {"count": len(changes), "counts": totals, "unexpected": disallowed}
    if comparison["status"] != "comparable" and (strict or allowed or max_changes is not None):
        status, reason = "INCONCLUSIVE", (comparison.get("reasons") or ["incomplete_scope"])[0]
    elif max_changes is not None and len(changes) > max_changes:
        status, reason = "FAIL", "too_many_changes"
    elif disallowed:
        status, reason = "FAIL", "unexpected_changes"
    elif comparison["status"] != "comparable":
        status, reason = "PARTIAL", "comparison_incomplete"
    else:
        status, reason = "PASS", "compared"
    return status, reason, observed, failures or changes[:EXAMPLE_LIMIT]
