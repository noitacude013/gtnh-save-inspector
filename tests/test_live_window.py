"""Watch boundaries and identity across JVM-side selection."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gtnh_save_inspector import services
from gtnh_save_inspector.core.snapshot import Snapshot, assess_snapshot, load
from gtnh_save_inspector.live import sampler
from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.live.convert import machine_to_entry
from gtnh_save_inspector.live.evidence import valid_matches


class WatchWindowTest(unittest.TestCase):
    def test_slow_consumer_drains_only_bytes_ready_at_deadline(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sampler, "time") as clock, \
                patch.object(sampler.threading, "Timer") as timer:
            path = Path(folder) / "watch.jsonl"
            clock.monotonic.return_value = 5
            clock.time.return_value = 100
            path.write_bytes(b'{"_session":"mine","tick":1}\n')
            stopped = []
            rows = sampler.follow_samples(path, session="mine", timeout_s=1,
                                          on_deadline=lambda: stopped.append(True))
            self.assertEqual(next(rows)["tick"], 1)
            with path.open("ab") as out:
                out.write(b'{"_session":"mine","tick":2}\n{"_session":"mine","tick":')
                out.flush()
                # The consumer is busy with frame 1 while the timer expires.
                timer.call_args.args[1]()
                self.assertEqual(stopped, [True])
                out.write(b'3}\n{"_session":"mine","tick":4}\n')
            clock.monotonic.return_value = 7
            self.assertEqual(list(rows), [{"tick": 2}, {"status": "incomplete_sample"}])
            timer.return_value.cancel.assert_called_once()

    def test_late_timer_cannot_admit_post_deadline_agent_time(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sampler, "time") as clock, \
                patch.object(sampler.threading, "Timer"):
            clock.monotonic.return_value = 5
            clock.time.return_value = 100
            path = Path(folder) / "watch.jsonl"
            path.write_bytes(b'{"time":100000}\n')
            rows = sampler.follow_samples(path, timeout_s=1)
            self.assertEqual(next(rows)["time"], 100000)
            with path.open("ab") as out:
                out.write(b'{"time":100999}\n{"time":101001}\n')
            clock.monotonic.return_value = 7
            self.assertEqual(list(rows), [{"time": 100999}])

    def test_legacy_rows_and_new_conflict_markers_survive_snapshot_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            for conflict in (False, True):
                machine = dict(dim=180, x=104, y=49, z=104, mID=15410, fields={})
                if conflict:
                    machine["duplicatePosition"] = True
                rows = [machine_to_entry(machine)]
                meta = services.live_metadata(sample={"machines": [machine], "count": 1},
                                              candidates=rows, entries=rows)
                out = Path(folder) / "sample.json.gz"
                Snapshot(source="live:1", entries=rows, meta=meta).save(out, compact=True)
                payload = load(out)
                scope = assess_snapshot(payload)
                self.assertEqual("duplicate_positions" in scope["reasons"], conflict)
                self.assertEqual(scope["duplicates"], int(conflict))
                saved = payload["entries"]
                self.assertEqual(valid_matches(saved, saved), [] if conflict else saved)

    @unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
    def test_agent_marks_filtered_or_capped_conflicts_but_keeps_unrelated_hits(self):
        jar, _ = default_artifact_paths()
        fixtures = Path(__file__).resolve().parent / "fixtures"
        opts = dict(check=True, capture_output=True, text=True, timeout=40,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["javac", "--release", "11", "-cp", str(jar), "-d", folder,
                            str(fixtures / "ProbeReview.java"), str(fixtures / "ProbePositions.java"),
                            str(fixtures / "live" / "BaseMetaTileEntity.java")], **opts)
            result = subprocess.run(["java", "-cp", os.pathsep.join((folder, str(jar))),
                                     "ProbePositions"], **opts)
        frames = list(map(json.loads, result.stdout.splitlines()))
        self.assertEqual([f["count"] for f in frames], [3, 2, 1])
        for frame in frames:
            rows = list(map(machine_to_entry, frame["machines"]))
            scope = services.live_metadata(sample=frame, candidates=rows, entries=rows)["scope"]
            self.assertEqual(scope["duplicates"], 1)
            self.assertIn("duplicate_positions", scope["reasons"])
            self.assertEqual(valid_matches(rows, rows[:1]), [])
            self.assertEqual(valid_matches(rows, rows), rows[1:2])
