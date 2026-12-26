"""Exercise cancellation and destination changes during GUI exports."""

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from gtnh_save_inspector import config, services
from gtnh_save_inspector.gui import server

FIXTURE = Path(__file__).parent / "fixtures" / "world"


class ExportPublicationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "workspace"
        self.settings = self.root / "settings.json"
        environment = patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(self.settings))
        environment.start()
        self.addCleanup(environment.stop)
        self.app = server.GuiServer(workspace=str(self.workspace))
        self.addCleanup(self.app.stop)

    def post(self, route, **body):
        return self.app.handle_api("POST", "/api/" + route, {}, body)[1]

    def scan(self, **opts):
        return self.post("jobs/scan", world=str(FIXTURE), **opts)["id"]

    def finished(self, job_id, expected="done"):
        worker = self.app._jobs[job_id]["thread"]
        worker.join(12)
        self.assertFalse(worker.is_alive())
        job = self.app.get_job(job_id)
        self.assertEqual(job["status"], expected, job["error"])
        return job

    def test_cancel_during_snapshot_encoding_does_not_publish(self):
        ready, release = threading.Event(), threading.Event()
        original = server.Snapshot.save

        def delayed(snapshot, path):
            original(snapshot, path)
            ready.set()
            if not release.wait(8):
                raise AssertionError("cancel did not arrive")

        with patch.object(server.Snapshot, "save", delayed):
            job_id = self.scan(snapshot=True, snapshot_name="pending")
            try:
                self.assertTrue(ready.wait(8))
                self.assertEqual(self.app._list_snapshots(), [])
                reply = self.post("jobs/" + job_id + "/cancel")
                self.assertEqual(reply["status"], "cancelling")
            finally:
                release.set()
            job = self.finished(job_id, "cancelled")
        self.assertIsNone(job["result"])
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual(self.app._list_snapshots(), [])

    def test_cancel_after_commit_does_not_invalidate_a_saved_result(self):
        job_id = self.scan(snapshot=True, snapshot_name="ready.json.gz")
        job = self.finished(job_id)
        reply = self.post("jobs/" + job_id + "/cancel")
        self.assertEqual(reply["status"], "done")
        saved = job["result"]["snapshot"]
        self.assertTrue(saved["path"].endswith("ready.json.gz"))
        self.assertEqual(self.app._list_snapshots()[0]["revision"], saved["revision"])
        self.assertEqual(len(services.load_snapshot(saved["path"])["entries"]), saved["entries"])

    def test_missing_config_location_is_reserved(self):
        settings = self.workspace / "export.json"
        with patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(settings)):
            job_id = self.scan()
            self.finished(job_id)
            result = self.post("export", job_id=job_id, format="snapshot")
            self.assertEqual(result["file"], "export-1.json")
            self.assertFalse(settings.exists())
            saved = Path(result["path"])
            original = saved.read_bytes()
            self.post("config", theme="dark")
            self.assertEqual(config.load(), {"theme": "dark"})
            self.assertEqual(saved.read_bytes(), original)

    def test_final_name_changes_after_validation_do_not_replace_competing_writer(self):
        # Inject a competing writer between the free-name check and the OS call.
        method = "rename" if os.name == "nt" else "link"
        original = getattr(os, method)
        target = self.workspace / "keep.csv"

        def compete(src, dst):
            if Path(dst) == target:
                target.write_bytes(b"competing writer")
            original(src, dst)

        with server._new_export(str(self.workspace), target.name) as (_, staged):
            Path(staged).write_bytes(b"new export")
            with patch.object(os, method, compete):
                name, path = server._publish_export(str(self.workspace), target.name, staged)
        self.assertEqual(target.read_bytes(), b"competing writer")
        self.assertEqual(name, "keep-1.csv")
        self.assertEqual(Path(path).read_bytes(), b"new export")

    def test_file_created_during_export_is_never_replaced(self):
        job_id = self.scan()
        self.finished(job_id)
        save = server.Snapshot.save
        export = services.export_csv

        for fmt, ext, owner, method, original in (
            ("snapshot", ".json.gz", server.Snapshot, "save", save),
            ("csv", ".csv", services, "export_csv", export),
        ):
            target = self.workspace / ("keep" + ext)

            def race(*args, target=target, original=original):
                with zipfile.ZipFile(target, "w") as backup:
                    backup.write(FIXTURE / "level.dat", arcname="world/level.dat")
                return original(*args)

            with self.subTest(fmt=fmt), patch.object(owner, method, race):
                result = self.post("export", job_id=job_id, format=fmt, name=target.name)
                self.assertEqual(result["file"], "keep-1" + ext)
                self.assertTrue(Path(result["path"]).stat().st_size)
                with zipfile.ZipFile(target) as backup:
                    self.assertEqual(backup.read("world/level.dat"), (FIXTURE / "level.dat").read_bytes())
