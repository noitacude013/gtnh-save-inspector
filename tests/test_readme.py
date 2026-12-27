"""Keep the command indexes, examples and local links usable from a checkout."""

import re
import shlex
import unittest
from pathlib import Path

from gtnh_save_inspector import __version__
from gtnh_save_inspector.services import diff_files, load_snapshot
from gtnh_save_inspector.cli.main import _describe_command, build_parser
from tests.test_v13_cli import CommandTest


ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("README.md", "README_en.md", "README_zh.md")


def _commands(node, path=""):
    subs = node.get("subcommands")
    if not subs:
        yield path.strip()
    else:
        for name, child in subs.items():
            yield from _commands(child, path + " " + name)


def _flags(node):
    for option in node["options"]:
        yield from option["flags"]
    for child in node.get("subcommands", {}).values():
        yield from _flags(child)


class ExampleChecks(CommandTest):
    def test_tutorial_snapshots_certify_the_documented_machine(self):
        for name, progress in (("before.json", 29178), ("after.json", 29378)):
            path = ROOT / "examples" / name
            data = load_snapshot(path)
            self.assertEqual(data["tool_version"], __version__)
            self.assertEqual(data["snapshot"]["meta"]["scope"]["tool_version"], __version__)
            verdict = self.result("--no-config", "check", "--snapshot", path, "--machine", 15410,
                                  "--expect-count", 1, "--expect", f"progress={progress}",
                                  "--expect", "recipeRunning=true")
            self.assertEqual(verdict["status"], "PASS")


class ReadmeTest(unittest.TestCase):
    def test_demo_snapshots_match_the_illustrated_walkthrough(self):
        paths = [str(ROOT / "examples" / name) for name in ("before.json", "after.json")]
        for path in paths:
            header = load_snapshot(path)["snapshot"]
            self.assertTrue(header["meta"]["example"])
            self.assertEqual(header["source"], "FixtureWorld (demo)")
        result = diff_files(*paths)
        self.assertEqual(result["comparison"]["status"], "comparable")
        self.assertEqual(len(result["changes"]), 2)
        eye = next(row for row in result["changes"] if row["machine"] == "MTEEyeOfHarmony")
        self.assertEqual(eye["fields"]["progress"], {"before": 29178, "after": 29378, "delta": 200})
        stored = eye["fields"]["stored"]
        self.assertEqual(stored["before"]["fluid.hydrogen"], 0)
        self.assertEqual(stored["after"]["fluid.hydrogen"], 1000)

    def test_command_indexes_and_flag_reference(self):
        description = _describe_command(build_parser())
        for name in GUIDES[:2]:
            guide = (ROOT / name).read_text(encoding="utf-8")
            index = guide.split('<a id="commands"></a>')[1]
            for command in _commands(description):
                self.assertIn("`" + command + "`", index, name)
        manual = (ROOT / GUIDES[2]).read_text(encoding="utf-8")
        flags = set(re.findall(r"(?<![\w-])--?[\w-]+", manual))
        self.assertEqual(sorted(set(_flags(description)) - flags), [])

    def test_local_links_and_screenshots(self):
        for name in GUIDES:
            guide = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("v" + __version__, guide.splitlines()[0])
            for link in re.findall(r"\]\(([^)]+)\)", guide):
                if "://" in link:
                    continue
                path, _, anchor = link.partition("#")
                target = ROOT / (path or name)
                self.assertTrue(target.is_file(), link)
                if anchor:
                    self.assertIn('id="' + anchor + '"', target.read_text(encoding="utf-8"), link)
                if target.suffix == ".png":
                    self.assertEqual(target.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            if name != "README_zh.md":
                self.assertGreaterEqual(guide.count("!["), 4)

    def test_cli_examples_parse_without_starting_gui_or_probe(self):
        parser = build_parser()
        for name in GUIDES:
            guide = (ROOT / name).read_text(encoding="utf-8")
            blocks = re.findall(r"```powershell\n(.*?)```", guide, flags=re.DOTALL)
            self.assertTrue(blocks)
            snapshots = set()
            for line in "\n".join(blocks).splitlines():
                if line.startswith("python -m gtnh_save_inspector "):
                    line = line.replace("python -m gtnh_save_inspector ", "gtnh-inspect ", 1)
                if line.startswith("gtnh-inspect ") and line != "gtnh-inspect --version":
                    with self.subTest(name=name, line=line):
                        args = parser.parse_args(shlex.split(line)[1:])
                        for field in ("a", "b", "snapshot"):
                            if getattr(args, field, None):
                                self.assertIn(getattr(args, field), snapshots)
                        if args.command == "scan" and args.out:
                            snapshots.add(args.out)
