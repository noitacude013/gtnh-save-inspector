"""Regression tests for selector handling, Windows aliases and exact JSON evidence."""

import concurrent.futures
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock, skipUnless

from gtnh_save_inspector import config
from gtnh_save_inspector.core.snapshot import load
from gtnh_save_inspector.gui.server import (
    ApiError,
    GuiServer,
    _browser_numbers,
    _export_candidates,
)
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import WORLD, CommandTest


class WireEvidenceTest(CommandTest):
    def gui(self):
        server = GuiServer(workspace=self.root / "workspace")
        self.addCleanup(server.stop)
        return server

    def test_separator_only_selectors_never_start_a_scan_or_replace_a_watch(self):
        server = self.gui()
        with mock.patch.object(server, "_resolve_pid") as resolve, \
                mock.patch.object(server, "_stop_watch") as stop:
            for key in ("where", "dims", "machine", "until"):
                for value in (",", " , ,", [","]):
                    with self.subTest(key=key, value=value), self.assertRaises(ApiError) as error:
                        server.connect_live({"pid": "auto", "until": ["mID=91"], key: value})
                    self.assertEqual(error.exception.status, 400)
            resolve.assert_not_called()
            stop.assert_not_called()
        for key in ("where", "dims", "mte"):
            with self.subTest(key=key), self.assertRaises(ApiError):
                server.start_scan_job({"world": str(WORLD), key: ", ,"})
        self.assertFalse(server._jobs)
        for key in ("machine", "ignore"):
            with self.subTest(key=key), self.assertRaisesRegex(ApiError, "selector"):
                server.handle_api("POST", "/api/diff", {}, {"a": "a", "b": "b", key: ","})

    def test_grouped_and_jsonl_scan_mark_only_integer_readings(self):
        meter, report = self.root / "meter.py", self.root / "report.json"
        meter.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "Counter"
    priority = 1
    def matches(self, te):
        return True
    def extract(self, te):
        return {"counter": 2**60 if te.get("mID") == 15410 else str(2**60)}
