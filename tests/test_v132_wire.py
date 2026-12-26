"""Regression coverage for CLI verdict publication and concurrent callers."""

import concurrent.futures
import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock, skipUnless

from gtnh_save_inspector import config, services
from gtnh_save_inspector.cli.main import main
from gtnh_save_inspector.gui.server import _browser_numbers, _export_candidates
from tests.test_v13_cli import CommandTest, WORLD


class WireTest(CommandTest):
    def plugin(self, expression):
        path = self.root / "meter.py"
        path.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "NestedMeter"
    priority = 1
    def matches(self, te):
        return te.get("mID") == 15410
    def extract(self, te):
        return %s
""" % expression, encoding="utf8")
        return ["--plugin", path, "scan", "--world", WORLD, "--machine", 15410,
                "--profile", "2.8.4", "--strict"]

    def test_bad_plugin_keys_never_publish_success_or_replace_evidence(self):
        report, capture = self.root / "report.json", self.root / "before.json"
        capture.write_bytes(b"keep")
        for key in ("float('nan')", "float('inf')", "-float('inf')"):
            for targets in ([], ["--out", capture]):
                report.write_text('{"status":"PASS"}', encoding="utf8")
                args = self.plugin("{'sensor': {%s: 1}}" % key)
                error = self.error(*args, *targets, "--report", report)
                self.assertEqual(error["reason"], "plugin_error")
                doc = json.loads(report.read_bytes())
                self.assertEqual((doc["status"], doc["exit_code"]), ("ERROR", 2))
                self.assertEqual(capture.read_bytes(), b"keep")
        # Bad readings, in contrast to bad keys, retain their field location.
        result = self.result(*self.plugin("{'sensor': [float('nan')]}"), "--report", report, rc=3)
        self.assertEqual(result["reason"], "invalid_fields")
        self.assertEqual(json.loads(report.read_bytes())["status"], "INCONCLUSIVE")

    def test_report_waits_for_response_encoding_even_outside_plugin(self):
        scan = services.scan

        def bad_row(*args, **kwargs):
            result = scan(*args, **kwargs)
            result["entries"][-1]["fields"]["bad"] = {float("nan"): 1}
            return result

        report = self.root / "verdict.json"
        with mock.patch.object(services, "scan", side_effect=bad_row):
            for fmt in ("--json", "--jsonl"):
                out, err = self.invoke("scan", "--world", WORLD, "--report", report, fmt, rc=2)
                self.assertEqual(out, "")
                self.assertEqual(json.loads(err)["code"], 2)
                self.assertEqual(json.loads(report.read_bytes())["status"], "ERROR")

    def native_broken_pipe(self, args, *, stream="stdout", unbuffered=False):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as broken:
            streams = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
            streams[stream] = broken
            flags = ["-u"] if unbuffered else []
            return subprocess.run(
                [sys.executable, "-B", *flags, "-m", "gtnh_save_inspector", *map(str, args), "--json"],
                cwd=Path(__file__).resolve().parents[1], timeout=30, **streams)

    def test_broken_native_pipe_reports_one_execution_error(self):
        report = self.root / "verdict.json"
        for extra in ([], ["--expect-count", 500], ["--where", "missingTestField=1"]):
            for unbuffered in (False, True):
                result = self.native_broken_pipe(
                    ["check", "--world", WORLD, *extra, "--report", report], unbuffered=unbuffered)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(json.loads(result.stderr)["code"], 2)
                doc = json.loads(report.read_bytes())
                self.assertEqual((doc["status"], doc["exit_code"]), ("ERROR", 2))

        result = self.native_broken_pipe(["check", "--world", WORLD])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stderr)["code"], 2)
        result = self.native_broken_pipe(["check", "--unknown-option"], stream="stderr")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")

    def test_plugin_warning_on_broken_stderr_cannot_leave_a_passing_report(self):
        report = self.root / "verdict.json"
        args = self.plugin("{'sensor': 42}") + ["--report", report]
        plugin = args[1]
        plugin.write_text("print('diagnostic')\n" + plugin.read_text(encoding="utf8"), encoding="utf8")
        for unbuffered in (False, True):
            result = self.native_broken_pipe(args, stream="stderr", unbuffered=unbuffered)
            self.assertEqual(result.returncode, 2, result.stderr)
            doc = json.loads(report.read_bytes())
            self.assertEqual((doc["status"], doc["exit_code"]), ("ERROR", 2))
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                mock.patch.object(errors, "flush", side_effect=OSError("injected flush failure")):
            self.assertEqual(main([*map(str, args), "--json"]), 2)
        self.assertFalse(errors.closed)
        self.assertEqual(json.loads(report.read_bytes())["status"], "ERROR")
        out, err = self.invoke(*args, "--json")
        self.assertEqual(json.loads(out)["status"], "PASS")
        self.assertEqual(json.loads(err)["text"], "diagnostic\n")
        self.assertEqual(json.loads(report.read_bytes())["status"], "PASS")

    def test_flush_failure_preserves_another_writers_report(self):
        report = self.root / "verdict.json"
        argv = ["scan", "--world", str(WORLD), "--out", str(self.root / "scan.json"),
                "--report", str(report), "--json"]

        for action in ("unchanged", "replaced", "edited"):
            original = []

            def fail():
                content = report.read_bytes()
                if action == "replaced":
                    other = self.root / "other.json"
                    other.write_bytes(content)
                    os.replace(other, report)
                if action == "edited":
                    content = content.replace(b'"PASS"', b'"FAIL"')
                    report.write_bytes(content)
                original.append(content)
                raise OSError("injected flush failure")

            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                    mock.patch.object(output, "flush", side_effect=fail):
                self.assertEqual(main(argv), 2)
            self.assertFalse(output.closed)
            self.assertEqual(json.loads(errors.getvalue())["code"], 2)
            if action == "unchanged":
                self.assertEqual(json.loads(report.read_bytes())["status"], "ERROR")
            else:
                self.assertEqual(report.read_bytes(), original[0])

    def test_plugin_cannot_create_preview_metadata(self):
        capture = self.root / "capture.json"
        for name in ("_preview_hashes", "_preview_invalid"):
            args = self.plugin("{%r: {'x': 1}}" % name)
            result = self.error(*args, "--out", capture)
            self.assertIn(name, result["error"])
            self.assertFalse(capture.exists())
        self.result(*self.plugin("{'sensor': {'_preview_hashes': 1}}"), "--out", capture)
        self.result("check", "--snapshot", capture, "--expect", "sensor._preview_hashes=1")

    def test_numeric_keys_in_safe_scan_are_json_string_keys_not_array_indices(self):
        capture, wire = self.root / "capture.json", self.root / "stdout.json"
        for value in ("float(2**60)", "2**60"):
            args = self.plugin("{'sensor': [{0: %s}], 'label': str(2**60)}" % value)
            out, err = self.invoke(*args, "--out", capture, "--safe-integers", "--json")
            self.assertEqual(err, "")
            wire.write_bytes(out.encode("utf8"))
            data = json.loads(out)
            self.assertIn(["entries", 0, "fields", "sensor", 0, "0"], data["integer_paths"])
            fields = services.load_snapshot(wire)["entries"][0]["fields"]
            self.assertEqual(fields["sensor"], [{"0": 2**60}])
            self.assertEqual(fields["label"], str(2**60))
            self.result("check", "--snapshot", wire, "--expect-count", 1)
            self.result("diff", "--a", capture, "--b", wire, "--max-changes", 0)
        self.error(*self.plugin("{'sensor': {0: 1, '0': 2}}"))

    def test_diff_numbers_have_paths_in_json_jsonl_reports_and_gui(self):
        first, second = self.root / "before.json", self.root / "after.json"
        self.scan("--machine", 15410, "--out", first)
        data = json.loads(first.read_bytes())
        for path, value in ((first, 2**60), (second, str(2**60))):
            data["entries"][0]["fields"]["sensor"] = {"box.sub": [value]}
            path.write_text(json.dumps(data), encoding="utf8")
        report = self.root / "report.json"
        args = ["diff", "--a", first, "--b", second, "--safe-integers"]
        result = self.result(*args, "--max-changes", 0, "--report", report, rc=1)
        changes = ["changes", 0]
        before = ["fields", "sensor", "before", "box.sub", 0]
        after = ["fields", "sensor", "after", "box.sub", 0]
        self.assertIn(changes + before, result["integer_paths"])
        self.assertNotIn(changes + after, result["integer_paths"])
        self.assertIn(["evidence"] + changes + before, json.loads(report.read_bytes())["integer_paths"])
        row, err = self.invoke(*args, "--jsonl")
        self.assertEqual(err, "")
        self.assertEqual(json.loads(row)["integer_paths"], [before])
        gui = _browser_numbers(services.diff_files(str(first), str(second)))
        self.assertIn(changes + before, gui["integer_paths"])
        self.assertNotIn(changes + after, gui["integer_paths"])

    def test_dot_gz_preserves_compression_with_other_targets(self):
        for index, extra in enumerate(([], ["--report", self.root / "report.json"],
                                      ["--csv", self.root / "rows.csv"])):
            path = self.root / str(index) / ".gz"
            self.scan("--out", path, "--gzip", *extra)
            self.assertEqual(len(json.loads(gzip.decompress(path.read_bytes()))["entries"]), 3)
            self.result("check", "--snapshot", path, "--expect-count", 3)

    @skipUnless(os.name == "nt", "NTFS short-name allocation")
    def test_new_output_cannot_claim_an_absent_settings_alias(self):
        alias, path = self.root / "LONGFI~1.JSO", self.root / "longfilename.json"
        with mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(alias)):
            for world in (WORLD, self.root / "absent"):
                self.error("scan", "--world", world, "--report", path)
                self.assertFalse(path.exists() or alias.exists())
                self.assertEqual(config.load(), {})
            with self.assertRaises(ValueError):
                next(_export_candidates(self.root, path.name))
            self.scan("--report", self.root / "other" / path.name)

        for suffix in ("", "verdict.json", alias.name):
            settings = self.root / "LONGDI~1" / suffix
            with mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(settings)):
                folder = self.root / "longdirectory"
                self.error("scan", "--world", WORLD, "--report", folder / path.name)
                self.assertFalse(folder.exists() or settings.exists())

    @skipUnless(os.name == "nt", "Win32 file sharing")
    def test_settings_lock_never_opens_the_target_before_locking(self):
        config.save({"theme": "dark"})
        resolve = Path.resolve

        def check(path, *args, **kwargs):
            self.assertNotEqual(path, self.cfg)
            return resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", check), config._windows_mutex(self.cfg):
            pass

    @skipUnless(os.name == "nt", "Win32 file sharing")
    def test_settings_retries_transient_sharing_errors_but_preserves_permanent_failures(self):
        import ctypes

        config.save({"theme": "dark"})
        replace = os.replace
        failures = [5, 32]

        def busy(source, destination):
            if failures:
                raise ctypes.WinError(failures.pop())
            replace(source, destination)

        with mock.patch.object(os, "replace", busy):
            config.update({"language": "zh"})
        self.assertEqual(config.load(), {"theme": "dark", "language": "zh"})
        before = self.cfg.read_bytes()
        for code in (5, 112):  # Access denied, disk full.
            with mock.patch.object(os, "replace", side_effect=ctypes.WinError(code)) as publish, \
                    mock.patch.object(config.time, "sleep"), self.assertRaises(OSError) as error:
                config.update({"theme": "light"})
            self.assertEqual(error.exception.winerror, code)
            self.assertEqual(publish.call_count, 25 if code == 5 else 1)
            self.assertEqual(self.cfg.read_bytes(), before)
            self.assertFalse(list(self.root.glob("config-*.json")))

    def test_concurrent_processes_keep_both_settings_and_remove_only_once(self):
        config.save({"theme": "light", "world": "w" * 200000})

        def command(args):
            result = subprocess.run([sys.executable, "-B", "-m", "gtnh_save_inspector",
                                     "config", *args, "--json"], timeout=30, capture_output=True,
                                    cwd=Path(__file__).resolve().parents[1])
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            updates = [("set", "theme", "dark"), ("set", "language", "zh"),
                       ("set", "profile", "2.8.4"), ("set", "pid", "1234")]
            replies = list(pool.map(command, updates))
            settings = config.load()
            for row in replies:
                self.assertEqual(settings[row["key"]], row["value"])
            removals = list(pool.map(command, [("unset", "theme")] * 4))
        self.assertEqual(sum(row["removed"] for row in removals), 1)
        settings.pop("theme")
        self.assertEqual(config.load(), settings)
