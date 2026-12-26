"""Selection, aggregation and paging shared by the offline CLI commands."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .. import services
from ..core.preview import SHADOWABLE_METADATA, encoded_path, unverified_upgrade_members
from ..core.scope import page_metadata
from ..filters import parse_filters, payload_path, resolve_field
from .protocol import _json_text


def parse_pos(text):
    return _coordinates(text, 3, "position must be 'x,y,z'")


def _coordinates(text, count, message):
    parts = text.split(",")
    try:
        if len(parts) == count and "_" not in text:
            return tuple(int(part.strip()) for part in parts)
    except ValueError:
        pass
    raise ValueError("%s (got %r)" % (message, text))


def bounds_of(args):
    if args.pos is not None:
        return parse_pos(args.pos) * 2
    if args.box is not None:
        raw = _coordinates(args.box, 6, "box must be 'x1,y1,z1,x2,y2,z2'")
        return tuple(f(a, b) for f in (min, max) for a, b in zip(raw[:3], raw[3:]))
    return None


def field_names(specs, option):
    values = []
    for item in specs or ():
        for key in item.split(","):
            if not key.strip():
                raise ValueError("%s expects non-empty field names" % option)
            values.append(key.strip())
    return list(dict.fromkeys(values))


def _parse_field_selection(value):
    return set(field_names([value], "--fields")) if value is not None else None


def selected_byte_paths(entry, field, label):
    """Map byte types from the original fields to a selected JSON value."""
    if not entry.get("byte_paths"):
        return []
    if field == "fields":
        keys = ()
    elif field in entry and field not in SHADOWABLE_METADATA:
        return []
    else:
        keys = payload_path(entry, field)
        if not keys:
            return []
    return [[label, *p[len(keys):]] for p in entry["byte_paths"] if tuple(p[:len(keys)]) == keys]


def _select_fields(entry, names):
    if not names or "fields" in names:
        return entry
    fields = entry.get("fields") or {}
    selected = {}
    # Literal keys such as "shutDownReason.key" take precedence over a
    # traversal. Build new intermediate dictionaries, never edit saved rows.
    paths = {payload_path(entry, name) for name in names}
    paths.discard(None)
    for path in sorted(paths):
        source, target = fields, selected
        for i, key in enumerate(path[:-1], 1):
            if path[:i] in paths:
                break
            source, target = source[key], target.setdefault(key, {})
        else:
            target[path[-1]] = source[path[-1]]
    result = dict(entry, fields=selected)
    if "byte_paths" in entry:
        result["byte_paths"] = [p for p in entry["byte_paths"]
                                if any(tuple(p[:len(keys)]) == keys for keys in paths)]
        result["byte_count"] = len(result["byte_paths"])
    return result


def validate_options(args):
    """Validate before I/O. A mistyped cap must not turn into an unbounded scan."""
    for name in ("limit", "offset", "top", "max_changes", "expect_count", "max_items"):
        value = getattr(args, name, None)
        if value is not None and value < 0:
            raise ValueError("--%s must be non-negative" % name.replace("_", "-"))
    if getattr(args, "jobs", 1) < 1:
        raise ValueError("--jobs must be at least 1")
    for name in ("world", "snapshot", "dir", "profile", "java", "host", "a", "b",
                 "group_by", "mte", "machine", "sort", "query"):
        value = getattr(args, name, None)
        if value is not None and (not value.strip() or "\x00" in value):
            raise ValueError("--%s cannot be empty" % ("machine" if name == "mte" else name.replace("_", "-")))
    if any(not path.strip() for path in getattr(args, "plugin", ())):
        raise ValueError("--plugin cannot be empty")
    # int("1_2") is 12 in Python. A typo must never select a different JVM.
    pid = getattr(args, "pid", None)
    if args.command == "config" and args.action == "set" and args.key == "pid":
        pid = args.value.strip()
    if isinstance(pid, str) and pid.lower() != "auto" and not pid.isdecimal():
        raise ValueError("--pid requires a decimal process id or auto")
    if args.command == "probe" and getattr(args, "where", None):
        # Reject malformed expressions before --pid auto looks for a game.
        parse_filters(args.where)
    if getattr(args, "jsonl", False) and summarize(args):
        raise ValueError("use --json instead of --jsonl for summaries")
    if getattr(args, "gzip", False) and not args.out:
        raise ValueError("--gzip requires --out")
    if getattr(args, "count", False) and getattr(args, "group_by", None):
        raise ValueError("--group-by already includes counts, omit --count")
    if getattr(args, "fields", None) is not None:
        _parse_field_selection(args.fields)
    dims = getattr(args, "dim", None)
    if isinstance(dims, list) and any(not str(dim).strip() for dim in dims):
        raise ValueError("--dim cannot be blank")


def summarize(args):
    return any(getattr(args, key, None) for key in ("count", "summary", "group_by"))


def scan_world(args):
    # Explicit paging (including --offset 0) asks for a total and a complete
    # baseline. Without it an unsorted cap can still stop before the next region.
    paged = getattr(args, "offset", None) is not None
    return services.scan(
        args.world, dims=args.dim, mte=args.mte, where=args.where,
        sort=getattr(args, "sort", None), bounds=bounds_of(args),
        limit=None if paged else getattr(args, "limit", None),
        top=None if paged else getattr(args, "top", None),
        include_fallback=args.all, fast=args.fast, jobs=args.jobs,
        with_stats=getattr(args, "stats", False),
        verify_coverage=bool(args.command == "check" or getattr(args, "strict", False)
                             or getattr(args, "report", None) or getattr(args, "out", None)),
    )


def page_of(items, offset, limit, *, more=False):
    start = offset or 0
    rows = items[start:start + limit] if limit else items[start:] if start else items
    return rows, page_metadata(len(items), start, limit, len(rows), more=more)


def _group_hashes(entry, field):
    """Keep only evidence inside the selected value, relative to that value."""
    hashes = entry.get("preview_hashes")
    if not hashes:
        return {}
    if field == "fields":
        return {"value." + path: digest for path, digest in hashes.items()}
    if field in entry and field not in SHADOWABLE_METADATA:
        return {}
    root = encoded_path(payload_path(entry, field))
    if not root:
        return {}
    return {"value" + path[len(root):]: digest for path, digest in hashes.items()
            if path == root or path.startswith((root + ".", root + "["))}


def group_rows(items, field):
    if not field:
        return {}
    # Typed JSON keys keep true, 1 and "1" distinct. Count unavailable fields
    # explicitly so grouping never silently drops a machine.
    counts = Counter()
    values = {}
    for item in items:
        value = resolve_field(item, field)
        # The Forge root digest covers all clipped indices. It cannot
        # distinguish two individual upgrades without mixing in siblings.
        unknown = (unverified_upgrade_members(item, payload_path(item, field))
                   if isinstance(value, dict) and item.get("preview_hashes") else ())
        paths = [] if unknown else selected_byte_paths(item, field, "value")
        group = {"value": None if unknown else value}
        if unknown:
            group["unverified_members"] = list(unknown)
        if paths:
            # Identical hex views may come from byte arrays or ordinary
            # compounds. Ignore the order in which their keys were visited.
            group["byte_paths"] = sorted(paths, key=repr)
        hashes = {} if unknown else _group_hashes(item, field)
        if hashes:
            group["preview_hashes"] = hashes
        key = (json.dumps(group["value"], sort_keys=True, ensure_ascii=False, default=str),
               json.dumps(group["byte_paths"]) if paths else "",
               json.dumps(hashes, sort_keys=True), unknown)
        counts[key] += 1
        values[key] = group
    groups = [dict(values[key], count=n)
              for key, n in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))]
    return {"group_by": field, "groups": groups}


def print_groups(args, data):
    for group in data.get("groups", ()):
        value = group["value"]
        # Keep 123 and "123" distinguishable in the terminal too. Escaping
        # embedded line breaks also keeps each group on a single line.
        label = "<missing>" if value is None else json.dumps(value, ensure_ascii=False, default=str)
        if group.get("byte_paths"):
            label += "  byte_paths=" + json.dumps(group["byte_paths"], ensure_ascii=False)
        if group.get("preview_hashes"):
            label += "  preview_hashes=" + json.dumps(group["preview_hashes"], ensure_ascii=False)
        if group.get("unverified_members"):
            label += "  unverified_members=" + ",".join(group["unverified_members"])
        print("%7d  %s" % (group["count"], label))


def absolute(path):
    return str(Path(path).expanduser().resolve()) if path else None


def print_rows(args, rows):
    for row in rows:
        print(_json_text(args, row))
