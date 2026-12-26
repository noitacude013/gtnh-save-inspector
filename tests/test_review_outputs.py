"""Failure-path regressions for CLI destinations, plugins and user preferences."""

import json
import os
from pathlib import Path
from unittest import mock, skipUnless
import zipfile

from gtnh_save_inspector import config, services
from tests.test_v13_cli import CommandTest, WORLD


class OutputSafetyTest(CommandTest):
    def test_foreign_world_backup_protected_on_success_and_error(self):
        for ext in ("zip", "bak"):
            path = self.root / ("archive." + ext)
            with zipfile.ZipFile(path, "w") as z:
                z.write(WORLD / "level.dat", "sample/level.dat")
                z.write(WORLD / "region/r.0.0.mca", "sample/region/r.0.0.mca")
            before = path.read_bytes()
            for option in ("--report", "--out", "--csv"):
                self.error("scan", "--world", WORLD, option, path)
            self.error("check", "--world", self.root / "missing", "--report", path)
            self.error("probe", "watch", "--pid", "1", "--history", path)
            self.assertEqual(path.read_bytes(), before)

    def test_cli_and_environment_plugin_files_are_inputs(self):
        plugin = self.root / "plugin.py"
        plugin.write_text("# invalid extractor\n", encoding="utf8")
        linked = self.root / "alias.json"
        os.link(plugin, linked)
        for pref, env in [(["--plugin", plugin], ""), ([], str(plugin))]:
            with mock.patch.dict(os.environ, GTNH_INSPECTOR_PLUGINS=env):
                for target in (plugin, linked):
                    err = self.error(*pref, "check", "--world", WORLD, "--report", target)
                    self.assertIn("plugin", err["error"])
                    self.assertTrue(os.path.samefile(plugin, target))
                    self.assertEqual(target.read_text(encoding="utf8"), "# invalid extractor\n")

    @skipUnless(os.name == "nt", "Win32 path aliases")
    def test_path_aliases_are_rejected_before_writing(self):
        out = self.root / "capture.json"
        for target in (str(out) + ".", str(out) + " ", self.root / "dir. " / "b.json",
                       self.root / "nul.txt", str(out) + ":data"):
            self.error("scan", "--world", WORLD, "--out", out, "--report", target)
            self.assertFalse(out.exists())

    def test_bad_parent_and_error_after_warning_have_one_diagnostic(self):
        out = self.root / "capture.json"
        out.write_bytes(b"original")
        broken = self.root / "file.txt"
        broken.write_bytes(b"not a directory")
        self.error("scan", "--world", WORLD, "--out", out, "--meta", "scope=example",
                   "--report", broken / "bad.json")
        self.assertEqual(out.read_bytes(), b"original")
        csv = self.root / "rows.csv"
        csv.write_bytes(b"old csv")
        with mock.patch("gtnh_save_inspector.core.snapshot.Snapshot.save", side_effect=ValueError("bad NBT")):
            self.error("scan", "--world", WORLD, "--out", out, "--csv", csv, "--meta", "scope=x")
        self.assertEqual(csv.read_bytes(), b"old csv")
        self.assertEqual(out.read_bytes(), b"original")
        self.assertFalse(list(self.root.glob(".gtnh-scan-*")))

    def test_commit_failure_restores_old_outputs_and_removes_new_ones(self):
        csv, out, report = (self.root / name for name in ("rows.csv", "capture.json.gz", "report.json"))
        out.write_bytes(b"old snapshot")
        report.write_bytes(b"old report")
        replace = os.replace

        def fail_last(src, dest):
            if Path(dest) == report:
                raise PermissionError("report in use")
            return replace(src, dest)

        with mock.patch("os.replace", side_effect=fail_last):
            self.error("scan", "--world", WORLD, "--out", out, "--csv", csv, "--report", report)
        self.assertFalse(csv.exists())
        self.assertEqual(out.read_bytes(), b"old snapshot")
        self.assertEqual(report.read_bytes(), b"old report")
        self.assertFalse(list(self.root.glob(".gtnh-scan-*")))
        first = self.scan("--csv", csv, "--out", out, "--report", report)
        self.assertEqual(len(services.load_snapshot(out)["entries"]), 3)
        saved = json.loads(report.read_text(encoding="utf8"))
        self.assertEqual(saved["evidence"]["snapshot"], first["evidence"]["snapshot"])
        self.assertEqual(saved["evidence"]["csv"], str(csv))
        self.assertFalse(list(self.root.glob(".gtnh-scan-*")))

    def test_publish_rechecks_backup_created_during_the_scan(self):
        scan = services.scan
        target = self.root / "output.json"

        def simultaneous_backup(*args, **kwargs):
            result = scan(*args, **kwargs)
            with zipfile.ZipFile(target, "w") as z:
                z.write(WORLD / "level.dat", "new-world/level.dat")
            return result

        for cmd, opt in (("scan", "--out"), ("scan", "--report"), ("scan", "--csv"),
                         ("check", "--report")):
            target.unlink(missing_ok=True)
            with mock.patch.object(services, "scan", side_effect=simultaneous_backup):
                self.error(cmd, "--world", WORLD, opt, target)
            with zipfile.ZipFile(target) as z:
                self.assertEqual(z.read("new-world/level.dat"), (WORLD / "level.dat").read_bytes())

    def test_symbolic_link_never_publishes_stale_evidence(self):
        old = self.root / "old.json"
        old.write_bytes(b"old")
        link = self.root / "alias.json"
        try:
            link.symlink_to(old)
        except OSError as exc:
            self.skipTest(str(exc))
        self.error("scan", "--world", WORLD, "--out", link, "--report", self.root / "report.json")
        self.assertTrue(link.is_symlink())
        self.assertEqual(old.read_bytes(), b"old")

    def test_bad_settings_are_not_overwritten_by_cli_or_gui(self):
        for raw in (b"bad", b"[]", b'{"world":NaN}', b'{"pid":Infinity}', b'{"x":1e500}', b'\xff'):
            self.cfg.write_bytes(raw)
            self.error("config", "show")
            self.error("config", "set", "theme", "light")
            self.error("config", "unset", "pid")
            with self.assertRaises(ValueError):
                config.save({"theme": "dark"})
            self.assertEqual(self.cfg.read_bytes(), raw)
            self.assertEqual(self.result("config", "path")["path"], str(self.cfg))
            self.assertEqual(self.check("--no-config", "--expect-count", "3")["status"], "PASS")

    def test_bom_and_relative_world(self):
        self.cfg.write_text('{"profile":"2.8.4","world":"first"}', encoding="utf-8-sig")
        self.result("config", "set", "language", "zh")
        self.assertEqual(config.load(), {"profile": "2.8.4", "world": "first", "language": "zh"})
        rel = os.path.relpath(WORLD)
        self.result("config", "set", "world", rel)
        self.assertEqual(config.load()["world"], str(WORLD.resolve()))
        old = os.getcwd()
        try:
            os.chdir(self.root)
            self.assertEqual(self.result("check", "--expect-count", "3")["status"], "PASS")
        finally:
            os.chdir(old)
