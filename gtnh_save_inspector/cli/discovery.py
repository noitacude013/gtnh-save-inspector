"""Machine-readable CLI help and profile-specific field discovery."""

from __future__ import annotations

import argparse
import os

from .. import __version__, config, services
from ..core.snapshot import SNAPSHOT_FORMAT
from ..field_catalog import describe_fields
from ..filters import OPERATORS
from ..live.attach import probe_integer
from ..machines import profile_for_pack, registry
from .protocol import EXIT_CODES, REPORT_FORMAT, _json_text
from .selection import field_names, group_rows, page_of, print_groups, summarize


def _object(*keys):
    return {"type": "object", "keys": list(keys)}


# Stable keys on successful responses. Optional fields can be added without
# changing this contract. An empty key list denotes arbitrary settings.
_ENTRY = _object("dim", "chunk", "pos", "machine", "fields")
_VERDICT = ("status", "reason", "exit_code")
_QUERY = (*_VERDICT, "count", "page")
_DIFF = (*_QUERY, "comparison", "counts", "total_changes", "next_offset")
_JSON = {
    "capabilities": _object("tool", "version", "commands", "global_options", "verdict_codes"),
    "worlds": {"type": "array", "items": _object("name", "path", "kind", "dims")},
    "machines": {"type": "array", "items": _object("class", "label", "category", "ids")},
    "extractors": _object("extractors", "profiles"),
    "show": _ENTRY,
    "dump": _object("dim", "pos", "nbt"),
    "scan": _object(*_QUERY, "snapshot", "entries", "evidence"),
    "check": _object(*_VERDICT, "report_format", "target", "expectations", "observations",
                     "scope", "evidence"),
    "diff": _object(*_DIFF, "changes"),
    "config show": _object(),
    "config list": _object(),
    "config set": _object("path", "key", "value"),
    "config unset": _object("path", "key", "removed"),
    "config path": _object("path"),
    "probe find": _object("found", "games"),
    "probe worlds": _object("worlds"),
    "probe dump": {"type": "array", "items": _ENTRY},
    "probe watch": {"type": ["object", "array"], "frame_keys": ["tick", "machines"],
                    "single_frame": "object", "multiple_frames": "array", "no_frames": "no stdout"},
    "probe chunk": _object("dim", "chunkX", "chunkZ", "isModified", "tileEntities"),
    "probe te": _object("dim", "x", "y", "z", "teClass", "fields"),
    "probe stop": _object("pid", "requested", "path"),
}
_SOURCE_INFO = _object("values", "path", "keys", "source")
_VARIANTS = {
    "config show": {"--sources": _SOURCE_INFO},
    "config list": {"--sources": _SOURCE_INFO},
    "machines": {
        "--limit": _object("count", "machines", "page"),
        "--offset": _object("count", "machines", "page"),
        "--count": _object("count"), "--summary": _object("count"),
        "--group-by": _object("count", "groups"),
    },
    "scan": {
        "--count": _object(*_QUERY, "complete", "reasons"),
        "--summary": _object(*_QUERY, "scope", "evidence"),
        "--group-by": _object(*_QUERY, "scope", "evidence", "groups"),
    },
    "diff": {"--count": _object(*_DIFF), "--summary": _object(*_DIFF),
             "--group-by": _object(*_DIFF, "groups")},
    "probe watch": {"--changes": {"frame_keys": ["tick", "changes"]},
                    "--until": {"extra_frame_keys": ["matched", "matches"]}},
}
_REQUIRES = {
    "machines": {"--schema": ["--query"], "--field": ["--schema"]},
    "scan": {"--gzip": ["--out"]},
    "probe watch": {"--require-match": ["--until"]},
}

_SUMMARY_FLAGS = ("--group-by", "--count", "--summary")
_GROUP_CHOICES = {"machines": ["category", "pack"], "diff": ["status", "machine", "dim"]}


def _constraints(path, data, groups):
    """Advertise runtime dependencies in addition to argparse's option groups."""
    if path in ("machines", "scan", "diff"):
        groups.append(["--count", "--group-by"])
        incompatible = "--schema" if path == "machines" else "--jsonl"
        groups.extend([incompatible, flag] for flag in _SUMMARY_FLAGS)
    if path == "check":
        groups.extend(["--snapshot", flag] for flag in ("--profile", "--fast", "--all"))
        data["conditional_constraints"] = [
            {"when": {"--expect-count": 0}, "forbids": ["--require-field", "--expect"]},
            {"when_present": "--snapshot", "allowed_values": {"--jobs": [1]}},
        ]
    if path in ("scan", "show", "dump", "check"):
        data["required_without_defaults"] = ["--world", "--snapshot"] if path == "check" else ["--world"]
    if path.startswith("probe ") and path != "probe find":
        data["required_without_defaults"] = ["--pid"]
    if path == "probe watch":
        data["effective_with"] = {"--min-delta": ["--changes"]}
    if path == "machines":
        data["catalog"] = {
            "default": "merged classes with newest label, union ids, and ids_by_pack",
            "per_pack": ["numeric --query", "--schema", "--group-by pack"],
        }
    files = [flag for item in data["options"] for flag in item["flags"]
             if flag in ("--out", "--save", "--csv", "--history", "--report")]
    if len(files) > 1:
        data["distinct_output_paths"] = files


