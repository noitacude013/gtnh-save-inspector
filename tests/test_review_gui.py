"""Regression cases for GUI evidence, defaults and live sampler ownership."""

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from gtnh_save_inspector import config
from gtnh_save_inspector.gui import server
from gtnh_save_inspector.live import attach
from tests.fixtures.build_fixture import TILE_ENTITIES, build_region

WORLD = Path(__file__).parent / "fixtures" / "world"


class ReviewGuiTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        settings = mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(self.root / "cfg.json"))
        settings.start()
        self.addCleanup(settings.stop)
        self.app = server.GuiServer(workspace=str(self.root / "workspace"))
        self.addCleanup(self.app.stop)

    def api(self, route, body=None, **params):
        return self.app.handle_api("GET" if body is None else "POST", "/api/" + route,
                                   {k: [str(v)] for k, v in params.items()}, body)[1]

    def request(self, route, **params):
        url = "http://127.0.0.1:%s/api/%s?%s" % (self.app.port, route, urlencode(params))
        request = Request(url, headers={"X-GTNH-Token": self.app.token})
        with urlopen(request, timeout=5) as response:
            return response.read()

    def scan(self, world):
        job = self.app.start_scan_job({"world": str(world), "all": True})["id"]
        self.app._jobs[job]["thread"].join(8)
        state = self.app.get_job(job)
        self.assertEqual(state["status"], "done", state["error"])
        return job

    def test_explicit_default_outside_directory_remains_selectable(self):
        saves = self.root / "saves"
        shutil.copytree(WORLD, saves / "secondary")
        config.save({"world": str(WORLD), "saves": str(saves)})
        listing = self.api("worlds", dir=saves, preferred=WORLD)
        self.assertEqual(listing["preferred"], str(WORLD))
        self.assertEqual(len(listing["worlds"]), 2)
        self.assertIsNone(self.api("worlds", dir=saves, preferred=self.root / "absent")["preferred"])
        self.assertEqual(config.load(), {"world": str(WORLD), "saves": str(saves)})

    def test_bad_preferences_fail_visibly_without_overwrite(self):
        self.app.start()
        path = config.config_path()
        path.write_text("{", encoding="utf8")
        with self.assertRaises(HTTPError) as error:
            self.request("config")
        with error.exception as response:
            self.assertEqual(response.code, 400)
            self.assertTrue(json.loads(response.read())["error"])
        with self.assertRaises(ValueError):
            self.api("config", {"language": "en"})
        self.assertEqual(path.read_text("utf8"), "{")
        job = self.app.start_scan_job({"world": str(WORLD)})["id"]
        self.app._jobs[job]["thread"].join(3)
        self.assertEqual(self.app.get_job(job)["status"], "error")

    def test_download_verifies_revision_and_distinct_comparisons(self):
        self.app.start()
        saved = self.api("export", {"format": "snapshot", "job_id": self.scan(WORLD)})
        path = saved["path"]
        revision = saved["summary"]["revision"]
        self.assertEqual(self.request("download", path=path, revision=revision), Path(path).read_bytes())
        with self.assertRaises(server.ApiError) as raised:
            self.api("diff", {"a": path, "b": path, "require_distinct": True})
        self.assertEqual(raised.exception.status, 409)
        Path(path).write_text("{}", encoding="utf8")
        for query in ({"path": path, "revision": revision}, {"path": path}, {"name": saved["file"]}):
            with self.assertRaises(HTTPError) as error:
                self.request("download", **query)
            with error.exception as response:
                self.assertEqual(response.code, 409)

    def test_scan_capture_time_survives_reverse_export_order(self):
        times = ["2026-12-20T09:00:00+08:00", "2026-12-20T10:00:00+08:00"]
        with mock.patch.object(server, "now_iso", side_effect=times):
            jobs = [self.scan(WORLD), self.scan(WORLD)]
        for job in reversed(jobs):
            self.api("export", {"format": "snapshot", "job_id": job})
        self.assertEqual([item["captured"] for item in self.api("snapshots")["snapshots"]], times)

    def test_duplicate_detail_rejected_and_nonfinite_job_keeps_json_valid(self):
        self.app.start()
        world = self.root / "duplicate"
        shutil.copytree(WORLD, world)
        entities = [dict(TILE_ENTITIES[0], eyeOfHarmonyOutputpityChance=float("nan")),
                    dict(TILE_ENTITIES[0], mProgresstime=30001)]
        (world / "region" / "r.0.0.mca").write_bytes(build_region({
            "Level": {"xPos": 0, "zPos": 0, "TileEntities": (10, entities)}
        }))
        with self.assertRaisesRegex(server.ApiError, "duplicate position"):
            self.api("entry", world=world, dim="overworld", pos="1,49,1")
        raw = self.request("jobs/" + self.scan(world))
        payload = json.loads(raw, parse_constant=self.fail)
        self.assertEqual(payload["status"], "done")
        self.assertEqual(server._browser_numbers([float("inf"), -float("inf")]), [None, None])

    def test_filter_parser_keeps_commas_inside_strings(self):
        self.assertEqual(server._filter_list("""machine!="a,b",a=1,foo='x,y'"""),
                         ['machine!="a,b"', "a=1", "foo='x,y'"])

    def connect(self, **options):
        for context in (mock.patch.object(attach, "stop_flag_path", return_value=self.root / "flag"),
                        mock.patch.object(server, "attach_agent"),
                        mock.patch.object(server, "_cleanup_later"),
                        mock.patch.object(server, "stop_session", return_value=True)):
            context.start()
            self.addCleanup(context.stop)
        self.addCleanup(self.app.stop_live)
        self.app.connect_live({"pid": os.getpid(), "all": True, **options})
        return self.app._live

    def test_consumer_error_requests_stop_and_waits_for_ack(self):
        with mock.patch.object(server, "read_complete", side_effect=ValueError("invalid field")):
            live = self.connect()
            live.thread.join(3)
            self.assertFalse(live.thread.is_alive())
            self.assertEqual(live.state()["error"], "invalid field")
            self.assertEqual(live.state()["status"], "error")
            server.stop_session.assert_called_once_with(live.stop_path, live.out, timeout=0)

    def test_capped_and_reloaded_views_do_not_claim_removals(self):
        with mock.patch.object(server.LiveSession, "_run"):
            live = self.connect(changes=True, max=2)
        row = {"class": "MTEUnknown", "dim": 180, "x": 2, "y": 4, "z": 5, "fields": {"n": 3}}
        previous = [[]]
        live._process({"tick": 1, "machines": [row, dict(row, x=3)]}, [], [], previous)
        live._process({"tick": 2, "machines": [dict(row, fields={"n": 5}), dict(row, x=4)]},
                      [], [], previous)
        self.assertEqual([c["status"] for c in live.state()["changes"]], ["changed"])
        live._process({"status": "no-server"}, [], [], previous)
        live._process({"tick": 3, "machines": [row]}, [], [], previous)
        self.assertEqual(live.state()["changes"], [])

    def test_process_exit_drains_its_last_frame_before_reporting_loss(self):
        row = {"class": "MTEUnknown", "dim": 180, "x": 2, "y": 4, "z": 5, "fields": {"n": 3}}
        with mock.patch.object(server.LiveSession, "_run"):
            live = self.connect(until=["raw.n>0"])
        with mock.patch.object(server, "process_alive", return_value=False), \
                mock.patch.object(server, "read_complete", return_value=([{"tick": 5, "machines": [row]}], 1)) as read:
            live._run()
        self.assertTrue(read.call_args.kwargs["final"])
        self.assertEqual(live.state()["status"], "lost")
        self.assertEqual(live.state()["alert"]["tick"], 5)

    def test_stop_between_polls_drains_pending_alert(self):
        with mock.patch.object(server.LiveSession, "_run"):
            live = self.connect(until=["raw.n>0"])
        row = {"class": "MTEUnknown", "dim": 180, "x": 2, "y": 4, "z": 5, "fields": {"n": 3}}
        frame = {"_session": live.stop_path.name, "tick": 6, "machines": [row]}
        Path(live.out).write_text(json.dumps(frame) + "\n", encoding="utf-8")
        live.stop_event.set()
        live._run()
        self.assertEqual(live.state()["alert"]["tick"], 6)

    def test_stop_after_reader_failure_is_not_requested_twice(self):
        stop_requested = threading.Event()
        confirmed = threading.Event()

        def request(*args, **kwargs):
            stop_requested.set()
            return False

        with mock.patch.object(server, "read_complete", side_effect=ValueError("bad data")), \
                mock.patch.object(server, "stop_acknowledged", side_effect=lambda *_: confirmed.is_set()):
            with mock.patch.object(server.LiveSession, "_run"):
                live = self.connect()
            server.stop_session.side_effect = request
            live.thread = threading.Thread(target=live._run, daemon=True)
            live.thread.start()
            self.assertTrue(stop_requested.wait(3))
            self.assertEqual(self.app.live_state()["status"], "stopping")
            self.assertEqual(self.app.stop_live()["status"], "stopping")
            confirmed.set()
            self.assertEqual(self.app.live_state()["status"], "stopped")
            self.assertEqual(server.stop_session.call_count, 1)

    def test_watch_pins_decoder_retains_match_and_skips_incomplete_deltas(self):
        config.save({"profile": "2.8.4"})
        with mock.patch.object(server.LiveSession, "_run"):
            live = self.connect(changes=True, until=["raw.mProgress>2"])
            config.save({"profile": "2.9.0"})
            self.assertEqual(live.state()["watch"]["profile"], "2.8.4")
            row = {"class": "MTEUnknown", "dim": 180, "x": 2, "y": 4, "z": 5,
                   "fields": {"mProgress": 3}}
            previous = [[]]
            until = server.parse_filters(live.until)
            live._process({"tick": 1, "machines": [row]}, [], until, previous)
            live._process({"tick": 2, "failedDims": [180], "machines": []}, [], until, previous)
            gap = live.state()
            self.assertIn("incomplete_sample", gap["scope"]["reasons"])
            self.assertEqual(gap["changes"], [])
            low = dict(row, fields={"mProgress": 1})
            live._process({"tick": 3, "machines": [low]}, [], until, previous)
            self.assertEqual(live.state()["alert"]["tick"], 1)
            self.assertEqual(live.state()["alert"]["machines"][0]["values"], {"raw.mProgress": 3})
            self.assertEqual(live.state()["changes"][0]["status"], "changed")
