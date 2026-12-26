"""Probe precision, identity and data-quality regressions from the v1.3 review."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from gtnh_save_inspector.live.attach import AGENT_JAR_NAME
from gtnh_save_inspector.live.changes import diff_entries, filter_changes
from gtnh_save_inspector.live.convert import agent_filter, machine_to_entry
from gtnh_save_inspector.live.sampler import read_complete, read_samples
from gtnh_save_inspector.machines import registry


class ReviewLiveTest(unittest.TestCase):
    def test_resume_after_foreign_frames_and_a_partial_utf8_line(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "frames.jsonl"
            other = b'{"_session":"foreign","tick":1}\n'
            first = b'{"_session":"mine","tick":2}\n'
            prefix = other + first + other
            last = '{"_session":"mine","label":"机器"}\n'.encode("utf8")
            log.write_bytes(prefix + last[:-5])
            rows, offset = read_complete(log, session="mine")
            self.assertEqual(rows, [{"tick": 2}])
            self.assertEqual(offset, len(prefix))
            self.assertEqual(read_complete(log, offset, session="mine"), ([], offset))
            with log.open("ab") as handle:
                handle.write(last[-5:])
            rows, end = read_complete(log, offset, session="mine")
            self.assertEqual(rows, [{"label": "机器"}])
            self.assertEqual(end, log.stat().st_size)
            self.assertEqual(read_complete(log, end, session="mine"), ([], end))

    def test_matching_preserves_distinct_class_spellings(self):
        for profile in [None, *registry().profiles]:
            with self.subTest(profile=profile):
                for mid, token in [(799, "MTEMassFabricator"), (461, "MTEMassfabricator")]:
                    machine = (profile or registry().default()).machine_for_id(mid)
                    self.assertEqual(agent_filter(token, profile), "=" + machine.class_name)
                with self.assertRaisesRegex(ValueError, "ambiguous machine"):
                    agent_filter("mtemassfabricator", profile)

    def test_registry_prefers_matching_id_and_class_across_packs(self):
        catalog = registry()
        profile = catalog.profile_named("2.8.4")
        for mid, machine in profile._machines.items():
            if machine.factory or not machine.class_name:
                continue
            with self.subTest(mid=mid):
                resolved, _ = catalog.resolve_live(machine.class_name, {"mID": mid})
                self.assertEqual(resolved.class_name, machine.class_name)
                self.assertIn(mid, resolved.ids)

    def test_untagged_legacy_rows_are_not_current_session_data(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "mixed.jsonl"
            records = [{"tick": 1}, {"tick": 2, "_session": "mine"}, {"status": "stopped"}]
            log.write_text("".join(json.dumps(row) + "\n" for row in records), "utf8")
            self.assertEqual(read_samples(log, session="mine"), [{"tick": 2}])
            self.assertEqual(read_samples(log), records)

    def test_nonfinite_measurement_is_not_a_valid_value(self):
        entry = machine_to_entry({"class": "MTEUnknown", "fields": {"bad": float("inf")}})
        self.assertIsNone(entry["fields"]["raw"]["bad"])
        self.assertIn("raw.bad", entry["invalid_fields"])

    def test_min_delta_never_discards_boolean_state(self):
        def row(active):
            return {"dim": "DIM_1", "pos": [1, 2, 3], "machine": "MTE", "fields": {"active": active}}

        live = diff_entries([row(True)], [row(False)])
        self.assertIsNone(live[0]["fields"]["active"]["delta"])
        self.assertEqual(filter_changes(live, min_delta=2), live)
        # An older recording can already carry a numeric delta for a bool.
        changes = [{"status": "changed", "fields": {
            "active": {"before": True, "after": False, "delta": -1},
            "progress": {"before": 2, "after": 3, "delta": 1},
        }}]
        result = filter_changes(changes, min_delta=2)
        self.assertEqual(list(result[0]["fields"]), ["active"])

    @unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
    def test_deployed_agent_in_disposable_jvm(self):
        tests = Path(__file__).resolve().parent
        jar = tests.parent / "gtnh_save_inspector" / "live" / "agent" / AGENT_JAR_NAME
        opts = dict(check=True, capture_output=True, text=True, timeout=40,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run(["javac", "--release", "11", "-encoding", "UTF-8", "-cp", str(jar),
                            "-d", temp, str(tests / "fixtures" / "ProbeReview.java")], **opts)
            result = subprocess.run(["java", "-cp", os.pathsep.join((temp, str(jar))),
                                     "ProbeReview"], **opts)
        frame, summary, inventory, numbers = map(json.loads, result.stdout.splitlines())
        self.assertEqual(frame["failedDims"], [93])
        # Dim 180 is loaded but empty, 93 failed to read, only -1 and 999 are absent.
        self.assertEqual(frame["missingDims"], [-1, 999])
        self.assertEqual(summary["worlds"][0], {"dim": 93, "incomplete": True})
        self.assertEqual(summary["worlds"][1]["tes"], 0)
        self.assertEqual(inventory["itemCount"], 3_000_000_000)
        # Protocol 21 preserves the original positions and distinguishes
        # non-finite readings from genuinely absent elements.
        self.assertEqual(numbers, [{"$invalidNumber": True}, 1, {"$invalidNumber": True}])