def _response(name, options):
    flags = {flag for option in options for flag in option["flags"]}
    output = {"json": _JSON[name]} if "--json" in flags else {"type": "gui"}
    if name in _VARIANTS:
        output["variants"] = _VARIANTS[name]
    if name in ("machines", "scan", "diff"):
        order = list(_SUMMARY_FLAGS)
        if name == "machines":
            order.extend(["--limit", "--offset"])
        output["variant_precedence"] = order
    if name == "scan":
        output["pagination"] = {
            "first_page": {"--offset": 0},
            "early_stop": {"total": None, "next_offset": None, "restart_offset": 0},
            "resume": "If page.restart_offset is present, discard this prefix and restart with --offset 0.",
        }
    if "--jsonl" in flags:
        output["jsonl"] = {"record": {"scan": "entry", "diff": "change", "probe watch": "frame"}[name]}
    if "--report" in flags:
        output["report"] = _object("report_format", "command", *_VERDICT)
    if "--offset" in flags:
        output["next_offset"] = "page.next_offset"
    return output


def cmd_config(args):
    key = getattr(args, "key", None)
    path = config.config_path()
    if args.action in ("show", "list"):
        data = config.load()
        if args.sources:
            data = {"values": data, "path": str(path.absolute()), "keys": config.CONFIG_KEYS,
                    "source": "GTNH_INSPECTOR_CONFIG" if os.getenv("GTNH_INSPECTOR_CONFIG") else "default"}
        print(_json_text(args, data))
        return 0
    data = {"path": str(path)}
    if args.action == "set":
        value = args.value.strip()
        if key == "profile":
            if value.lower() == "auto":
                value = ""
            if value and profile_for_pack(value) is None:
                raise ValueError("unknown pack profile %r, choose auto or %s" % (value, ", ".join(registry().packs)))
        elif key == "pid":
            value = "auto" if value.lower() == "auto" else probe_integer(value, "pid", minimum=1)
        elif key in ("language", "theme"):
            choices = ("zh", "en") if key == "language" else ("dark", "light")
            if value not in choices:
                raise ValueError("%s must be one of %s" % (key, ", ".join(choices)))
        elif not value:
            raise ValueError("empty setting, use config unset %s" % key)
        elif key in ("saves", "world", "csv_dir", "snapshot_dir"):
            value = os.path.expanduser(value)
            if os.name == "nt" and not os.path.isabs(value) and not os.path.splitdrive(value)[0]:
                # The launcher can inherit an 8.3 working directory. Anchor
                # relative settings there by its full name, leaving explicit
                # paths and links in the user's argument intact.
                value = os.path.join(os.path.realpath(os.curdir), value)
            value = os.path.abspath(value)
        config.set_value(key, value)
        data.update(key=key, value=value)
    elif args.action == "unset":
        _, removed = config.unset_with_status(key)
        data.update(key=key, removed=removed)
    if args.json:
        print(_json_text(args, data))
    elif args.action == "unset" and not data["removed"]:
        print("%s was not set in %s" % (key, path))
    elif key:
        print("%s %s in %s" % ("saved" if args.action == "set" else "cleared", key, path))
    else:
        print(path)
    return 0


