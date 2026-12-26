"""Shared argument grammar for interactive queries and automated checks."""

from __future__ import annotations

import argparse

from ..config import CONFIG_KEYS


RUNTIME_FLAGS = {
    "--compact-json": "emit JSON on one line without dropping nulls",
    "--safe-integers": "emit integers outside ±(2^53-1) as decimal strings in JSON output",
    "--no-config": "ignore saved CLI defaults or start the GUI with temporary settings",
}


def runtime_options(parser, *, root=False):
    """Permit global flags on either side of a command without overwriting earlier flags."""
    for flag, help_text in RUNTIME_FLAGS.items():
        parser.add_argument(flag, action="store_true", default=False if root else argparse.SUPPRESS,
                            help=help_text if root else argparse.SUPPRESS)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                runtime_options(child)


def output_options(parser, *, lines=False):
    out = parser.add_mutually_exclusive_group() if lines else parser
    out.add_argument("--json", action="store_true", help="emit a single UTF-8 JSON document")
    if lines:
        out.add_argument("--jsonl", action="store_true", help="emit one JSON record per line")


def page_options(parser, *, scan=False, diff=False):
    parser.add_argument("--limit", type=int, help=(
        "stop after N matches, or return N rows with --sort or --offset (0 means unlimited)"
        if scan else "maximum rows returned (text default 30, JSON unlimited)" if diff
        else "maximum rows returned (default: all)"))
    parser.add_argument("--offset", type=int, help="zero-based first row, read all matches to count")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--count", action="store_true", help="only report the count and completeness")
    mode.add_argument("--summary", action="store_true", help="omit individual records")
    parser.add_argument("--group-by", metavar="FIELD",
                        help="group the summary by a field such as dim or machine" if scan else
                        "group the summary by status, machine or dim" if diff else
                        "group the summary by category or pack")


def query_options(parser, *, check=False):
    source = parser.add_mutually_exclusive_group() if check else parser
    source.add_argument("--world", help="world folder or backup ZIP (default: saved world)")
    if check:
        source.add_argument("--snapshot", help="check a recorded JSON or JSON.gz snapshot instead")
    parser.add_argument("--dim", action="append", help="dimension name or id (repeatable, default: all)")
    parser.add_argument("--machine", "--mte", dest="mte", help="machine name, class, category or meta id")
    area = parser.add_mutually_exclusive_group()
    area.add_argument("--pos", help="select a block at x,y,z within each chosen dimension")
    area.add_argument("--box", help="inclusive block range x1,y1,z1,x2,y2,z2")
    parser.add_argument("--where", action="append", help="filter entries, e.g. progress>0 (repeatable, AND)")
    parser.add_argument("--all", action="store_true", help="include all GT machines, including hatches and buses")
    parser.add_argument("--fast", action="store_true",
                        help="request a GT marker prefilter for browsing. Disabled for plugins, "
                             "check, --strict, --report and --out. See scope.fast")
    parser.add_argument("--jobs", type=int, default=1, help="parallel region readers (default: 1)")
    parser.add_argument("--profile", help="pack version, e.g. 2.9.0, or auto to override saved settings")
    report_option(parser)
    output_options(parser, lines=not check)


def report_option(parser):
    parser.add_argument("--report", metavar="PATH",
                        help="write a JSON verdict and evidence summary (implies strict coverage)")


def add_offline_commands(sub, scan_handler, diff_handler, check_handler):
    scan = sub.add_parser("scan", help="scan a save or backup and optionally record a snapshot")
    query_options(scan)
    page_options(scan, scan=True)
    scan.add_argument("--out", help="write a snapshot with all fields before output projection")
    scan.add_argument("--detail", action="store_true", help="print a full block per machine")
    scan.add_argument("--quiet", action="store_true", help="skip human-readable machine rows")
    scan.add_argument("--sort", help="order by a field, highest numeric values first")
    scan.add_argument("--top", type=int, help="cap like --limit (the smaller positive cap wins)")
    scan.add_argument("--gzip", action="store_true", help="gzip the --out snapshot")
    scan.add_argument("--fields", help="comma-separated field names to display")
    scan.add_argument("--csv", help="write the complete selected rows to a CSV file")
    scan.add_argument("--meta", action="append", help="snapshot metadata KEY=VALUE (repeatable)")
    scan.add_argument("--compact", action="store_true",
                      help="omit null fields unless needed to preserve path resolution")
    scan.add_argument("--stats", action="store_true", help="include chunk and parsing statistics")
    scan.add_argument("--strict", action="store_true", help="return 3 for incomplete source data or missing fields")
    scan.set_defaults(func=scan_handler)

    check = sub.add_parser("check", help="test selected machines and return a verdict with evidence")
    query_options(check, check=True)
    check.add_argument("--expect-count", type=int, metavar="N",
                       help="require exactly N matches (default: at least one)")
    check.add_argument("--require-field", action="append", metavar="FIELD",
                       help="require a non-null field on every selected entry (repeatable)")
    check.add_argument("--expect", action="append", metavar="RULE",
                       help="assert a rule on every selected entry, e.g. progress>0 (repeatable)")
    check.set_defaults(func=check_handler)

    diff = sub.add_parser("diff", help="compare snapshots and assess their coverage")
    diff.add_argument("--a", required=True, help="older snapshot JSON or JSON.gz")
    diff.add_argument("--b", required=True, help="newer snapshot JSON or JSON.gz")
    diff.add_argument("--machine", "--mte", dest="machine", help="filter either side by machine name or id")
    diff.add_argument("--ignore", action="append", help="ignore field paths before comparison (comma-separated, repeatable)")
    diff.add_argument("--max-changes", type=int, metavar="N", help="fail if more than N entries differ")
    diff.add_argument("--allow-field", action="append", metavar="FIELD",
                      help="allow only these field paths, reject replacements and additions/removals (repeatable)")
    coverage = diff.add_mutually_exclusive_group()
    coverage.add_argument("--allow-partial", action="store_true",
                          help="show raw differences even if the scopes differ")
    coverage.add_argument("--strict", action="store_true",
                          help="return 3 when snapshots are not fully comparable")
    page_options(diff, diff=True)
    report_option(diff)
    output_options(diff, lines=True)
    diff.set_defaults(func=diff_handler)


def add_config_commands(sub, handler):
    config = sub.add_parser("config", help="inspect or change saved defaults")
    actions = config.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("path", "show where settings are stored"),
        ("show", "show saved settings"),
        ("list", "alias of config show"),
        ("set", "set a saved default"),
        ("unset", "remove a saved default"),
    ):
        command = actions.add_parser(name, help=help_text)
        if name in ("set", "unset"):
            command.add_argument("key", choices=CONFIG_KEYS, help="saved setting name")
        if name == "set":
            command.add_argument("value", help="new setting value")
        if name in ("show", "list"):
            command.add_argument("--sources", action="store_true",
                                 help="include settings file, origin and available keys")
        output_options(command)
    config.set_defaults(func=handler)
