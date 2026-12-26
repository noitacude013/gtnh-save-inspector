"""Reproduce CLI false positives with saved rows and a disposable Java process."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.live.convert import matches_live_machine, runtime_names_complete
from tests.test_v132_live import LiveProbeCase, frame, machine, read


def eye():
    name = "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony"
    return {**machine(), "class": name.split(".")[-1], "fullClass": name}


class LiveReplayTest(LiveProbeCase):
    def compare(self, path, *options, rc=3):
        return self.result("diff", "--a", path, "--b", path, "--max-changes", 0, *options, rc=rc)

    def test_n01_union_hit_by_id_cannot_be_replayed_as_a_class_fragment(self):
        self.frames = [frame(eye())]
        for fragment in ("tectech", "multi", "TE", "EyeOf", "mte"):
            with self.subTest(fragment=fragment):
                selector = "15410," + fragment
                self.probe("--machine", selector)
                saved = read(self.snapshot)["entries"]
                self.assertTrue(runtime_names_complete(saved))
                self.assertFalse(matches_live_machine(saved[0], fragment))
                self.result("check", "--snapshot", self.snapshot, "--machine", fragment,
                            "--expect-count", 1, rc=3)
                self.compare(self.snapshot, "--machine", fragment)
                for positive in ("15410", selector):
                    self.result("check", "--snapshot", self.snapshot, "--machine", positive,
                                "--expect-count", 1)

    def test_n01_full_capture_uses_jvm_prefix_suffix_and_exact_registration(self):
        self.frames = [frame(eye())]
        self.probe("--machine", "all")
        for name in ("MTE", "EyeOfHarmony", "multi.MTEEyeOfHarmony", eye()["fullClass"],
                     "MTEEyeOfHarmony", "mteeyeofharmony", "15410", "multiblock"):
            with self.subTest(name=name):
                self.result("check", "--snapshot", self.snapshot, "--machine", name, "--expect-count", 1)
                self.compare(self.snapshot, "--machine", name, rc=0)
        for name in ("tectech", "multi", "EyeOf", "TE", "mte"):
            self.result("check", "--snapshot", self.snapshot, "--machine", name, "--expect-count", 1, rc=3)

    def test_n01_legacy_capture_cannot_assert_runtime_coverage(self):
        self.assertFalse(runtime_names_complete([]))
        self.frames = [frame(eye())]
        self.probe("--machine", "15410,tectech,MTE")

        def legacy(data):
            row = data["entries"][0]
            row.pop("runtime_class")
            row.pop("runtime_full_class")
            data["snapshot"]["meta"]["scope"]["runtime_names_complete"] = True

        path = self.edited(self.snapshot, legacy)
        self.result("check", "--snapshot", path, "--machine", "15410", "--expect-count", 1)
        for selector in ("tectech", "MTE"):
            self.result("check", "--snapshot", path, "--machine", selector, "--expect-count", 1, rc=3)
            self.compare(path, "--machine", selector)

    def test_c02_continued_changes_remain_visible_after_a_gap(self):
        self.frames = [frame(machine(progress=1)), {"status": "no-server"},
                       frame(machine(progress=2)), frame(machine(progress=3))]
        data, report = self.probe("--machine", "15410", "--changes", samples=3, rc=3)
        self.assertEqual(report["reason"], "incomplete_sample")
        self.assertIn("incomplete_sample", data[-1]["scope"]["reasons"])
        self.assertEqual(data[-1]["changes"][0]["fields"]["progress"]["delta"], 1)

    def test_c05_live_rows_and_frames_distinguish_text_from_large_integers(self):
        counter = (1 << 60) + 1
        self.frames = [frame(machine(progress=counter))]
        history = self.root / "history.jsonl"
        data, _ = self.probe("--machine", "15410", "--history", history, "--safe-integers")
        for doc in (data, read(history)):
            self.assertIn(["machines", 0, "fields", "progress"], doc["integer_paths"])
        dump, _ = self.probe("--machine", "15410", "--safe-integers", mode="dump")
        self.assertIn(["fields", "progress"], dump[0]["integer_paths"])
        self.assertEqual(read(self.snapshot)["entries"][0]["fields"]["progress"], counter)

    def test_a12_saved_registered_name_and_profile_must_agree_with_evidence(self):
        for sample in (machine(), eye()):
            self.frames = [frame(sample)]
            self.probe("--machine", "15410", "--profile", "2.8.4")
            self.compare(self.snapshot, rc=0)
            for name in ("MTEQuantumComputer", "hatch,MTEQuantumComputer"):
                path = self.edited(self.snapshot, lambda data: data["snapshot"]["meta"]["scope"].update(
                    machine=name))
                report = self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
                self.assertIn("scope_conflict", report["scope"]["reasons"])
                self.compare(path)
            path = self.edited(self.snapshot, lambda data: data["snapshot"]["meta"].update(profile="2.9.0"))
            self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
            self.compare(path)

    def test_a12_binary_name_must_agree_with_simple_name_and_registration(self):
        self.frames = [frame(eye())]
        self.probe("--machine", "15410")
        for edit in ({"runtime_class": "Harmony"}, {
                "runtime_class": "MTEQuantumComputer",
                "runtime_full_class": "tectech.thing.metaTileEntity.multi.MTEQuantumComputer"}):
            path = self.edited(self.snapshot, lambda data: data["entries"][0].update(edit))
            self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
            self.compare(path)

    def test_a12_default_live_scope_cannot_claim_a_hatch(self):
        self.frames = [frame(machine(91))]
        self.probe("--all")
        self.compare(self.snapshot, rc=0)
        for selector in ("", "GTMultiblock"):
            path = self.edited(self.snapshot, lambda data: data["snapshot"]["meta"]["scope"].update(
                machine=selector, include_fallback=False))
            report = self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
            self.assertIn("scope_conflict", report["scope"]["reasons"])
            self.compare(path)

    @unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
    def test_a09_c02_embedded_agent_read_failures_and_repeated_disconnects(self):
        jar, _ = default_artifact_paths()
        fixtures = Path(__file__).resolve().parent / "fixtures"
        options = dict(check=True, capture_output=True, encoding="utf8", timeout=40,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        subprocess.run(["javac", "--release", "11", "-cp", str(jar), "-d", str(self.root),
                        *(str(fixtures / name) for name in ("ProbeReview.java", "ProbeEvidence.java",
                                                            "live/BaseMetaTileEntity.java"))], **options)
        (self.root / "ProbeEvidence$Missing.class").unlink()
        output = subprocess.run(["java", "-cp", os.pathsep.join((str(self.root), str(jar))),
                                 "ProbeEvidence"], **options)
        empty, normal, broken, mixed, *sequence = map(json.loads, output.stdout.splitlines())
        for sample, count in ((empty, 0), (normal, 64)):
            self.frames = [sample]
            expect = "inventory.itemCount=%d" % count
            self.probe("--machine", "15410", "--until", expect, "--require-match")
            self.result("check", "--snapshot", self.snapshot, "--expect", expect)
            self.compare(self.snapshot, rc=0)
        for sample in (broken, mixed):
            self.frames = [sample]
            inventory = sample["machines"][0]["inventory"]
            self.assertIsNone(inventory["slotsUsed"])
            self.assertIsNone(inventory["itemCount"])
            for condition in ("inventory.itemCount=0", "inventory.itemCount=64", "inventory.slotsUsed=0"):
                _, report = self.probe("--machine", "15410", "--until", condition, "--require-match", rc=3)
                self.assertEqual(report["reason"], "invalid_fields")
                self.result("check", "--snapshot", self.snapshot, "--expect", condition, rc=3)
                self.compare(self.snapshot)
            for mode in ("dump", "watch"):
                _, report = self.probe("--machine", "15410", mode=mode, rc=3)
                self.assertIn("inventory.itemCount", report["scope"]["invalid_fields"])

        sequence, failed = sequence[:5], sequence[5:]
        self.assertEqual([s.get("status") for s in sequence], ["no-server", None, "no-server", None, None])
        history = self.root / "samples.jsonl"
        self.frames = sequence
        _, report = self.probe("--machine", "15410", "--until", "progress>50", "--require-match",
                               "--history", history, samples=3, rc=3)
        self.assertEqual(report["reason"], "incomplete_sample")
        scopes = [json.loads(line)["scope"] for line in history.read_text("utf8").splitlines()]
        self.assertEqual([s["status"] for s in scopes], ["complete", "partial", "partial"])
        self.result("check", "--snapshot", self.snapshot, "--expect-count", 1, rc=3)
        self.compare(self.snapshot)
        self.assertEqual([s.get("status") for s in failed], ["incomplete_sample", None, None, None])
        self.frames = failed
        _, report = self.probe("--machine", "15410", "--until", "progress>50", "--require-match",
                               samples=3, rc=3)
        self.assertEqual(report["reason"], "incomplete_sample")