def _describe_command(parser):
    # Embedded callers can start from an existing subparser rather than
    # building the whole tree. argparse keeps its full command in prog.
    path = parser.prog.partition(" ")[2]
    options, positionals, children = [], [], {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            children = {name: _describe_command(child) for name, child in action.choices.items()}
            continue
        if action.help == argparse.SUPPRESS or isinstance(action, argparse._HelpAction):
            continue
        default = action.default
        if default == argparse.SUPPRESS:
            default = None
        spec = {
            "name": action.dest, "flags": list(action.option_strings),
            "help": action.help or "", "required": bool(action.required), "default": default,
            "repeatable": isinstance(action, argparse._AppendAction),
            "type": "flag" if action.nargs == 0 else getattr(action.type, "__name__", "str"),
            "choices": list(action.choices) if action.choices else None,
        }
        if "--group-by" in spec["flags"] and path in _GROUP_CHOICES:
            spec["choices"] = _GROUP_CHOICES[path]
        if "--profile" in spec["flags"]:
            spec["choices"] = ["auto", *registry().packs]
        if action.dest in ("offset", "top", "limit", "max_items", "max_changes",
                           "expect_count", "timeout", "interval", "samples", "max", "min_delta"):
            spec["minimum"] = 0
        if action.dest == "jobs":
            spec["minimum"] = 1
        (options if action.option_strings else positionals).append(spec)
    data = {"description": parser.description or "", "options": options, "positionals": positionals}
    if children:
        data["subcommands"] = children
    elif path in _JSON or path == "gui":
        data["output"] = _response(path, options)
        if path in _REQUIRES:
            data["requires"] = _REQUIRES[path]
    groups = [[a.option_strings[0] for a in group._group_actions if a.option_strings]
              for group in parser._mutually_exclusive_groups]
    _constraints(path, data, groups)
    if groups:
        data["mutually_exclusive"] = groups
    return data


def describe_cli(args, parser):
    root = _describe_command(parser)
    commands = root["subcommands"]
    if args.describe:
        path = args.describe.split()
        if not path:
            raise ValueError("--command needs a command name")
        children = commands
        for piece in path:
            if piece not in children:
                raise ValueError("unknown command %r, choose from %s" % (piece, ", ".join(children)))
            node = children[piece]
            children = node.get("subcommands", {})
        commands = {" ".join(path): node}
    payload = {
        "tool": "gtnh-save-inspector", "version": __version__,
        "snapshot_format": SNAPSHOT_FORMAT, "report_format": REPORT_FORMAT,
        "exit_codes": {"0": "success", "1": "assertion failed, no live result or watch ended early",
                       "2": "invalid input or execution error", "3": "inconclusive evidence"},
        "verdict_codes": EXIT_CODES, "encoding": "UTF-8",
        "coverage": {"queries": "scan and diff may return PARTIAL with exit 0",
                     "strict": "use --strict, --report, or an assertion to require complete coverage",
                     "offline": "check --world and uncapped scan with --strict, --report or --out "
                                "verify all chunks in the selected dimensions. Skipped chunks can "
                                "invalidate both positive and zero counts",
                     "point": "show and dump with --strict verify uniqueness across the selected dimensions. "
                              "Incomplete coordinates can also prevent a unique match",
                     "dimensions": "0 and overworld select the root. ./0 and ./overworld are literal child folders. "
                                   "Request nested folders explicitly and use exact spelling for collisions",
                     "targets": "use one offline --machine ID or --all for non-multiblocks. "
                                "Only live selectors accept comma-separated IDs. Keep the original "
                                "filters when narrowing a snapshot",
                     "catalog": "compatibility_only means a registration with common fields but no dedicated class",
                     "comparison": "use --max-changes 0 for no changes. A change in --machine membership "
                                   "sets selection_changed and cannot be ignored by field masks. "
                                   "Mask real fields, not __type__ or __omitted__ change labels. "
                                   "Use fields.chunk_modified for business data and chunk_modified for row metadata",
                     "predicates": "use one condition per --where, --expect or --until. Repeat to combine. "
                                   "Use true/false for flags. Type mismatches cannot prove inequality or a zero count",
                     "legacy": "recapture for preview_unverified, legacy_filter_unverified, "
                               "legacy_inventory_unverified, legacy_dimensions_unverified, "
                               "legacy_bytes_unverified, legacy_fields_unverified, legacy_boolean_unverified, "
                               "legacy_identity_unverified or legacy_number_unverified. "
                               "legacy_boolean_fields compares recorded states only. "
                               "recorded_dims_only restricts old results to the listed dimensions",
                     "live": "runtime_class and runtime_full_class preserve JVM matching. "
                             "An ID may cover only part of a class. Recapture the class or all machines. "
                             "Runtime class changes count as identity changes. "
                             "An invalid row or replayed sample cannot trigger a match. "
                             "A valid hit proves existence only, not complete coverage",
                     "single_value": "a non-repeatable value option can occur only once, including aliases"},
        "formats": {"json": "single document, probe watch emits one object for one frame or an array otherwise",
                    "jsonl": "one record per line", "errors": "stderr JSON with error and code. "
                    "Argument parsing failures set report_written=false. Discard old reports",
                    "integer_paths": "with --safe-integers restore only tagged strings in scan, diff, "
                                     "show, dump, groups, probe output and reports. Paths start at the "
                                     "document root, each JSONL row, watch frame or probe dump machine",
                    "field_paths": "fields.level selects level. Use fields.fields.level for the literal "
                                   "key fields.level. Literal keys win over nested paths and array masks",
                    "byte_paths": "byte arrays use a hex view. Paths start at each row's fields or "
                                  "each check example's values. Group paths start with value. "
                                  "Ordinary objects can also have a hex key",
                    "preview_kinds": "identifies the type at each truncated path. Generated size hints "
                                     "are unavailable as field values",
                    "preview_equality": "numeric-v1 compares hidden numbers by value. For legacy-representation "
                                        "recapture both sides to distinguish changes from numeric spellings",
                    "grouping": "preview_hashes distinguish hidden tails. unverified_members indicates "
                                "an incomplete upgrade group",
                    "live_decimal": "protocol 21 stores exact decimal readings as {$decimal: string}. "
                                    "Compare or mask the field itself, without the .$decimal suffix",
                    "numbers": "omit grouping separators and underscores in numbers, coordinates and numeric options. "
                               "Use complete exponents such as 1e+3. Quote numeric-looking text. "
                               "Integral doubles in signed long range compare as exact integers. "
                               "Other doubles use their displayed decimal value. An unavailable delta is null",
                    "required_without_defaults": "at least one of the listed flags is required without saved defaults",
                    "variant_precedence": "first matching flag selects the JSON shape"},
        "operators": list(OPERATORS), "global_options": root["options"],
        "commands": commands, "machine_profiles": registry().packs,
    }
    if args.json:
        print(_json_text(args, payload))
    else:
        print("gtnh-save-inspector %s" % __version__)
        for name, command in commands.items():
            print("  %-16s %s" % (name, command["description"]))
            if args.describe:
                for option in command["options"]:
                    print("    %-22s %s" % (", ".join(option["flags"]), option["help"]))
                for child, detail in command.get("subcommands", {}).items():
                    print("    %-22s %s" % (child, detail["description"]))
    return 0


def _matches_catalog(item, needle):
    if needle.removeprefix("-").isdecimal():
        return int(needle) in item["ids"]
    return any(needle in (item.get(key) or "").casefold() for key in ("name", "label", "class", "nameZh"))


def cmd_machines(args):
    if args.schema and not args.query:
        raise ValueError("--schema requires --query NAME or --query ID")
    if args.field and not args.schema:
        raise ValueError("--field requires --schema")
    if args.group_by and args.group_by not in _GROUP_CHOICES["machines"]:
        raise ValueError("machines --group-by must be category or pack")
    if args.schema and summarize(args):
        raise ValueError("--schema requires individual records, omit summary flags")
    wanted = set(field_names(args.field, "--field"))
    needle = (args.query or "").strip().casefold()
    # Grouping and numeric lookups need actual registrations, not the latest
    # label and the union of meta IDs used by the default browser catalog.
    per_pack = args.schema or args.group_by == "pack" or needle.removeprefix("-").isdecimal()
    packs = [args.profile] if args.profile or not per_pack else list(reversed(registry().packs))
    catalog = [
        item for pack in packs for item in services.machine_catalog(pack)
        if (not args.category or item["category"] == args.category)
        and (not needle or _matches_catalog(item, needle))
    ]
    rows, page = page_of(catalog, args.offset, args.limit)
    if args.schema:
        for item in rows:
            profile = profile_for_pack(item["pack"])
            machine = profile.machine_for_id(item["ids"][0]) if len(item["ids"]) == 1 else None
            if item.get("compatibility_only"):
                machine = profile.compatibility_machine(item["ids"][0])
            elif machine is None or machine.class_name != item["class"]:
                machine = profile.machine_for_class(item["class"])
            item["fields"] = describe_fields(profile, machine, wanted) if machine else []
            if wanted:
                item["missing_fields"] = sorted(wanted - {field["name"] for field in item["fields"]})
    grouped = group_rows(catalog, args.group_by)
    if args.json:
        data = {"count": len(catalog), **grouped}
        if not summarize(args):
            data.update(machines=rows, page=page)
        if not summarize(args) and args.offset is None and args.limit is None:
            data = rows  # preserve the original list response
        print(_json_text(args, data))
    elif args.count:
        print(len(catalog))
    else:
        if not summarize(args):
            for item in rows:
                print("%-28s %-11s %-10s %s  [%s]" % (
                    item["label"], item["category"], ",".join(str(v) for v in item["ids"][:4]) or "-",
                    item["name"], item["pack"]))
                if item.get("compatibility_only"):
                    print("  registration only (common fields, no dedicated class)")
                for field in item.get("fields", ()):
                    print("  %-26s %-10s %-6s %s" % (
                        field["name"], field["kind"], field.get("unit", ""),
                        field.get("key") or field.get("from") or field["source"]))
                if item.get("missing_fields"):
                    print("  unavailable: %s" % ", ".join(item["missing_fields"]))
        print_groups(args, grouped)
        print("%d machine(s)" % len(catalog))
    return 0
