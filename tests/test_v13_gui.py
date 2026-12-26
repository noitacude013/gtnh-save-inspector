"""GUI v1.3 evidence, retention, comparison and session regression tests."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from gtnh_save_inspector import config, services
from gtnh_save_inspector.core.snapshot import Snapshot
from gtnh_save_inspector.gui import server
from gtnh_save_inspector.live import attach
from tests.test_gui_live import fake_attach


class GuiReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="gtnh-review-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        environment = mock.patch.dict(os.environ, {
            "GTNH_INSPECTOR_CONFIG": str(self.root / "config.json"),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def start(self, **options):
        self.app = server.GuiServer(workspace=str(self.workspace), **options)
        self.addCleanup(self.app.stop)

    def call(self, route, body=None, **query):
        params = {name: [str(value)] for name, value in query.items()}
        status, payload = self.app.handle_api(
            "POST" if body is not None else "GET", "/api/" + route, params, body
        )
        self.assertEqual(status, 200)
        return payload

    @staticmethod
    def snapshot(path, value=0, dim="PERSONAL_DIM_180", repeat=1):
        entry = {
            "dim": dim, "pos": [-8, 64, 3], "machine": "MTEReview",
            "fields": {"tank": {"amount": value}},
        }
        Snapshot(source="fixture", world_name="fixture", entries=[entry] * repeat).save(str(path))

    def test_no_config_disposes_only_settings_and_keeps_manual_exports(self):
        from gtnh_save_inspector.cli.main import main

        saved = {"snapshot_dir": str(self.root / "saved-dir"), "language": "zh"}
        config.save(saved)
        workspace = config.workspace_path()
        exports = {}

        def use_gui(app, open_browser):
            self.app = app
            try:
                self.assertFalse(open_browser)
                self.assertEqual(config.load(), {})
                self.assertEqual(Path(app.workspace), workspace)
                config.save({"language": "en"})
                job = {"status": "done", "result": services.scan(str(Path(__file__).parent / "fixtures/world"))}
                with mock.patch.object(app, "get_job", return_value=job):
                    for fmt in ("csv", "snapshot"):
                        reply = self.call("export", {"job_id": "example", "format": fmt})
                        exports[fmt] = Path(reply["path"])
            finally:
                app.stop()

        with mock.patch.object(server, "run_browser", side_effect=use_gui):
            self.assertEqual(main(["gui", "--no-config", "--browser", "--no-open"]), 0)
        self.assertEqual(config.load(), saved)
        for path in exports.values():
            self.assertEqual(path.parent, workspace)
            self.assertGreater(path.stat().st_size, 0)
        self.app = server.GuiServer()
        self.addCleanup(self.app.stop)
        self.assertEqual(len(self.call("snapshots")["snapshots"]), 1)
        self.assertEqual(len(services.load_snapshot(str(exports["snapshot"]))["entries"]), 3)

    def test_multiple_games_do_not_replace_a_watch_on_auto(self):
        self.start()
        with mock.patch("gtnh_save_inspector.live.findgame.find_games",
                        return_value=[{"pid": 11}, {"pid": 22}]), \
                mock.patch.object(self.app, "_stop_watch") as stop:
            with self.assertRaisesRegex(server.ApiError, "11, 22"):
                self.app.connect_live({"pid": "auto"})
            self.assertEqual(self.app._resolve_pid("22"), 22)
            stop.assert_not_called()

    def test_export_directories_cannot_create_paths_inside_worlds(self):
        world = self.root / "sample-world"
        world.mkdir()
        (world / "level.dat").write_bytes(b"fixture")
        output = world / "new" / "exports"
        with self.assertRaisesRegex(ValueError, "outside"):
            server.GuiServer(workspace=str(output))
        self.start()
        config.save({"snapshot_dir": str(output), "csv_dir": str(output)})
        for fmt in ("snapshot", "csv"):
            with self.assertRaisesRegex(server.ApiError, "outside"):
                self.app._export_dir(fmt)
        self.assertEqual(list(world.iterdir()), [world / "level.dat"])

    def test_workspace_retains_saved_results_and_previews_only_temporary_sessions(self):
        preserved = [
            "snapshot-before.json", "export.json.gz", "live-1.json", "probe-test.json",
            "inspect-machine.csv", "export-run.csv", "inspect-notes.txt", "readme.md",
            "probe-history.jsonl", "inspect-custom.jsonl.log", "probe-123-456.jsonl",
        ]
        for name in preserved:
            (self.workspace / name).write_text("persistent", encoding="utf-8")
        for index in range(110):
            name = "probe-12345-%d.jsonl" % (1700000000000000000 + index)
            (self.workspace / name).write_text("temp")
        with mock.patch.object(server, "process_alive", return_value=False):
            self.start()
            self.assertEqual(len(list(self.workspace.glob("probe-12345-*.jsonl"))), 100)
            for suffix in (".jsonl", ".jsonl.log"):
                (self.workspace / ("inspect-12345-1700000000000001000" + suffix)).write_text("temp")
            preview = self.call("workspace")
            self.assertEqual(preview["candidates"], 102)
            self.assertEqual(preview["counts"]["snapshots"], 4)
            self.assertEqual(preview["counts"]["exports"], 2)
            self.assertEqual(preview["counts"]["inspect"], 1)
            self.assertEqual(preview["counts"]["logs"], 1)
            self.assertEqual(preview["removed"], 0)
            added = self.workspace / "probe-12345-1700000000000001100.jsonl"
            added.write_text("a new session")
            with self.assertRaises(server.ApiError) as stale:
                self.call("workspace/clean", {"keep": 0, "revision": preview["revision"]})
            self.assertEqual(stale.exception.status, 409)
            self.assertTrue(added.exists())
            current = self.call("workspace")
            self.assertEqual(current["candidates"], 103)
            cleaned = self.call("workspace/clean", {"keep": 0, "revision": current["revision"]})
            self.assertEqual(cleaned["removed"], 103)
            self.assertEqual(self.call("workspace/clean", {"keep": 0})["removed"], 0)
        self.assertEqual(set(os.listdir(self.workspace)), set(preserved))
        for name in preserved:
            self.assertEqual((self.workspace / name).read_text(), "persistent")

    def test_workspace_protects_sibling_sessions_and_registered_legacy_names(self):
        self.start()
        registered = self.workspace / "probe-2147483647-1700000000000000000.jsonl"
        self.snapshot(registered)
        self.call("snapshots/import", {"path": str(registered)})
        name = "inspect-%d-1700000000000009911.jsonl" % os.getpid()
        for path in (name, name + ".log"):
            (self.workspace / path).write_text("another GUI")
        preview = self.call("workspace")
        self.assertEqual(preview["counts"]["active"], 2)
        self.assertEqual(preview["candidates"], 0)
        self.assertTrue(registered.exists())

    def test_concurrent_exports_never_overwrite_the_same_file(self):
        self.start()
        job = {"status": "done", "result": {
            "world": {"path": "fixture", "name": "fixture"}, "entries": [],
        }}
        original_save = Snapshot.save
        original_csv = services.export_csv
        barrier = threading.Barrier(2, timeout=5)

        def save_snapshot(snapshot, path):
            barrier.wait()
            original_save(snapshot, path)

        def save_csv(entries, path):
            barrier.wait()
            return original_csv(entries, path)

        with mock.patch.object(self.app, "get_job", return_value=job), \
                mock.patch.object(Snapshot, "save", save_snapshot), \
                mock.patch.object(services, "export_csv", save_csv), \
                ThreadPoolExecutor(max_workers=2) as pool:
            for fmt, suffix in (("snapshot", ".json.gz"), ("csv", ".csv")):
                with self.subTest(fmt=fmt):
                    body = {"job_id": "job", "format": fmt, "name": "saved" + suffix}
                    pending = [pool.submit(self.call, "export", body) for _ in range(2)]
                    files = {task.result()["file"] for task in pending}
                    self.assertEqual(files, {"saved" + suffix, "saved-1" + suffix})
                    self.assertTrue(all((self.workspace / name).stat().st_size for name in files))

    def test_interrupted_export_cleans_only_its_own_reservation(self):
        target = self.workspace / "keep.json"
        target.write_text("existing", encoding="utf-8")
        with self.assertRaises(OSError):
            with server._new_export(str(self.workspace), target.name) as (name, path):
                self.assertEqual(name, "keep-1.json")
                Path(path).write_text("partial", encoding="utf-8")
                raise OSError("write failed")
        self.assertEqual(list(self.workspace.iterdir()), [target])
        self.assertEqual(target.read_text(encoding="utf-8"), "existing")

    def test_snapshot_discovery_and_lazy_detail_use_same_version(self):
        custom = self.root / "export directory"
        custom.mkdir()
        config.save({"snapshot_dir": str(custom)})
        a = self.workspace / "old.json"
        b = custom / "new.json.gz"
        self.snapshot(a, value=2**62)
        self.snapshot(b, value=2**62 + 1, dim="DIM_180")
        self.start()
        summaries = self.call("snapshots")["snapshots"]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(item["managed"] for item in summaries))
        diff = self.call("diff", {"a": str(a), "b": str(b)})
        self.assertEqual(len(diff["changes"]), 1)
        self.assertEqual(diff["comparison"]["status"], "unknown")
        before = self.call("snapshots/entry", path=a, dim="DIM_180", pos="-8,64,3",
                           revision=diff["revisions"]["a"])["entry"]
        self.assertEqual(before["fields"]["tank"]["amount"], 2**62)
        missing = self.call("snapshots/entry", path=b, dim="DIM_180", pos="0,0,0")
        self.assertIsNone(missing["entry"])
        self.snapshot(a, value=5)
        with self.assertRaises(server.ApiError) as stale:
            self.call("snapshots/entry", path=a, dim=180, pos="-8,64,3",
                      revision=diff["revisions"]["a"])
        self.assertEqual(stale.exception.status, 409)
        with self.assertRaises(server.ApiError) as mismatch:
            self.call("diff", {"a": str(a), "b": str(b), "a_revision": diff["revisions"]["a"]})
        self.assertEqual(mismatch.exception.status, 409)
        updated = self.call("snapshots")["snapshots"]
        self.assertNotEqual({item["revision"] for item in summaries},
                            {item["revision"] for item in updated})

    def test_historical_detail_rejects_ambiguous_or_unregistered_sources(self):
        self.start()
        path = self.root / "external.json"
        self.snapshot(path, repeat=2)
        with self.assertRaises(server.ApiError) as failure:
            self.call("snapshots/entry", path=path, dim=180, pos="-8,64,3")
        self.assertEqual(failure.exception.status, 404)
        self.call("snapshots/import", {"path": str(path)})
        self.assertFalse(self.call("snapshots")["snapshots"][0]["managed"])
        for position in ["invalid", "0,1", "-8,64,3"]:
            with self.subTest(position=position), self.assertRaises(server.ApiError):
                self.call("snapshots/entry", path=path, dim=180, pos=position)

    def test_report_is_display_only_and_never_opens_referenced_files(self):
        self.start()
        path = self.root / "report.json"
        snapshot = self.root / "must-not-open.json"
        report = {
            "report_format": 1, "command": "probe watch", "status": "FAIL",
            "reason": "unmatched", "exit_code": 1, "observations": {"samples": 4},
            "evidence": {"snapshot": str(snapshot), "history": "/unused"},
        }
        path.write_text(json.dumps(report), encoding="utf-8")
        with mock.patch.object(services, "snapshot_summary", wraps=services.snapshot_summary) as load:
            result = self.call("snapshots/import", {"path": str(path)})
        self.assertEqual(result["report"], report)
        load.assert_called_once_with(services.normalize_path(path))
        self.assertEqual(self.call("snapshots")["snapshots"], [])
        report["report_format"] = 200
        path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaises(server.ApiError):
            self.call("snapshots/import", {"path": str(path)})

    def test_explicit_session_profile_does_not_overwrite_preferences(self):
        config.save({"profile": "2.8.4"})
        for override, expected in [(None, "2.8.4"), ("auto", ""), ("2.9.0", "2.9.0")]:
            with self.subTest(override=override):
                self.start(profile_override=override)
                self.assertEqual(self.app._effective_pack(), expected)
                self.assertEqual(self.call("machines")["profile"], expected)
                self.assertEqual(self.call("config")["config"]["profile"], "2.8.4")

    def test_snapshot_order_uses_capture_instants_then_file_mtime_for_old_ties(self):
        self.start()
        names = ["before.json", "after.json", "later.json", "last.json"]
        timestamps = ["2026-06-01T10:00:00+08:00", "2026-06-01T10:00:00+08:00",
                      "2026-06-01T02:00:00.000001Z", "2026-06-01T03:00:00Z"]
        for index, (name, timestamp) in enumerate(zip(names, timestamps)):
            path = self.workspace / name
            Snapshot(source="fixture", captured=timestamp).save(str(path))
            modified = 1700000000 + [10, 20, 5, 0][index]
            os.utime(path, (modified, modified))
        for _ in range(2):  # cached and uncached
            snapshots = self.call("snapshots")["snapshots"]
            self.assertEqual([Path(item["path"]).name for item in snapshots], names)

    def test_default_pid_accepts_cli_auto_and_rejects_invalid_values(self):
        self.start()
        settings = self.call("config", {"pid": "auto", "csv_dir": "my-exports"})["config"]
        self.assertEqual(settings["pid"], "auto")
        self.assertEqual(settings["csv_dir"], os.path.abspath("my-exports"))
        for value in [0, -1, 2**31, "bad", True]:
            with self.subTest(pid=value), self.assertRaises(server.ApiError):
                self.call("config", {"pid": value})
        self.assertEqual(self.call("config")["config"]["pid"], "auto")
        self.assertEqual(self.call("config", {"pid": "123"})["config"]["pid"], 123)

    def test_filtered_duplicates_do_not_alert_and_stopped_frame_can_be_saved(self):
        self.start()
        with mock.patch.object(attach, "stop_flag_path", return_value=self.root / "probe.stop"), \
                mock.patch.object(server, "attach_agent", fake_attach), \
                mock.patch.object(server, "_cleanup_later"), \
                mock.patch.object(server.LiveSession, "_run", return_value=None):
            try:
                filters = ["raw.mUpdate>0"]
                options = {"pid": os.getpid(), "all": True, "where": filters, "until": filters}
                self.call("probe/connect", options)
                live = self.app._live
                rules = server.parse_filters(filters)
                row = {"class": "MTEUnknown", "dim": 180, "x": 1, "y": 2, "z": 3,
                       "fields": {"mUpdate": 1}}
                machines = [row, dict(row, fields={"mUpdate": 0})]
                live._process({"tick": 42, "machines": machines}, rules, rules, [[]])
                displayed = self.call("probe/state")
                self.assertEqual(len(displayed["entries"]), 1)
                self.assertIn("duplicate_positions", displayed["scope"]["reasons"])
                self.assertIsNone(displayed["alert"])

                # The sampler advances before the browser asks to save tick 42.
                machines.append(dict(row, x=4))
                live._process({"tick": 43, "machines": machines}, rules, rules, [[]])
                request = {"frame_id": displayed["frame_id"]}
                saved = self.call("probe/save", request)
                self.assertEqual(saved["meta"]["scope"], displayed["scope"])
                stopped = self.call("probe/stop", {})
                self.assertEqual(stopped["alert"]["count"], 1)
                self.assertEqual(stopped["alert"]["machines"][0]["pos"], [4, 2, 3])
                self.assertEqual(self.call("probe/state")["status"], "disconnected")
                final_request = {"frame_id": stopped["frame_id"]}
                saved = self.call("probe/save", final_request)
                self.assertEqual(saved["meta"]["scope"]["tick"], 43)
                with self.assertRaises(server.ApiError) as stale:
                    self.call("probe/save", request)
                self.assertEqual(stale.exception.status, 409)
                self.call("probe/connect", options)
                with self.assertRaises(server.ApiError):
                    self.call("probe/save", final_request)
            finally:
                self.app.stop_live()

    def test_live_scope_saved_with_original_sample_and_explicit_limit(self):
        self.start()
        with mock.patch.object(attach, "stop_flag_path", return_value=self.root / "probe.stop"), \
                mock.patch.object(server, "attach_agent", fake_attach), \
                mock.patch.object(server, "_cleanup_later"):
            try:
                self.call("probe/connect", {
                    "pid": os.getpid(), "all": True, "dims": ["PERSONAL_DIM_180"],
                    "machine": "15410",
                    "where": ["extra.mUpdate>0"], "until": ["extra.mUpdate>10"], "max": 1,
                })
                deadline = time.monotonic() + 5
                state = self.call("probe/state")
                while not state.get("samples") and time.monotonic() < deadline:
                    time.sleep(0.02)
                    state = self.call("probe/state")
                scope = state["scope"]
                self.assertEqual(scope["status"], "partial")
                self.assertIn("sample_limit", scope["reasons"])
                self.assertEqual(scope["dims"], ["180"])
                self.assertEqual(scope["machine"], "15410")
                self.assertEqual(scope["selection"]["candidates"], 1)
                self.assertEqual(scope["until_selection"]["candidates"], 1)
                self.assertEqual(state["watch"]["max"], 1)
                self.assertEqual(state["watch"]["dims"], [180])
                saved = self.call("probe/save", {})
                self.assertEqual(saved["meta"]["scope"], scope)
                before = self.workspace / "before.json"
                self.snapshot(before)
                params = {"a": str(before), "b": saved["path"]}
                self.assertFalse(self.call("diff", params)["changes"])
                changes = self.call("diff", dict(params, allow_partial=True))["changes"]
                self.assertEqual(len(changes), 2)
                self.assertTrue(all(item["uncertain"] for item in changes))
            finally:
                self.app.stop_live()
