"""Agent isolation, watch deadlines and evidence saved for CLI checks."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gtnh_save_inspector import live
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.live.convert import live_selection_conflict, machine_to_entry
from gtnh_save_inspector.live.evidence import live_identity_conflict, valid_matches
from tests.test_v13_cli import CommandTest


def machine(mid=15410, x=104, progress=1):
    return {"dim": 180, "x": x, "y": 49, "z": 104, "mID": mid,
            "fields": {"mID": mid, "mProgresstime": progress}}


def frame(*machines, stamp=1000):
    return {"time": stamp, "tick": stamp // 50, "count": len(machines), "machines": machines,
            "probeProtocol": 21, "classIdExcluded": False, "excludedClasses": []}


def read(path):
    return json.loads(path.read_text("utf8"))


class LiveProbeCase(CommandTest):
    def setUp(self):
        super().setUp()
        self.report = self.root / "report.json"
        self.snapshot = self.root / "saved.json"
        self.frames = []
        for mocker in (patch.object(tempfile, "tempdir", str(self.root)),
                       patch.object(live, "attach_agent", side_effect=self.emit),
                       patch.object(cli, "process_alive", return_value=True),
                       patch.object(cli, "_stop_probe")):
            mocker.start()
            self.addCleanup(mocker.stop)

    def emit(self, pid, options, java=None):
        self.options = dict(pair.split("=", 1) for pair in options.split(";"))
        with open(self.options["out"], "a", encoding="utf8") as handle:
            for item in self.frames:
                handle.write(json.dumps(dict(item, _session=self.options["session"])) + "\n")

    def probe(self, *options, rc=0, mode="watch", samples=1, timeout=1):
        opts = ["--samples", samples] if mode == "watch" else []
        out, err = self.invoke("probe", mode, "--pid", os.getpid(), "--out", self.root / "out.jsonl",
                               "--report", self.report, "--save", self.snapshot,
                               "--timeout", timeout, "--json", *opts, *options, rc=rc)
        report = read(self.report)
        self.assertEqual(report["exit_code"], rc)
        if rc:
            self.assertEqual(json.loads(err)["reason"], report["reason"])
        else:
            self.assertFalse(err)
        return json.loads(out), report


class LiveEvidenceTest(LiveProbeCase):
    def test_backlog_cannot_restart_the_window_or_discard_an_on_time_hit(self):
        opts = ("--machine", "15410", "--until", "progress>50", "--require-match")
        for elapsed, code in ((1191, 3), (220, 0)):
            for protocol18 in (False, True):
                with self.subTest(elapsed=elapsed, protocol18=protocol18):
                    self.frames = [frame(machine()), frame(machine(progress=60), stamp=1000 + elapsed)]
                    if protocol18:
                        # Simulate a wall-clock change. The agent clock is monotonic.
                        self.frames[0].update(elapsedMs=0)
                        self.frames[1].update(elapsedMs=elapsed, time=1001)
                    result, report = self.probe(*opts, timeout=0.5, samples=2, rc=code)
                    self.assertEqual(self.options["timeoutNanos"], "500000000")
                    self.assertEqual(report["reason"], "timeout" if code else "matched")
                    self.assertEqual(report["observations"]["samples"], 1 if code else 2)
                    self.assertEqual(read(self.snapshot)["entries"][0]["fields"]["progress"],
                                     1 if code else 60)
                    if code:
                        self.assertFalse(result["matched"])
                    else:
                        self.assertTrue(result[-1]["matched"])
        result, _ = self.probe(*opts, timeout=0, samples=2)
        self.assertNotIn("timeoutNanos", self.options)
        self.assertTrue(result[-1]["matched"])

    def test_agent_expiry_has_timeout_semantics(self):
        self.frames = [frame(machine()), {"status": "stopped", "timedOut": True}]
        for count, rc in ((2, 3), (0, 1)):
            _, report = self.probe("--until", "progress>100", "--require-match", samples=count, rc=rc)
            self.assertEqual(report["reason"], "timeout")

    def test_wrong_pack_cannot_trigger_or_validate_a_saved_count(self):
        radio = dict(machine(12714), fullClass="bartworks.common.tileentities.tiered.MTERadioHatch")
        self.frames = [frame(radio)]
        opts = ("--machine", "12714", "--until", "mID=12714", "--require-match")
        for profile in ("auto", "2.8.4"):
            hit, _ = self.probe(*opts, "--profile", profile)
            self.assertTrue(hit["matched"])
            self.result("check", "--snapshot", self.snapshot, "--expect-count", 1)
        bad = ("--profile", "2.9.0")
        miss, report = self.probe(*opts, *bad, rc=3)
        self.assertFalse(miss["matched"])
        self.assertEqual(report["reason"], "identity_conflict")
        self.assertEqual(report["scope"]["identity_conflicts"], 1)
        self.result("check", "--snapshot", self.snapshot, "--expect-count", 1, rc=3)
        self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--max-changes", 0, rc=3)
        for mode in ("watch", "dump"):
            _, report = self.probe("--machine", "12714", *bad, mode=mode, rc=3)
            self.assertEqual(report["reason"], "identity_conflict")

    def test_reflected_or_ill_typed_id_cannot_override_the_tile(self):
        good = machine_to_entry(machine(x=103))
        for item in (dict(machine(), mID="15410"), dict(machine(), mID=15410.0),
                     dict(machine(), fields={"mID": 15311}), dict(machine(), fields={"mID": True})):
            row = machine_to_entry(item)
            self.assertTrue(live_identity_conflict(row))
            self.assertIn("mID", row["invalid_fields"])
            self.assertEqual(valid_matches([row, good], [row, good]), [good])

    def test_replay_checks_the_registration_even_if_the_id_list_was_removed(self):
        self.frames = [frame(machine())]
        self.probe("--machine", "15410")
        for edit in ({"mID": 15311}, {"mID": "15410"}, {"machineCategory": "hatch"},
                     {"machineIds": [15410, 15311]}, {"machineIds": [15410.0]},
                     {"raw": {"mID": 15311}}):
            with self.subTest(edit=edit):
                payload = read(self.snapshot)
                fields = payload["entries"][0]["fields"]
                fields.pop("machineIds")
                fields.update(edit)
                changed = self.root / "altered.json"
                changed.write_text(json.dumps(payload), "utf8")
                check = self.result("check", "--snapshot", changed, "--expect-count", 1, rc=3)
                self.assertIn("scope_conflict", check["scope"]["reasons"])
                self.result("diff", "--a", changed, "--b", changed, "--max-changes", 0, rc=3)

    def test_swapped_valid_machine_cannot_satisfy_a_different_saved_selector(self):
        for selector in ("15410", "multiblock", "15410,pipe", "15410,15311"):
            with self.subTest(selector=selector):
                self.frames = [frame(machine(), machine(91, x=108))]
                received, _ = self.probe("--machine", selector)
                self.assertEqual(len(received["machines"]), 1)
                self.result("check", "--snapshot", self.snapshot, "--expect-count", 1)
                self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--max-changes", 0)
                swapped = self.edited(self.snapshot, lambda data: data.update(
                    entries=[machine_to_entry(machine(91))]))
                checked = self.result("check", "--snapshot", swapped, "--expect-count", 1, rc=3)
                self.assertIn("scope_conflict", checked["scope"]["reasons"])
                self.result("diff", "--a", swapped, "--b", swapped, "--max-changes", 0, rc=3)

    def test_numeric_replay_accepts_unregistered_raw_and_legacy_ids(self):
        self.frames = [frame(dict(machine(999999), **{"class": "ExternalMachine", "fields": {}}))]
        self.probe("--machine", "999999")
        self.result("check", "--snapshot", self.snapshot, "--machine", "999999", "--expect-count", 1)
        self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--max-changes", 0)
        row = read(self.snapshot)["entries"][0]
        self.assertEqual(row["fields"]["raw"]["mID"], 999999)
        self.assertFalse(live_selection_conflict(row, "hatch,999999"))
        self.assertFalse(live_selection_conflict(row, "External,15410"))
        self.assertTrue(live_selection_conflict(row, "91,15410"))
        legacy = {"machine": "MTEEyeOfHarmony", "fields": {"mID": 15410}}
        self.assertFalse(live_selection_conflict(legacy, "multiblock", "2.8.4"))
        self.assertTrue(live_selection_conflict(legacy, "hatch", "2.8.4"))

    def test_filtered_position_conflict_survives_scope_loss_and_diff(self):
        self.frames = [frame(machine(), machine(progress=2))]
        self.probe("--where", "progress=2", "--all", mode="dump")
        source = read(self.snapshot)
        self.assertTrue(source["entries"][0]["duplicate_position"])
        scope = source["snapshot"]["meta"]["scope"]
        scope.update(status="complete", duplicates=0, reasons=[])
        self.snapshot.write_text(json.dumps(source), "utf8")
        checked = self.result("check", "--snapshot", self.snapshot, "--expect-count", 1, rc=3)
        self.assertIn("duplicate_positions", checked["scope"]["reasons"])
        result = self.result("diff", "--a", self.snapshot, "--b", self.snapshot,
                             "--max-changes", 0, rc=3)
        self.assertEqual(result["comparison"]["duplicates"], {"a": 1, "b": 1})
        self.assertEqual(result["comparison"]["compared"], 0)

    def test_replay_same_dimension_and_machine_subset_without_widening(self):
        self.frames = [frame(machine(), machine(91, x=101))]
        for dims in ((), ("--dim", "180")):
            self.probe(*dims, "--where", "dim=DIM_180")
            self.result("check", "--snapshot", self.snapshot, "--where", "dim=DIM_180",
                        "--expect-count", 1)
        self.probe("--machine", "hatch,15410")
        for selector, count in (("15410", 1), ("hatch", 1), ("15410,hatch", 2)):
            self.result("check", "--snapshot", self.snapshot, "--machine", selector,
                        "--expect-count", count)
        for selector in ("multiblock", "15410,15311", "all"):
            checked = self.result("check", "--snapshot", self.snapshot, "--machine", selector,
                                  "--expect-count", 1, rc=3)
            self.assertIn("target_not_covered", checked["scope"]["reasons"])
        for selector in ("*", "all", "hatch,all"):
            self.probe("--machine", selector)
            self.result("check", "--snapshot", self.snapshot, "--machine", "15410", "--expect-count", 1)

    def test_live_fragments_do_not_prove_substring_or_case_folded_coverage(self):
        # EyeOf is neither a prefix nor a suffix of MTEEyeOfHarmony.
        # The JVM would return only the hatch, even with both machines loaded.
        self.frames = [frame(machine(91))]
        self.probe("--machine", "hatch,EyeOf")
        self.assertEqual(self.options["filter"].split(",")[-1], "EyeOf")
        for query in ("hatch,15410", "hatch,eyeof", "hatch,MTEEyeOfHarmony"):
            result = self.result("check", "--snapshot", self.snapshot, "--machine", query,
                                 "--expect-count", 1, rc=3)
            self.assertIn("target_not_covered", result["scope"]["reasons"])
        self.result("check", "--snapshot", self.snapshot, "--machine", "hatch", "--expect-count", 1)
        other = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"]["scope"].update(
            machine="eyeof,hatch"))
        diff = self.result("diff", "--a", self.snapshot, "--b", other, "--max-changes", 0, rc=3)
        self.assertIn("machine_mismatch", diff["comparison"]["reasons"])
        self.frames = [frame(dict(machine(999999), **{"class": "ExternalPump", "fields": {}}))]
        self.probe("--machine", "External")
        self.result("check", "--snapshot", self.snapshot, "--machine", "External", "--expect-count", 1)
        self.result("check", "--snapshot", self.snapshot, "--machine", "external", "--expect-count", 1, rc=3)

    def test_registered_live_union_preserves_equivalent_selectors(self):
        self.frames = [frame(machine(91), machine(x=112))]
        self.probe("--machine", "hatch,MTEEyeOfHarmony")
        self.result("check", "--snapshot", self.snapshot, "--machine", "15410,hatch", "--expect-count", 2)
        other = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"]["scope"].update(
            machine="mteeyeofharmony, HATCH"))
        self.result("diff", "--a", self.snapshot, "--b", other, "--max-changes", 0)

    def test_live_replay_checks_candidate_counts_but_keeps_trigger_subsets(self):
        self.frames = [frame(machine(), machine(x=110, progress=60))]
        self.probe("--machine", "15410")
        for edit in ("missing", "raw", "tested"):
            data = read(self.snapshot)
            scope = data["snapshot"]["meta"]["scope"]
            if edit == "missing":
                data["entries"].pop()
                scope["count"] = 1
            elif edit == "raw":
                scope["raw_count"] = 1
            else:
                scope["until_selection"]["candidates"] = 1
            changed = self.root / "altered.json"
            changed.write_text(json.dumps(data), "utf8")
            checked = self.result("check", "--snapshot", changed, "--expect-count", scope["count"], rc=3)
            self.assertIn("scope_conflict", checked["scope"]["reasons"])
            self.result("diff", "--a", changed, "--b", changed, "--max-changes", 0, rc=3)
        for option in ("--where", "--until"):
            self.probe("--machine", "15410", option, "progress>50")
            self.result("check", "--snapshot", self.snapshot, "--expect-count", 1)
            self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--max-changes", 0)
        self.probe("--machine", "15410")

        def simplify(data):
            for key in ("raw_count", "selection", "until_selection", "role"):
                data["snapshot"]["meta"]["scope"].pop(key)

        legacy = self.edited(self.snapshot, simplify)
        self.result("check", "--snapshot", legacy, "--expect-count", 2)

    @unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
    def test_packaged_agent_survives_linkage_errors_and_expires_by_itself(self):
        jar, _ = default_artifact_paths()
        fixtures = Path(__file__).resolve().parent / "fixtures"
        opts = dict(check=True, capture_output=True, encoding="utf8", timeout=40,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        subprocess.run(["javac", "--release", "11", "-cp", str(jar), "-d", str(self.root),
                        *(str(fixtures / name) for name in ("ProbeReview.java", "ProbePositions.java",
                          "ProbeIsolation.java", "live/BaseMetaTileEntity.java"))], **opts)
        (self.root / "ProbeIsolation$OptionalMod.class").unlink()
        raw = self.root / "timeout.jsonl"
        result = subprocess.run(["java", "-cp", os.pathsep.join((str(self.root), str(jar))),
                                 "ProbeIsolation", str(raw)], **opts)
        normal, capped, inherited, broken_host = map(json.loads, result.stdout.splitlines())
        for sample in (normal, capped, broken_host):
            self.assertEqual(sample["failedDims"], [93])
            self.assertEqual(sample["count"], 1)
            rows = list(map(machine_to_entry, sample["machines"]))
            self.assertEqual(valid_matches(rows, rows), rows)
        self.assertEqual(inherited["failedDims"], [])
        self.assertTrue(inherited["machines"][0]["duplicatePosition"])
        terminal = json.loads(raw.read_text("utf8").splitlines()[-1])
        self.assertEqual(terminal["status"], "stopped")
        self.assertTrue(terminal["timedOut"])
