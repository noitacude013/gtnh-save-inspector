"""Regression checks for ambiguous file and CLI targets."""

import json
import os
import stat
from pathlib import Path
from unittest import mock, skipUnless

from gtnh_save_inspector import config
from gtnh_save_inspector.cli.main import build_parser
from gtnh_save_inspector.cli.protocol import prepare_outputs
from tests.test_v13_cli import CommandTest, WORLD


class TargetIntegrityTest(CommandTest):
    def test_short_name_collision_before_any_publication(self):
        out = self.root / "longfilename.json"
        report = self.root / "LONGFI~1.JSO"
        csv = self.root / "original.csv"
        csv.write_bytes(b"old")
        if os.name != "nt":
            self.scan("--out", out, "--report", report)
            self.assertTrue(out.exists() and report.exists())
            self.assertFalse(out.samefile(report))
            return
        for first, second in ((out, report), (report, out)):
            self.error("scan", "--world", WORLD, "--out", first, "--report", second, "--csv", csv)
            self.assertEqual(csv.read_bytes(), b"old")
            self.assertFalse(out.exists() or report.exists())
        self.error("scan", "--world", self.root / "missing", "--report", report)
        self.assertFalse(report.exists())
        self.scan("--out", out, "--report", self.root / "normal.json")
        before = out.read_bytes()
        self.error("scan", "--world", WORLD, "--report", report)
        self.assertEqual(out.read_bytes(), before)

    @skipUnless(os.name == "nt", "Windows alias allocation")
    def test_short_directory_and_probe_paths(self):
        folder = self.root / "EXISTI~1"
        folder.mkdir()
        self.scan("--out", folder / "safe.json")
        self.error("scan", "--world", WORLD, "--out", self.root / "MISSIN~1" / "output.json")
        parser = build_parser()
        for flag in ("--out", "--history", "--save", "--report"):
            args = parser.parse_args(["probe", "watch", flag, str(folder / "RECORD~1.LOG")])
            with self.assertRaisesRegex(ValueError, "short output name"):
                prepare_outputs(args)
        args = parser.parse_args(["probe", "watch", "--out", str(folder / "result"),
                                  "--history", str(folder / "result.log")])
        with self.assertRaisesRegex(ValueError, "different files"):
            prepare_outputs(args)

    @skipUnless(os.name == "nt", "Windows publication check")
    def test_alias_appearing_after_publish_rolls_back(self):
        out, report = self.root / "prior.json", self.root / "report.json"
        out.write_bytes(b"original")
        replace = os.replace

        def publish(src, dst):
            replace(src, dst)
            if Path(dst) == out and not report.exists():
                os.link(out, report)

        with mock.patch("os.replace", side_effect=publish):
            self.error("scan", "--world", WORLD, "--out", out, "--report", report)
        self.assertEqual(out.read_bytes(), b"original")
        # The external hard link must not have been replaced by a report.
        self.assertIn("entries", json.loads(report.read_text(encoding="utf8")))
        self.assertFalse(list(self.root.glob(".gtnh-scan-*")))

    def test_literal_settings_path_protected_on_error_and_success(self):
        cwd = Path.cwd()
        try:
            os.chdir(self.root)
            for override, relative in (("~/cfg.json", "~/cfg.json"),
                                       ("", "~/gtnh-save-inspector/config.json")):
                with self.subTest(relative=relative), mock.patch.dict(
                        os.environ, GTNH_INSPECTOR_CONFIG=override, APPDATA="~", XDG_CONFIG_HOME="~"):
                    path = self.root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'{"theme":"dark"}')
                    self.assertEqual(config.config_path(), path)
                    self.assertEqual(self.result("config", "show", "--sources")["values"]["theme"], "dark")
                    for world in (WORLD, self.root / "absent"):
                        self.error("scan", "--world", world, "--report", path)
                        self.assertEqual(path.read_bytes(), b'{"theme":"dark"}')
        finally:
            os.chdir(cwd)

    @skipUnless(os.name == "nt", "Windows file attributes")
    def test_read_only_targets_leave_no_backup_links(self):
        targets = {flag: self.root / (flag[2:] + ".txt") for flag in ("--csv", "--out", "--report")}
        options = [item for pair in targets.items() for item in pair]
        for path in targets.values():
            path.write_bytes(b"original")
        for flag, path in targets.items():
            with self.subTest(flag=flag):
                path.chmod(stat.S_IREAD)
                try:
                    before = path.stat()
                    err = self.error("scan", "--world", WORLD, *options)
                    self.assertIn("read-only", err["error"])
                    self.assertEqual(path.stat().st_file_attributes, before.st_file_attributes)
                    self.assertEqual(path.stat().st_nlink, before.st_nlink)
                    self.assertFalse(list(self.root.glob(".gtnh-scan-*")))
                    for target in targets.values():
                        self.assertEqual(target.read_bytes(), b"original")
                finally:
                    path.chmod(stat.S_IWRITE)

    def test_unset_tracks_actual_changes(self):
        self.assertFalse(self.result("config", "unset", "theme")["removed"])
        self.assertFalse(self.cfg.exists())
        config.save({"theme": None, "profile": "2.9.0"})
        self.assertTrue(self.result("config", "unset", "theme")["removed"])
        self.assertFalse(self.result("config", "unset", "theme")["removed"])
        self.assertEqual(config.load(), {"profile": "2.9.0"})
        self.assertIn("not set", self.invoke("config", "unset", "theme")[0])

    def test_single_value_options_and_aliases(self):
        report = self.root / "unused.json"
        for args in (("--expect-count", "0", "--expect-count=3"),
                     ("--machine=MTEEyeOfHarmony", "--mte", "MTEBrickedBlastFurnace"),
                     ("--world", WORLD), ("--pos=-1,64,0", "--pos", "-2,64,1")):
            err = self.error("check", "--world", WORLD, *args, "--report", report)
            self.assertIn("only be specified once", err["error"])
            self.assertFalse(report.exists())
        out, err = self.invoke("scan", "--limit=1", "--limit", "2", "--jsonl", rc=2)
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], 2)
        self.error("probe", "watch", "--pid", "1", "--pid", "2")

    def test_repeatable_options_global_flags_and_parser_reuse(self):
        parser = build_parser()
        for _ in range(2):
            args = parser.parse_args(["--compact-json", "--plugin", "a", "--plugin", "b",
                                      "check", "--world", "unused", "--pos=-1,64,0",
                                      "--dim", "-1", "--dim", "0", "--where", "a>0",
                                      "--where", "b>0", "--safe-integers", "--compact-json"])
            self.assertEqual(args.plugin, ["a", "b"])
            self.assertEqual(args.dim, ["-1", "0"])
            self.assertEqual(args.where, ["a>0", "b>0"])
            self.assertTrue(args.safe_integers and args.compact_json)

    def test_duplicate_report_never_attaches_or_publishes(self):
        original, other = self.root / "original.json", self.root / "other.json"
        original.write_bytes(b"preserve")
        with mock.patch("gtnh_save_inspector.live.attach_agent") as attach:
            out, err = self.invoke("probe", "watch", "--pid", str(os.getpid()), "--jsonl",
                                   "--report", original, "--report=" + str(other), rc=2)
            attach.assert_not_called()
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err)["code"], 2)
        self.assertIn("--report", json.loads(err)["error"])
        self.assertEqual(original.read_bytes(), b"preserve")
        self.assertFalse(other.exists())
