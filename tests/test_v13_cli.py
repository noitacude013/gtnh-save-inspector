"""Public v1.3 CLI contract. All settings, exports and evidence stay in a sandbox."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from gtnh_save_inspector import __version__, config, services
from gtnh_save_inspector.cli.main import main
from gtnh_save_inspector.cli.selection import _select_fields
from gtnh_save_inspector.filters import resolve_field
from gtnh_save_inspector.machines import set_active_profile, set_global_profile


WORLD = Path(__file__).parent / "fixtures" / "world"


class CommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = self.root / "settings.json"
        env = mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(self.cfg),
                              GTNH_INSPECTOR_PLUGINS="")
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(set_global_profile, None)
        self.addCleanup(set_active_profile, None)

    def invoke(self, *args, rc=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main([str(token) for token in args])
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, rc, (args, out.getvalue()[:1200], err.getvalue()))
        return out.getvalue(), err.getvalue()

    def result(self, *args, rc=0):
        out, err = self.invoke(*args, "--json", rc=rc)
        self.assertEqual(err, "", (args, err))
        return json.loads(out)

    def error(self, *args, rc=2):
        out, err = self.invoke(*args, "--json", rc=rc)
        self.assertEqual(out, "", args)
        data = json.loads(err)
        self.assertEqual(data["code"], rc)
        self.assertTrue(data["error"])
        return data

    def scan(self, *args, rc=0):
        return self.result("scan", "--world", WORLD, *args, rc=rc)

    def check(self, *args, rc=0):
        return self.result("check", "--world", WORLD, *args, rc=rc)

    def baseline(self):
        path = self.root / "original.json"
        self.scan("--out", path)
        return path

    def edited(self, source, edit):
        data = services.load_snapshot(str(source))
        edit(data)
        path = self.root / "edited.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path


class DiscoveryTest(CommandTest):
    def test_auto_pid_requires_one_candidate_before_attaching_or_stopping(self):
        from gtnh_save_inspector.live import findgame

        report = self.root / "ambiguous.json"
        games = [{"pid": 111, "instance": "one"}, {"pid": 222, "instance": "two"}]
        with mock.patch.object(findgame, "find_games", return_value=games), \
                mock.patch("gtnh_save_inspector.live.request_stop") as stop:
            first = self.error("probe", "watch", "--pid", "auto", "--report", report)
            self.assertEqual(first["reason"], "ambiguous_pid")
            self.assertEqual(first["candidate_pids"], [111, 222])
            saved = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual((saved["status"], saved["candidate_pids"]), ("ERROR", [111, 222]))
            self.error("probe", "stop", "--pid", "auto")
            stop.assert_not_called()
            self.assertEqual(self.result("probe", "find")["games"], games)
        with mock.patch.object(findgame, "find_games", return_value=[]):
            self.assertEqual(self.error("probe", "dump", "--pid", "auto")["reason"], "no_game")

    def test_process_discovery_excludes_helpers_and_private_launch_arguments(self):
        from gtnh_save_inspector.live import findgame

        output = ("13 1024 python python -m gtnh_save_inspector probe find\n"
                  "14 1024 java java -cp gtnh-save-inspector AttachMain 123 agent.jar\n"
                  "15 2048 java /usr/bin/java --version GTNH --accessToken TEST_PRIVATE\n")
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout=output)):
            games = findgame._find_posix()
        self.assertEqual([game["pid"] for game in games], [15])
        self.assertNotIn("TEST_PRIVATE", json.dumps(games))
        with mock.patch.object(findgame, "find_games", return_value=games):
            self.assertEqual(findgame.find_game_pid()["pid"], 15)

    def test_capabilities_cover_commands_and_cli_contracts(self):
        data = self.result("capabilities")
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["report_format"], 1)
        self.assertEqual(data["verdict_codes"], {"PASS": 0, "FAIL": 1, "ERROR": 2, "INCONCLUSIVE": 3})
        self.assertEqual(set(data["commands"]), {
            "config", "worlds", "show", "dump", "scan", "check", "diff", "probe",
            "machines", "extractors", "gui", "capabilities"})
        for command in data["commands"].values():
            self.assertTrue(command["description"])
            if "subcommands" not in command:
                self.assertIn("output", command)
            for child in command.get("subcommands", {}).values():
                self.assertTrue(child["description"])
                self.assertIn("output", child)
        flags = {flag for spec in data["global_options"] for flag in spec["flags"]}
        self.assertTrue({"--plugin", "--compact-json", "--safe-integers", "--no-config"} <= flags)
        only = self.result("capabilities", "--command", "probe watch")
        self.assertEqual(only["commands"], {"probe watch": data["commands"]["probe"]["subcommands"]["watch"]})
        check = data["commands"]["check"]
        self.assertIn(["--world", "--snapshot"], check["mutually_exclusive"])
        self.assertTrue(next(item for item in check["options"] if "--expect" in item["flags"])["repeatable"])
        pos = data["commands"]["config"]["subcommands"]["set"]["positionals"]
        self.assertEqual([item["name"] for item in pos], ["key", "value"])
        self.error("capabilities", "--command", "probe missing")

    def test_advertised_output_keys_match_executed_queries(self):
        catalog = self.result("capabilities")["commands"]
        first = self.baseline()
        for name, flags, mode in (
            ("worlds", ["--dir", WORLD], None),
            ("show", ["--world", WORLD, "--pos", "1,49,1"], None),
            ("dump", ["--world", WORLD, "--pos", "1,49,1"], None),
            ("machines", ["--query", "15410"], None),
            ("machines", ["--query", "15410", "--limit", "1"], "--limit"),
            ("check", ["--snapshot", first], None),
            ("scan", ["--world", WORLD], None),
            ("scan", ["--world", WORLD, "--summary"], "--summary"),
            ("scan", ["--world", WORLD, "--count"], "--count"),
            ("scan", ["--world", WORLD, "--group-by", "dim"], "--group-by"),
            ("diff", ["--a", first, "--b", first], None),
            ("diff", ["--a", first, "--b", first, "--summary"], "--summary"),
            ("extractors", [], None),
            ("config path", [], None),
            ("config set", ["language", "zh"], None),
            ("config show", ["--sources"], "--sources"),
            ("config list", [], None),
            ("config unset", ["language"], None),
        ):
            with self.subTest(command=name, mode=mode):
                command = name.split()
                node = catalog[command[0]]
                if len(command) > 1:
                    node = node["subcommands"][command[1]]
                output = node["output"]
                shape = output["json"] if not mode else output["variants"][mode]
                payload = self.result(*command, *flags)
                if shape["type"] == "array":
                    self.assertIsInstance(payload, list)
                    self.assertTrue(payload)
                    payload, shape = payload[0], shape["items"]
                self.assertIsInstance(payload, dict)
                self.assertFalse(set(shape["keys"]) - payload.keys())
        watch = catalog["probe"]["subcommands"]["watch"]
        self.assertEqual(watch["requires"]["--require-match"], ["--until"])
        self.assertEqual(watch["output"]["jsonl"]["record"], "frame")
        self.assertEqual(catalog["diff"]["output"]["next_offset"], "page.next_offset")

    def test_nested_parse_errors_are_json(self):
        for args in (["probe", "watch", "--jsonl", "--json"], ["check", "--expect-count", "n"],
                     ["show", "--world", WORLD], ["config", "set", "proifle", "2.8.4"],
                     ["scan", "--jsonl"], ["scan", "--pos", "1,2,3", "--box", "1,2,3,4,5,6"]):
            with self.subTest(args=args):
                self.error(*args)
        self.assertFalse(self.cfg.exists())

    def test_config_show_unset_and_sources(self):
        self.assertEqual(self.result("config", "path")["path"], str(self.cfg))
        for key, value in (("world", str(WORLD)), ("profile", "2.8.4"), ("pid", "auto")):
            self.assertEqual(self.result("config", "set", key, value)["value"], value)
        self.assertEqual(self.result("config", "show"), self.result("config", "list"))
        origins = self.result("config", "show", "--sources")
        self.assertEqual(origins["source"], "GTNH_INSPECTOR_CONFIG")
        self.assertEqual(origins["path"], str(self.cfg))
        self.assertEqual(self.result("scan", "--summary")["profile_source"], "pinned")
        auto = self.result("scan", "--profile", "auto", "--summary")
        self.assertNotEqual(auto["profile_source"], "pinned")
        self.error("scan", "--no-config")
        self.assertEqual(self.result("config", "show")["profile"], "2.8.4")
        self.result("config", "unset", "profile")
        self.assertNotIn("profile", config.load())
        for key, value in (("pid", "-1"), ("pid", "bad"), ("profile", "999"), ("theme", "blue")):
            self.error("config", "set", key, value)
        self.assertEqual(self.result("config", "set", "profile", "auto")["value"], "")

    def test_machine_catalog_paging_and_field_schema(self):
        item, = self.result("machines", "--query", "15410", "--profile", "2.8.4",
                            "--schema", "--field", "progress,max,missing")
        fields = {field["name"]: field for field in item["fields"]}
        self.assertEqual(set(fields), {"progress", "max"})
        self.assertEqual(fields["progress"]["key"], "mProgresstime")
        self.assertEqual(fields["progress"]["unit"], "tick")
        self.assertEqual(fields["max"]["kind"], "int")
        self.assertEqual(item["missing_fields"], ["missing"])
        both = self.result("machines", "--query", "15410", "--schema", "--field", "progress")
        self.assertEqual({row["pack"] for row in both}, {"2.8.4", "2.9.0"})
        one = self.result("machines", "--limit", "1")
        grouped = self.result("machines", "--group-by", "category")
        self.assertEqual(grouped["count"], one["page"]["total"])
        self.assertEqual(sum(row["count"] for row in grouped["groups"]), grouped["count"])
        self.assertEqual(one["page"]["next_offset"], 1)
        self.error("machines", "--schema")
        self.error("machines", "--field", "progress")
        self.error("machines", "--group-by", "wrong")

    def test_utf8_stdout_and_stderr_even_in_an_incompatible_pipe(self):
        env = dict(os.environ, PYTHONIOENCODING="ascii", PYTHONUTF8="0")
        for opts, expected in ((["scan", "--world", str(WORLD), "--meta", "note=测试🌐"], 0),
                               (["config", "set", "profile", "中文🌐"], 2)):
            proc = subprocess.run([sys.executable, "-m", "gtnh_save_inspector", *opts, "--json"],
                                  capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, expected, proc.stderr[:240])
            text = (proc.stderr if expected else proc.stdout).decode("utf-8")
            self.assertIn("🌐", text)
            self.assertIsInstance(json.loads(text), dict)

    def test_worlds_empty_and_show_dump_not_found_are_structured(self):
        self.assertEqual(self.error("worlds", "--dir", self.root)["reason"], "no_worlds")
        for command in ("show", "dump"):
            self.assertEqual(self.error(command, "--world", WORLD, "--pos", "-1,50,-2")["reason"], "no_match")
            self.assertEqual(self.error(command, "--world", WORLD, "--pos", "1,49,1",
                                        "--dim", "999", "--strict", rc=3)["reason"], "missing_dims")
            self.error(command, "--world", WORLD, "--pos", "a,b,c")

    def test_strict_point_queries_reject_ambiguous_dimensions(self):
        duplicate = self.root / "copy"
        shutil.copytree(WORLD, duplicate)
        shutil.copytree(WORLD / "region", duplicate / "DIM1" / "region")
        for command in ("show", "dump"):
            args = (command, "--world", duplicate, "--pos", "1,49,1")
            self.assertEqual(self.result(*args)["dim"], "overworld")
            self.assertEqual(self.error(*args, "--strict", rc=3)["reason"], "ambiguous_position")
            self.assertEqual(self.result(*args, "--strict", "--dim", "1")["dim"], "DIM1")
        self.assertEqual(self.error("show", "--world", WORLD, "--pos", "1,49,1",
                                    "--fields", "progess", "--strict", rc=3)["reason"], "missing_fields")


class OfflineQueryTest(CommandTest):
    def test_selection_aliases_bounds_and_negative_coordinates(self):
        expected = self.scan("--machine", "15410", "--dim", "0", "--pos", "1,49,1", "--strict")
        self.assertEqual(len(expected["entries"]), 1)
        self.assertEqual(expected["snapshot"]["meta"]["scope"]["bounds"], [1, 49, 1, 1, 49, 1])
        exact = self.scan("--mte", "MTEEyeOfHarmony", "--box", "-1,52,2,1,49,-3")
        self.assertEqual(exact["entries"], expected["entries"])
        self.assertEqual(self.scan("--box", "3,64,3,2,64,2", "--count")["count"], 2)
        empty = self.scan("--pos", "-5,0,-5", "--strict")
        self.assertEqual((empty["count"], empty["reason"]), (0, "no_match"))
        self.assertEqual(self.scan("--machine", "15410", "--where", "progress>99999")["reason"], "no_match")

    def test_summary_counts_groups_and_jsonl(self):
        summary = self.scan("--summary", "--group-by", "dim", "--stats", "--strict")
        self.assertEqual(summary["groups"], [{"value": "overworld", "count": 3}])
        self.assertNotIn("entries", summary)
        self.assertEqual(summary["stats"]["parse_errors"], 0)
        self.assertEqual(self.scan("--count", "--all")["count"], 4)
        self.assertIn({"value": None, "count": 2}, self.scan("--group-by", "shutdown")["groups"])
        lines, err = self.invoke("scan", "--world", WORLD, "--fields", "progress", "--jsonl",
                                 "--csv", self.root / "rows.csv")
        self.assertFalse(err)
        rows = [json.loads(line) for line in lines.splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(list(row["fields"]) == ["progress"] for row in rows))
        self.assertIn("mID", (self.root / "rows.csv").read_text(encoding="utf-8"))

    def test_page_has_an_exact_total_and_independent_full_evidence(self):
        path = self.root / "many" / "target.json"
        export = self.root / "output" / "rows.csv"
        report = self.root / "more" / "scan.json"
        data = self.scan("--offset", "1", "--limit", "1", "--fields", "progress",
                         "--out", path, "--gzip", "--csv", export, "--report", report, "--strict")
        self.assertEqual(data["page"], {"offset": 1, "returned": 1, "limit": 1, "total": 3,
                                        "next_offset": 2, "truncated": True})
        self.assertEqual(data["entries"][0]["fields"], {"progress": 100})
        self.assertEqual(set(data["snapshot"]["meta"]["scope"]["reasons"]), {"pagination", "projection"})
        saved = services.load_snapshot(str(path) + ".gz")
        self.assertEqual(saved["snapshot"]["meta"]["scope"]["status"], "complete")
        self.assertEqual(len(saved["entries"]), 3)
        self.assertIn("mID", saved["entries"][1]["fields"])
        self.assertEqual(len(export.read_text(encoding="utf8").splitlines()), 4)
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["evidence"]["snapshot"], str(path) + ".gz")
        last = self.scan("--offset", "2", "--limit", "1")
        self.assertIsNone(last["page"]["next_offset"])
        self.assertEqual(last["entries"][0]["fields"]["progress"], 36)
        out_of_range = self.scan("--offset", "200", "--limit", "2")
        self.assertEqual(out_of_range["entries"], [])
        self.assertEqual(out_of_range["page"]["total"], 3)

    def test_strict_early_cutoff_is_not_a_full_baseline(self):
        for sort in ([], ["--sort", "progress"]):
            data = self.scan("--top", "2", "--limit", "1", *sort, "--strict", rc=3)
            self.assertEqual((data["status"], data["reason"]), ("INCONCLUSIVE", "limit_reached"))
            self.assertEqual(len(data["entries"]), 1)
            self.assertIsNone(data["page"]["total"])
        self.assertFalse(self.scan("--limit", "1", "--count")["complete"])
        self.assertEqual(self.scan("--limit", "0")["count"], 3)

    def test_strict_missing_dimension_field_and_normal_zero(self):
        for opts, reason in ((["--dim", "994"], "missing_dims"),
                             (["--where", "progess=0"], "missing_fields"),
                             (["--fields", "progess"], "missing_fields"),
                             (["--group-by", "progess"], "missing_fields")):
            with self.subTest(opts=opts):
                data = self.scan(*opts, "--strict", rc=3)
                self.assertEqual((data["status"], data["reason"]), ("INCONCLUSIVE", reason))
                self.assertEqual(self.scan(*opts)["reason"], reason)
        self.assertEqual(self.scan("--where", "progress<0", "--count", "--strict")["count"], 0)

    def test_dotted_keys_and_projection_do_not_mutate_evidence(self):
        path = self.root / "full.json"
        data = self.scan("--machine", "15410", "--fields", "stored.fluid.hydrogen",
                         "--where", "stored.fluid.hydrogen=0", "--strict", "--out", path)
        self.assertEqual(data["entries"][0]["fields"], {"stored": {"fluid.hydrogen": 0}})
        self.assertIn("progress", services.load_snapshot(str(path))["entries"][0]["fields"])
        row = {"fields": {"a": {"b": {"c": 1, "d": 3}}, "a.b.c": 2}}
        self.assertEqual(resolve_field(row, "a.b.c"), 2)
        self.assertEqual(_select_fields(row, {"a.b.c", "a.b.d"})["fields"],
                         {"a.b.c": 2, "a": {"b": {"d": 3}}})
        self.assertEqual(row["fields"]["a"]["b"], {"c": 1, "d": 3})

    def test_invalid_options_fail_before_scan(self):
        with mock.patch.object(services, "scan") as scan:
            for opts in (["--limit", "-1"], ["--top", "-1"], ["--jobs", "0"], ["--offset", "-1"],
                         ["--fields", ",,"], ["--gzip"], ["--box", "1,2,3"], ["--pos", "a,b,c"],
                         ["--machine", " "], ["--group-by", " "], ["--count", "--group-by", "dim"]):
                self.error("scan", "--world", WORLD, *opts)
            self.error("check", "--world", WORLD, "--expect", "progress=>0")
            self.error("check", "--world", WORLD, "--expect-count", "-1")
            self.error("check", "--world", WORLD, "--expect-count", "0", "--require-field", "progress")
            scan.assert_not_called()

    def test_output_paths_cannot_overwrite_other_evidence(self):
        original = self.baseline()
        initial = original.read_bytes()
        link = self.root / "link"
        os.link(original, link)
        for opts in (["scan", "--world", WORLD, "--out", original, "--csv", original],
                     ["scan", "--world", WORLD, "--out", link, "--report", original],
                     ["scan", "--world", WORLD, "--out", original, "--csv", link],
                     ["check", "--snapshot", link, "--report", original],
                     ["diff", "--a", original, "--b", original, "--report", link],
                     ["scan", "--world", original, "--out", original],
                     ["scan", "--world", WORLD, "--gzip", "--out", original, "--report", str(original) + ".gz"]):
            with self.subTest(opts=opts):
                self.error(*opts)
                self.assertEqual(original.read_bytes(), initial)
        self.assertFalse(Path(str(original) + ".gz").exists())


class VerdictTest(CommandTest):
    def test_evidence_count_all_conditions_and_no_vacuous_pass(self):
        report = self.root / "results" / "pass.json"
        result = self.check("--machine", "15410", "--pos", "1,49,1", "--dim", "0", "--expect-count", "1",
                            "--require-field", "max,stored.fluid.hydrogen", "--expect", "progress>0",
                            "--expect", "max=39850", "--report", report)
        self.assertEqual(result, json.loads(report.read_text(encoding="utf-8")))
        self.assertEqual((result["status"], result["exit_code"], result["observations"]["count"]), ("PASS", 0, 1))
        sample, = result["evidence"]["machines"]
        self.assertEqual(sample["values"], {"progress": 29178, "max": 39850, "stored.fluid.hydrogen": 0})
        fail = self.check("--expect", "progress>50", rc=1)
        self.assertEqual(fail["reason"], "expectation_failed")
        self.assertEqual(fail["evidence"]["machines"][0]["pos"], [3, 64, 3])
        self.assertEqual(self.check("--expect-count", "0", rc=1)["reason"], "count_mismatch")
        self.assertEqual(self.check("--where", "progress<0", rc=1)["reason"], "no_match")
        self.assertEqual(self.check("--where", "progress<0", "--expect-count", "0")["status"], "PASS")

    def test_absent_required_field_fails_but_unobservable_values_are_inconclusive(self):
        required = self.check("--require-field", "missing", rc=1)
        self.assertEqual(required["reason"], "required_field_missing")
        self.assertEqual(required["observations"]["missing_required"], 3)
        for opts in (["--expect", "progess>0"], ["--where", "progess>0", "--expect-count", "0"],
                     ["--where", "totalRun<0", "--expect-count", "0"]):
            result = self.check(*opts, rc=3)
            self.assertEqual((result["status"], result["reason"]), ("INCONCLUSIVE", "missing_fields"))
        self.assertEqual(self.check("--dim", "300", "--expect-count", "0", rc=3)["reason"], "missing_dims")

    def test_error_report_is_atomic_and_matches_stderr(self):
        path = self.root / "test" / "verdict.json"
        self.check("--report", path)
        err = self.error("check", "--world", WORLD, "--expect", "bad", "--report", path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((data["status"], data["exit_code"]), ("ERROR", 2))
        self.assertEqual(data["error"], err["error"])
        initial = path.read_bytes()
        with mock.patch("gtnh_save_inspector.cli.protocol.os.replace", side_effect=OSError("busy")):
            err = self.error("check", "--world", WORLD, "--report", path)
        self.assertEqual(err["reason"], "report_write_error")
        self.assertEqual(path.read_bytes(), initial)
        self.assertFalse(list(path.parent.glob(".report-*")))

    def test_snapshot_check_enforces_recorded_scope(self):
        original = self.baseline()
        config.save({"world": "not-read", "profile": "absent"})
        data = self.result("check", "--snapshot", original, "--expect-count", "1", "--dim", "DIM_0",
                           "--machine", "MTEEyeOfHarmony", "--where", "progress>=29178", "--pos", "1,49,1")
        self.assertEqual(data["evidence"]["snapshot"], str(original))
        for extra in (["--dim", "999"], ["--machine", "99999"]):
            self.result("check", "--snapshot", original, "--expect-count", "0", *extra, rc=3)
        self.error("check", "--snapshot", original, "--world", WORLD)
        self.error("check", "--snapshot", original, "--profile", "auto")
        self.error("check", "--snapshot", original, "--all")
        self.error("check", "--snapshot", original, "--fast")
        config.save({})
        limited = self.root / "partial.json"
        self.scan("--out", limited, "--limit", "1")
        result = self.result("check", "--snapshot", limited, "--expect-count", "1", rc=3)
        self.assertEqual(result["reason"], "limit_reached")
        self.scan("--out", limited, "--box", "1,1,1,1,90,1")
        outside = self.result("check", "--snapshot", limited, "--pos", "2,64,2", "--expect-count", "0", rc=3)
        self.assertEqual(outside["reason"], "outside_capture")

    def test_projected_legacy_duplicate_and_malformed_snapshots_are_not_proof(self):
        original = self.baseline()
        projected = self.scan("--fields", "progress")
        path = self.root / "projection.json"
        path.write_text(json.dumps(projected), encoding="utf-8")
        self.result("check", "--snapshot", path, "--expect-count", "3", rc=3)
        for edit, expected in (
            (lambda data: data["snapshot"]["meta"].pop("scope"), "missing_scope"),
            (lambda data: data["snapshot"]["meta"].update(scope={"status": "complete"}), "invalid_scope"),
            (lambda data: data["entries"].__setitem__(0, data["entries"][1]), "duplicate_positions"),
        ):
            path = self.edited(original, edit)
            data = self.result("check", "--snapshot", path, "--expect-count", "3", rc=3)
            self.assertIn(expected, data["scope"]["reasons"])
        path.write_text("{}", encoding="utf-8")
        self.error("check", "--snapshot", path)

    def test_large_integer_display_preserves_exact_comparisons_and_file(self):
        original = self.baseline()
        raw = 2**60 + 1
        path = self.edited(original, lambda data: data["entries"][0]["fields"].update(progress=raw))
        args = ["check", "--snapshot", path, "--machine", "15410", "--expect", "progress=%d" % raw]
        self.assertEqual(self.result(*args)["evidence"]["machines"][0]["values"]["progress"], raw)
        doc = self.result(*args, "--safe-integers", "--report", self.root / "big.json")
        self.assertEqual(doc["evidence"]["machines"][0]["values"]["progress"], str(raw))
        self.assertEqual(json.loads((self.root / "big.json").read_text(encoding="utf8")), doc)
        self.assertEqual(services.load_snapshot(str(path))["entries"][0]["fields"]["progress"], raw)
        self.result(*args, "--expect", "progress=%d" % (raw - 1), rc=1)

    def test_diff_assertions_apply_before_pagination_and_after_ignore(self):
        first = self.baseline()
        def edit(data):
            for row in data["entries"]:
                row["fields"]["progress"] += 1
            data["entries"][-1]["fields"]["max"] += 10
        second = self.edited(first, edit)
        args = ["diff", "--a", first, "--b", second]
        report = self.root / "diff.json"
        fail = self.result(*args, "--limit", "1", "--allow-field", "progress", "--report", report, rc=1)
        self.assertEqual(fail["reason"], "unexpected_changes")
        self.assertEqual(fail["total_changes"], 3)
        self.assertEqual(fail["next_offset"], 1)
        self.assertEqual(len(fail["changes"]), 1)
        self.assertEqual(json.loads(report.read_text(encoding="utf8"))["evidence"]["changes"][0]
                         ["unexpected_fields"], ["max"])
        success = self.result(*args, "--ignore", "max", "--allow-field", "progress", "--max-changes", "3",
                              "--group-by", "status", "--strict")
        self.assertEqual(success["groups"], [{"value": "changed", "count": 3}])
        self.assertNotIn("changes", success)
        late = self.result(*args, "--offset", "2", "--limit", "1", "--max-changes", "2", rc=1)
        self.assertEqual(late["reason"], "too_many_changes")
        self.assertIsNone(late["page"]["next_offset"])
        self.assertEqual(late["changes"][0]["fields"]["max"]["delta"], 10)
        self.assertEqual(self.result(*args, "--machine", "15410")["count"], 1)
        self.assertEqual(self.result(*args, "--count")["count"], 3)
        lines, err = self.invoke(*args, "--jsonl", "--offset", "1")
        self.assertFalse(err)
        self.assertEqual([json.loads(row)["pos"] for row in lines.splitlines()], [[2, 64, 2], [3, 64, 3]])

    def test_diff_nested_masks_only_allow_the_requested_values(self):
        first = self.baseline()
        data = services.load_snapshot(str(first))
        data["entries"][0]["fields"].update(
            extra={"tank": {"amount": 100, "name": "steam"}}, stored={"fluid.hydrogen": 1})
        first.write_text(json.dumps(data), encoding="utf-8")

        def edit(data):
            fields = data["entries"][0]["fields"]
            fields["stored"]["fluid.hydrogen"] += 1
            fields["extra"]["tank"].update(amount=200, name="water")

        second = self.edited(first, edit)
        args = ["diff", "--a", first, "--b", second]
        report = self.root / "nested.json"
        allowed = "stored.fluid.hydrogen,extra.tank.amount"
        self.result(*args, "--allow-field", allowed, "--report", report, rc=1)
        evidence = json.loads(report.read_text(encoding="utf-8"))["evidence"]["changes"][0]
        self.assertEqual(evidence["unexpected_fields"], ["extra.tank.name"])
        self.assertEqual(evidence["fields"]["extra"]["after"]["tank"]["amount"], 200)
        shown = self.result(*args, "--ignore", allowed, "--allow-field", "extra.tank.name")
        self.assertEqual(shown["changes"][0]["fields"], {
            "extra": {"before": {"tank": {"name": "steam"}},
                      "after": {"tank": {"name": "water"}}, "delta": None}})
        self.result(*args, "--allow-field", "extra.tank,stored")
        self.result(*args, "--ignore", allowed, "--ignore", "extra.tank", "--max-changes", "0")
        self.assertEqual(services.load_snapshot(str(first)), data)

    def test_diff_structural_changes_and_incomparable_inputs(self):
        first = self.baseline()
        def remove(data):
            data["entries"].pop()
            data["snapshot"]["meta"]["scope"]["count"] -= 1
            data["snapshot"]["meta"]["scope"]["selection"]["candidates"] -= 1
        second = self.edited(first, remove)
        args = ["diff", "--a", first, "--b", second]
        bad = self.result(*args, "--allow-field", "progress", rc=1)
        self.assertEqual(bad["counts"]["removed"], 1)
        self.scan("--machine", "15410", "--out", second)
        original = self.result(*args)
        self.assertEqual(original["changes"], [])
        self.assertEqual(original["comparison"]["unobserved"]["a_only"], 2)
        for opts in (["--strict"], ["--max-changes", "0"], ["--allow-field", "progress"]):
            data = self.result(*args, *opts, rc=3)
            self.assertEqual(data["status"], "INCONCLUSIVE")
        raw = self.result(*args, "--allow-partial")
        self.assertEqual(raw["counts"]["removed"], 2)
        self.assertTrue(all(change["uncertain"] for change in raw["changes"]))
        self.error(*args, "--strict", "--allow-partial")
        self.error(*args, "--group-by", "bad")
        self.error(*args, "--limit", "-1")


class EvidenceBoundaryTest(CommandTest):
    def test_id_replacement_is_structural_even_if_display_names_match(self):
        from gtnh_save_inspector.live.changes import diff_entries, filter_changes
        from gtnh_save_inspector.cli.watch import change_fields
        # A battery buffer belongs to an all-machines capture. A default
        # multiblock-only scope would independently invalidate this fixture.
        base = self.root / "original.json"
        self.scan("--all", "--out", base)
        data = services.load_snapshot(str(base))
        row = data["entries"][0]
        row["machine"] = "MTEBasicBatteryBuffer"
        row["fields"] = {"mID": 160, "progress": 0}
        base.write_text(json.dumps(data), encoding="utf-8")
        other = self.edited(base, lambda doc: doc["entries"][0]["fields"].update(mID=161))
        for flags in (["--allow-field", "mID"], ["--ignore", "mID", "--max-changes", "0"]):
            result = self.result("diff", "--a", base, "--b", other, *flags, rc=1)
            change, = result["changes"]
            self.assertTrue(change["identity_changed"])
            self.assertEqual((change["machine_id_before"], change["machine_id_after"]), (160, 161))
        first, second = (change_fields(services.load_snapshot(str(path))["entries"][0], {"progress"})
                         for path in (base, other))
        change, = filter_changes(diff_entries([first], [second]), min_delta=5, fields={"progress"})
        self.assertTrue(change["identity_changed"])

    def test_unknown_selectors_and_inconsistent_conditions(self):
        for text in ("MTEEyeOfHarmny", "1541o", " " + "?" * 4):
            result = self.check("--machine", text, "--expect-count", "0", rc=3)
            self.assertEqual(result["reason"], "unknown_machine")
        self.check("--machine", "MTEQuantumComputer", "--expect-count", "0")
        self.error("check", "--world", WORLD, "--where", "machine>5", "--expect-count", "0")
        first, second = self.root / "a.json", self.root / "b.json"
        for path, where in ((first, "progress=29178"), (second, "progress==29178.0")):
            self.scan("--all", "--where", "mID=15410", "--where", where, "--out", path)
        self.result("diff", "--a", first, "--b", second, "--max-changes", "0")
        self.result("check", "--snapshot", first, "--where", "mID=140", "--expect-count", "0", rc=3)
        self.result("check", "--snapshot", first, "--where", "mID=15410", "--where", "progress=29178.0",
                    "--where", "max<0", "--expect-count", "0")

    def test_missing_fields_only_block_rows_not_already_excluded(self):
        full = self.root / "all.json"
        self.scan("--all", "--out", full)
        for a, b in (("mID=15410", "progress>0"), ("progress>0", "mID=15410")):
            filters = ["--where", a, "--where", b]
            summary = self.scan("--all", *filters, "--strict", "--summary")
            self.assertEqual(summary["count"], 1)
            selected = summary["scope"]["selection"]
            self.assertEqual(selected["missing"]["progress"], 1)
            self.assertEqual(selected["unresolved"]["progress"], 0)
            self.result("check", "--snapshot", full, *filters, "--expect-count", "1")
        self.result("check", "--snapshot", full, "--where", "progress>0", "--where", "mID=40",
                    "--expect-count", "0", rc=3)
        typo = self.result("check", "--snapshot", full, "--where", "progess>0", "--where", "mID<0",
                           "--expect-count", "0", rc=3)
        self.assertEqual(typo["reason"], "missing_fields")

    def test_source_tells_explicit_options_from_config(self):
        config.save({"profile": "2.8.4", "world": str(WORLD)})
        self.assertEqual(self.result("check")["option_sources"], {"profile": "config", "world": "config"})
        self.assertEqual(self.result("check", "--profile", "auto")["option_sources"],
                         {"profile": "cli", "world": "config"})
        self.assertEqual(self.scan("--no-config", "--summary")["option_sources"], {"world": "cli"})

    def test_indirect_writes_never_touch_an_unrelated_world_or_settings(self):
        other = self.root / "other-world"
        shutil.copytree(WORLD, other)
        baseline = self.baseline()
        directory = other / "data" / "new"
        self.error("diff", "--a", baseline, "--b", baseline, "--report", directory / "report.json")
        self.error("check", "--snapshot", baseline, "--report", directory / "verdict.json")
        self.error("scan", "--world", WORLD, "--csv", directory / "export.csv")
        self.error("probe", "watch", "--pid", "999999", "--history", directory / "live.jsonl")
        self.error("scan", "--world", WORLD, "--out", self.cfg)
        self.assertFalse(self.cfg.exists())
        with mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(directory / "config.json")):
            self.error("config", "set", "theme", "dark")
        self.assertFalse(directory.exists())

    def test_atomic_csv_and_append_logs_preserve_hard_linked_data(self):
        world = self.root / "copy"
        shutil.copytree(WORLD, world)
        source = world / "level.dat"
        original = source.read_bytes()
        alias = self.root / "alias.csv"
        os.link(source, alias)
        for option in ("--out", "--history"):
            self.error("probe", "watch", "--pid", "999999", option, alias)
            self.assertEqual(source.read_bytes(), original)
        self.result("scan", "--world", world, "--csv", alias, "--count")
        self.assertIn("progress", alias.read_text(encoding="utf8"))
        self.assertEqual(source.read_bytes(), original)
        before = alias.read_bytes()
        with mock.patch("gtnh_save_inspector.export.os.replace", side_effect=OSError("busy")):
            self.error("scan", "--world", world, "--csv", alias)
        self.assertEqual(alias.read_bytes(), before)
        self.assertFalse(list(self.root.glob(".csv-*")))

    def test_a_single_missing_value_survives_snapshot_round_trip(self):
        path = self.root / "selection.json"
        result = self.scan("--where", "totalRun>0", "--out", path)
        self.assertEqual((result["status"], result["exit_code"]), ("PARTIAL", 0))
        scope = services.load_snapshot(str(path))["snapshot"]["meta"]["scope"]
        self.assertEqual(scope["status"], "partial")
        self.assertEqual(scope["missing_fields"], ["totalRun"])
        self.assertEqual(scope["selection"]["missing"], {"totalRun": 1})
        self.result("check", "--snapshot", path, "--expect-count", "2", rc=3)
        report = self.root / "report.json"
        data = self.result("diff", "--a", path, "--b", path, "--report", report, rc=3)
        self.assertEqual(data["reason"], "missing_fields")
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["status"], "INCONCLUSIVE")
        # Older captures could claim completeness despite recording missing values.
        old = self.edited(path, lambda d: d["snapshot"]["meta"]["scope"].update(
            status="complete", missing_fields=[], reasons=[]))
        self.result("diff", "--a", old, "--b", old, "--max-changes", "0", rc=3)

    def test_field_verification_is_independent_of_the_display_page(self):
        for offset in (0, 1, 2):
            data = self.scan("--offset", str(offset), "--limit", "1",
                             "--fields", "totalRun", "--strict", rc=3)
            self.assertEqual(data["reason"], "missing_fields")
            self.assertEqual(data["snapshot"]["meta"]["scope"]["missing_fields"], ["totalRun"])
        report = self.root / "incomplete.json"
        data = self.scan("--fields", "totalRun", "--report", report, rc=3)
        self.assertEqual(data["status"], "INCONCLUSIVE")
        self.assertEqual(json.loads(report.read_text(encoding="utf8"))["exit_code"], 3)

    def test_empty_machine_selection_outside_filtered_snapshot(self):
        path = self.root / "filtered.json"
        for filt in (["--machine", "15410"], ["--all", "--where", "mID=15410"]):
            self.scan(*filt, "--out", path)
            check = self.result("check", "--snapshot", path, "--machine", "140", "--expect-count", "0", rc=3)
            self.assertEqual(check["reason"], "target_not_covered")
            diff = self.result("diff", "--a", path, "--b", path, "--machine", "140", "--max-changes", "0", rc=3)
            self.assertIn("target_not_covered", diff["comparison"]["reasons"])
        self.scan("--all", "--out", path)
        self.result("check", "--snapshot", path, "--machine", "99999", "--expect-count", "0")

    def test_conflicting_positions_cannot_be_filtered_away(self):
        from tests.fixtures.build_fixture import build_region, TILE_ENTITIES
        world = self.root / "duplicate"
        shutil.copytree(WORLD, world)
        first = TILE_ENTITIES[0]
        for mid in (15410, 140):
            rows = [first, dict(first, mProgresstime=0, mID=mid)]
            region = {"Level": {"xPos": 0, "zPos": 0, "TileEntities": (10, rows)}}
            (world / "region" / "r.0.0.mca").write_bytes(build_region(region))
            for filt in (["--machine", "15410"], ["--where", "progress>0"], ["--where", "progress=0"]):
                data = self.result("check", "--world", world, *filt, "--expect-count", "1", rc=3)
                self.assertEqual(data["scope"]["duplicates"], 1)
                self.assertIn("duplicate_positions", data["scope"]["reasons"])
            for cmd in ("show", "dump"):
                err = self.error(cmd, "--world", world, "--dim", "0", "--pos", "1,49,1",
                                 "--strict", rc=3)
                self.assertEqual(err["reason"], "duplicate_positions")

    def test_fractional_positions_unknown_formats_and_output_protection(self):
        original = self.baseline()
        for x, rc in ((1.0, 0), (1.25, 3)):
            path = self.edited(original, lambda data: data["entries"][0].update(pos=[x, 49.0, 1.0]))
            self.result("check", "--snapshot", path, "--pos", "1,49,1", "--expect-count", "1", rc=rc)
            self.result("diff", "--a", original, "--b", path, "--max-changes", "0", rc=rc)
        future = self.edited(original, lambda data: data.update(format=999))
        self.error("diff", "--a", original, "--b", future)
        self.error("check", "--snapshot", future)
        world = self.root / "test-world"
        shutil.copytree(WORLD, world)
        config.save({"world": str(world)})
        for target in (world / "level.dat", world / "region" / "r.0.0.mca", self.cfg):
            previous = target.read_bytes()
            self.error("scan", "--out", target)
            self.assertEqual(target.read_bytes(), previous)
        self.error("check", "--world", world, "--report", world / "test.json")
        self.assertFalse((world / "test.json").exists())


if __name__ == "__main__":
    unittest.main()