""", encoding="utf8")
        args = ["--plugin", meter, "scan", "--world", WORLD, "--profile", "2.8.4",
                "--safe-integers", "--report", report]
        summary = self.result(*args, "--group-by", "counter")
        self.assertEqual(summary["groups"], [{"value": str(2**60), "count": n} for n in (2, 1)])
        self.assertEqual(summary["integer_paths"], [["groups", 1, "value"]])
        self.assertEqual(json.loads(report.read_bytes())["integer_paths"],
                         [["observations", "groups", 1, "value"]])
        text, _ = self.invoke(*args, "--group-by", "counter")
        self.assertIn(f'      2  "{2**60}"', text.splitlines())
        self.assertIn(f"      1  {2**60}", text.splitlines())
        out, err = self.invoke(*args, "--jsonl", "--fields", "counter")
        self.assertEqual(err, "")
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([row["fields"]["counter"] for row in rows], [str(2**60)] * 3)
        marked = [row for row in rows if "integer_paths" in row]
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["pos"], [1, 49, 1])
        self.assertEqual(marked[0]["integer_paths"], [["fields", "counter"]])

    def test_large_paging_values_can_round_trip_as_a_snapshot(self):
        capture = self.root / "snapshot.json"
        for key in ("limit", "offset"):
            args = ["--safe-integers", "--strict", "--" + key, 2**60]
            wire = self.scan(*args)
            path = ["page", key]
            self.assertIn(path, wire["integer_paths"])
            self.assertEqual(wire["page"][key], str(2**60))
            capture.write_text(json.dumps(wire), encoding="utf16")
            self.assertEqual(load(capture)["page"][key], 2**60)
            self.assertIn(path, self.scan(*args, "--summary")["integer_paths"])
        self.scan("--out", capture)
        comparison = self.result("diff", "--a", capture, "--b", capture,
                                 "--limit", 2**60, "--safe-integers")
        self.assertIn(["page", "limit"], comparison["integer_paths"])

    def test_text_diff_describes_a_filter_membership_change_without_field_changes(self):
        before, after = self.root / "before.json", self.root / "after.json"
        self.scan("--profile", "2.8.4", "--out", before)
        payload = json.loads(before.read_bytes())
        payload["entries"][0]["machine_alias"] = "testalias"
        after.write_text(json.dumps(payload), encoding="utf8")
        for a, b, expected in ((before, after, "False -> True"), (after, before, "True -> False")):
            text, _ = self.invoke("diff", "--a", a, "--b", b, "--machine", "testalias")
            self.assertIn("matched: " + expected, text)

    def test_live_inspection_and_alert_values_have_the_same_type_paths(self):
        meter = {"counter": float(2**60), "text": str(2**60)}
        raw = _browser_numbers({"fields": meter, "alert": {"machines": [{"values": meter}]}})
        self.assertEqual(raw["integer_paths"],
                         [["fields", "counter"], ["alert", "machines", 0, "values", "counter"]])

    def test_preferred_world_and_raw_nbt_keep_comma_dimension_and_numeric_types(self):
        server = self.gui()
        world = self.root / "world"
        region = world / "alpha,beta" / "region"
        region.mkdir(parents=True)
        (world / "Level.DAT").write_bytes(gzipped({"Data": {"LevelName": "Mixed"}}))
        row = dict(TILE_ENTITIES[0], counter=float(2**60), text=str(2**60), counter_long=Raw(4, 2**60))
        (region / "r.0.0.mca").write_bytes(build_region({0: [row]}))
        query = {"dir": [str(self.root / "missing")], "preferred": [str(world)]}
        _, data = server.handle_api("GET", "/api/worlds", query, None)
        self.assertTrue(os.path.samefile(data["preferred"], world))
        query = {"world": [str(world)], "dim": ["alpha,beta"], "pos": ["1,49,1"], "profile": ["2.8.4"]}
        _, detail = server.handle_api("GET", "/api/entry", query, None)
        raw = _browser_numbers(detail)
        args = ["--world", world, "--dim", "alpha,beta", "--profile", "2.8.4", "--pos", "1,49,1",
                "--safe-integers", "--strict"]
        dump = self.result("dump", *args)
        show = self.result("show", *args)
        for key in ("counter", "counter_long", "text"):
            for payload, path in ((raw, ["raw", key]), (dump, ["nbt", key]),
                                  (show, ["fields", "extra", key])):
                value = payload
                for name in path:
                    value = value[name]
                self.assertEqual(value, str(2**60))
                self.assertEqual(path in payload["integer_paths"], key != "text")

        report = self.root / "check.json"
        for mode in ([], ["--safe-integers"]):
            doc = self.result("check", "--world", world, "--dim", "alpha,beta", "--profile", "2.8.4",
                              "--require-field", "extra.counter,extra.text", "--expect-count", 1,
                              "--report", report, *mode)
            path = ["evidence", "machines", 0, "values", "extra.counter"]
            self.assertEqual(path in doc.get("integer_paths", []), bool(mode))
            _, imported = server.handle_api("POST", "/api/snapshots/import", {}, {"path": str(report)})
            self.assertEqual(_browser_numbers(imported)["integer_paths"], [["report"] + path])

    def test_report_integer_markers_cannot_rewrite_metadata_or_point_outside_arrays(self):
        server = self.gui()
        path = self.root / "report.json"
        for keys in (["report_format"], ["integer_paths", 0, 0], ["evidence", -1], ["evidence", False],
                     ["evidence", "0"], ["evidence", 1], ["status", "value"]):
            path.write_text(json.dumps({"command": "check", "report_format": 1, "status": "PASS",
                                        "evidence": [str(2**60)], "integer_paths": [keys]}), encoding="utf8")
            with self.subTest(keys=keys), self.assertRaisesRegex(ApiError, "report integer path"):
                server.handle_api("POST", "/api/snapshots/import", {}, {"path": str(path)})

    def test_report_import_does_not_retry_with_lossy_json_parsing(self):
        server = self.gui()
        path = self.root / "report.json"
        prefix = '{"report_format":1,"command":"check","status":"FAIL",'

        def read_report(tail, encoding="utf8"):
            path.write_text(prefix + tail + "}", encoding=encoding)
            return server.handle_api("POST", "/api/snapshots/import", {}, {"path": str(path)})[1]

        for invalid in ('"status":"PASS"', '"observations":{"counter":1,"counter":2}',
                        '"count":1e400', '"count":1e-400', '"count":NaN'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ApiError, "report JSON"):
                read_report(invalid)
        for encoding in ("utf8", "utf-8-sig", "utf16"):
            doc = read_report('"observations":{"counter":1152921504606846977.0,'
                              '"text":"1152921504606846977"}', encoding)
            self.assertEqual(doc["report"]["observations"],
                             {"counter": 2**60 + 1, "text": str(2**60 + 1)})
            self.assertEqual(_browser_numbers(doc)["integer_paths"], [["report", "observations", "counter"]])


@skipUnless(os.name == "nt", "Windows extended paths")
class ExtendedPathTest(CommandTest):
    def test_extended_and_ordinary_names_cannot_claim_absent_config_or_output(self):
        extended = "\\\\?\\" + str(self.cfg)
        for settings, target in ((self.cfg, extended), (extended, self.cfg)):
            with mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(settings)):
                for source in (WORLD, self.root / "missing"):
                    error = self.error("scan", "--world", source, "--report", target)
                    self.assertIn("different files", error["error"])
                    self.assertFalse(self.cfg.exists())
                self.error("scan", "--world", WORLD, "--out", Path(target) / "capture.json")
                self.assertFalse(self.cfg.exists())
                candidate, _ = next(_export_candidates(Path(target).parent, self.cfg.name))
                self.assertNotEqual(candidate, self.cfg.name)
            with mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(Path(settings) / "config.json")):
                candidate, _ = next(_export_candidates(Path(target).parent, self.cfg.name))
                self.assertNotEqual(candidate, self.cfg.name)
        out = self.root / "new" / "capture.json"
        for report in (out, out / "report.json"):
            self.error("scan", "--world", WORLD, "--out", out, "--report", "\\\\?\\" + str(report))
            self.assertFalse(out.parent.exists())

    def test_extended_unc_root_matches_ordinary_share_without_contacting_network(self):
        for prefix in ("UNC", "unc"):
            path = Path("\\\\?\\" + prefix + "\\host\\share\\dir\\settings.json")
            with mock.patch.object(Path, "resolve", return_value=path):
                self.assertEqual(config.comparison_path(path), Path(r"\\host\share\dir\settings.json"))

    def test_extended_and_ordinary_writers_share_one_mutex(self):
        extended = "\\\\?\\" + str(self.cfg)
        self.assertEqual(config.comparison_path(Path(extended).parent), config.comparison_path(self.cfg.parent))

        def update(item):
            name, key, value = item
            result = subprocess.run([sys.executable, "-B", "-m", "gtnh_save_inspector",
                                     "config", "set", key, value, "--json"], check=False, timeout=30, capture_output=True,
                                    cwd=Path(__file__).resolve().parents[1],
                                    env=dict(os.environ, GTNH_INSPECTOR_CONFIG=str(name)))
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        updates = [(extended, "theme", "dark"), (self.cfg, "language", "zh"),
                   (extended, "pid", "1234"), (self.cfg, "profile", "2.8.4")]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for size, count in ((1_000_000, 2), (0, 4)):
                config.save({"world": "w" * size})
                replies = list(pool.map(update, updates[:count]))
                saved = config.load()
                for row in replies:
                    self.assertEqual(saved[row["key"]], row["value"])
