"""Runtime classes, versioned IDs and reflected integer evidence."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.live.convert import covers_live_query
from gtnh_save_inspector.live.evidence import legacy_number_unverified, live_identity_conflict
from gtnh_save_inspector.machines import registry
from tests.test_v132_live import LiveProbeCase, frame, machine, read


def runtime(mid, name, x=104):
    return {**machine(mid, x), "class": name.rsplit(".", 1)[-1], "fullClass": name}


class LiveRegressionTest(LiveProbeCase):
    def test_x06_contradictory_inventory_cannot_trigger_a_watch(self):
        for used, count in ((1, 0), (0, 1), (2, 1)):
            row = dict(machine(), inventory={"slots": 2, "slotsUsed": used, "itemCount": count})
            self.frames = [frame(row)]
            rule = "inventory.itemCount=" + str(count)
            _, report = self.probe("--machine", 15410, "--until", rule, "--require-match", rc=3)
            self.assertEqual(report["reason"], "invalid_fields")
            self.probe("--machine", 15410, mode="dump", rc=3)
            self.result("check", "--snapshot", self.snapshot, "--expect", rule, rc=3)

    def compare(self, a, b, *options, rc=3):
        return self.result("diff", "--a", a, "--b", b, "--strict", "--max-changes", 0,
                           *options, rc=rc)

    def test_h03_shared_runtime_parent_requires_all_its_ids(self):
        parent = "tectech.thing.metaTileEntity.pipe.MTEPipeData"
        first = runtime(15470, parent)
        second = runtime(15473, parent, 105)
        check = ("check", "--snapshot", self.snapshot, "--machine")
        self.frames = [frame(first)]
        self.probe("--machine", "15470", mode="dump")
        self.result(*check, "15470", "--expect-count", 1)
        self.result(*check, "15473", "--expect-count", 0, rc=3)
        runtime_rules = ("runtime_class=MTEPipeData", "runtime_full_class=" + parent)
        for rule in runtime_rules:
            self.result("check", "--snapshot", self.snapshot, "--where", rule, "--expect-count", 1, rc=3)
            self.result(*check, 15470, "--where", rule, "--expect-count", 1)
        for target in ("MTEPipeData", parent):
            denied = self.result(*check, target, "--expect-count", 1, rc=3)
            self.assertEqual(denied["reason"], "target_not_covered")
            self.compare(self.snapshot, self.snapshot, "--machine", target)
        self.probe("--machine", "all", mode="dump")
        before = self.root / "before.json"
        shutil.copyfile(self.snapshot, before)
        self.frames = [frame(first, second)]
        for source in ("MTEPipeData", "15470,15473", "all"):
            with self.subTest(source=source):
                self.probe("--machine", source, mode="dump")
                self.result(*check, "MTEPipeData", "--expect-count", 2)
                self.result(*check, "15473", "--expect-count", 1)
                self.result(*check, "MTEPipeBlockData", "--expect-count", 1)
                self.result(*check, "MTEPipeData", "--expect-count", 1, rc=1)
                self.compare(self.snapshot, self.snapshot, "--machine", "MTEPipeData", rc=0)
        self.assertEqual(self.compare(before, self.snapshot, "--machine", "MTEPipeData")["reason"],
                         "live_coverage")
        for rule in runtime_rules:
            self.result("check", "--snapshot", self.snapshot, "--where", rule, "--expect-count", 2)

        def remove_names(data):
            for row in data["entries"]:
                row.pop("runtime_class")
                row.pop("runtime_full_class")
            data["snapshot"]["meta"]["scope"]["runtime_names_complete"] = True

        old = self.edited(self.snapshot, remove_names)
        self.result("check", "--snapshot", old, "--machine", "MTEPipeData", "--expect-count", 1, rc=3)
        self.result("check", "--snapshot", old, "--machine", "15470", "--expect-count", 1)
        self.compare(old, old, "--machine", "MTEPipeData")

    def test_h03_each_registered_pipe_parent_also_needs_its_child_ids(self):
        for pack in registry().profiles:
            parents = {parent.class_name: parent.label for item in pack._machines.values()
                       if (parent := pack.concrete_pipe_parent(item))}
            self.assertTrue(parents)
            for name, label in parents.items():
                direct = [str(mid) for mid, item in pack._machines.items() if item.class_name == name]
                children = [str(mid) for mid, item in pack._machines.items()
                            if (parent := pack.concrete_pipe_parent(item)) and parent.class_name == name]
                with self.subTest(profile=pack.pack, name=label):
                    scope = dict(profile=pack.pack, runtime_names_complete=True, machine=",".join(direct))
                    self.assertFalse(covers_live_query(scope, label, True))
                    scope["machine"] = ",".join(direct + children)
                    self.assertFalse(covers_live_query(scope, label, True))
                    scope.update(probe_protocol=21, excluded_runtime_classes=[], raw_count=2,
                                 selection={"candidates": 2})
                    self.assertTrue(covers_live_query(scope, label, True))

    def test_h03_exact_class_does_not_prove_every_row_with_its_id(self):
        java = "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony"
        native = runtime(15410, java)
        extension = runtime(15410, "addon.CustomEye", 105)
        check = ("check", "--snapshot", self.snapshot, "--machine")
        by_id = ("--machine", "15410")
        for mode in ("dump", "watch"):
            with self.subTest(mode=mode):
                self.frames = [frame(native)]
                self.probe("--machine", "MTEEyeOfHarmony", mode=mode)
                self.assertEqual(set(self.options["filter"].split(",")), {"=" + java, "#15410"})
                self.result(*check, 15410, "--expect-count", 1)
                self.result("check", "--snapshot", self.snapshot, "--where", "machineName=MTEEyeOfHarmony",
                            "--expect-count", 1)
                self.compare(self.snapshot, self.snapshot, *by_id, rc=0)

                # Earlier exact-class captures had no way to observe an
                # extension sharing the registration. Keep class queries usable.
                old = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"]["scope"].pop(
                    "class_id_prefilter"))
                self.result("check", "--snapshot", old, *by_id, "--expect-count", 1, rc=3)
                self.result("check", "--snapshot", old, "--machine", "MTEEyeOfHarmony", "--expect-count", 1)
                self.compare(old, old, *by_id)

                self.frames = [frame(native, extension)]
                self.probe("--machine", "MTEEyeOfHarmony", mode=mode)
                self.result(*check, "MTEEyeOfHarmony", "--expect-count", 1)
                denied = self.result(*check, 15410, "--expect-count", 1, rc=3)
                self.assertEqual(denied["reason"], "target_not_covered")
                for rule in ("mID=15410", "machineName=MTEEyeOfHarmony", "machine=MTEEyeOfHarmony"):
                    self.result("check", "--snapshot", self.snapshot, "--where", rule,
                                "--expect-count", 1, rc=3)
                self.compare(self.snapshot, self.snapshot, *by_id)
                self.probe(*by_id, mode=mode)
                self.result(*check, 15410, "--expect-count", 2)
                self.result(*check, "MTEEyeOfHarmony", "--expect-count", 1)

    def test_h04_unknown_extension_cannot_resolve_a_reassigned_id(self):
        for profile, observed, label in (
                ("2.9.0", "addon.MTEDebugStructureWriter", "MTEHatchDebugDataAccess"),
                ("2.8.4", "addon.MTEHatchDebugDataAccess", "MTEDebugStructureWriter"),
                ("auto", "addon.Other", "MTEHatchDebugDataAccess")):
            with self.subTest(profile=profile):
                self.frames = [frame(runtime(15499, observed))]
                condition = "machineName=" + label
                for mode in ("watch", "dump"):
                    flags = ("--until", condition, "--require-match") if mode == "watch" else ()
                    _, report = self.probe("--profile", profile, "--machine", 15499, *flags, mode=mode, rc=3)
                    self.assertEqual(report["reason"], "identity_conflict")
                    self.result("check", "--snapshot", self.snapshot, "--expect", condition, rc=3)
                    self.compare(self.snapshot, self.snapshot)
        # Unknown classes with unregistered IDs keep their raw measurements.
        self.frames = [frame(runtime(999999, "addon.Other"))]
        self.probe("--machine", 999999, mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--expect", "raw.mID=999999")

    def test_h04_reused_id_must_agree_with_runtime_class_even_under_a_pinned_pack(self):
        classes = {"2.8.4": "tectech.thing.metaTileEntity.single.MTEDebugStructureWriter",
                   "2.9.0": "tectech.thing.metaTileEntity.hatch.MTEHatchDebugDataAccess"}
        for actual, pinned in (("2.8.4", "2.9.0"), ("2.9.0", "2.8.4")):
            with self.subTest(actual=actual, pinned=pinned):
                mismatch = "machineName=" + classes[pinned].split(".")[-1]
                row = runtime(15499, classes[actual])
                self.frames = [frame(row)]
                for profile in ("auto", actual):
                    self.probe("--machine", "15499", "--profile", profile, mode="dump")
                    self.result("check", "--snapshot", self.snapshot, "--expect", mismatch, rc=1)
                    self.compare(self.snapshot, self.snapshot, rc=0)
                for mode in ("dump", "watch"):
                    trigger = ("--until", mismatch, "--require-match") if mode == "watch" else ()
                    _, report = self.probe("--machine", "15499", "--profile", pinned,
                                           *trigger, mode=mode, rc=3)
                    self.assertEqual(report["reason"], "identity_conflict")
                    self.result("check", "--snapshot", self.snapshot, "--expect", mismatch, rc=3)
                    self.compare(self.snapshot, self.snapshot)
                # Simulate a v1.3.3 file with a complete scope and wrong decoded label.
                self.frames = [frame(runtime(15499, classes[pinned]))]
                self.probe("--machine", "15499", "--profile", pinned, mode="dump")
                old = self.edited(self.snapshot, lambda data: data["entries"][0].update(
                    runtime_class=row["class"], runtime_full_class=row["fullClass"]))
                result = self.result("check", "--snapshot", old, "--expect", mismatch, rc=3)
                self.assertIn("scope_conflict", result["scope"]["reasons"])
                self.compare(old, old)

    def test_h04_binary_or_simple_name_alone_still_detects_a_reused_id(self):
        name = "tectech.thing.metaTileEntity.single.MTEDebugStructureWriter"
        for names in ({"fullClass": name}, {"class": name.split(".")[-1]}, {}):
            self.frames = [frame({**machine(15499), **names})]
            _, report = self.probe("--machine", "15499", "--profile", "2.9.0", mode="dump", rc=3)
            self.assertEqual(report["reason"], "identity_conflict")

    def test_h04_all_reassigned_ids_are_checked_against_the_runtime_name(self):
        for pack in registry().profiles:
            for mid, item in pack._machines.items():
                for other in registry().profiles:
                    foreign = other.machine_for_id(mid)
                    if not foreign or foreign.class_name == item.class_name:
                        continue
                    with self.subTest(pack=pack.pack, mid=mid):
                        entry = {"machine": item.label, "fields": {"mID": mid}}
                        for observed, conflict in ((item, False), (foreign, True)):
                            entry.update(runtime_class=observed.class_name.rsplit(".", 1)[-1],
                                         runtime_full_class=observed.class_name)
                            self.assertEqual(live_identity_conflict(entry, pack.pack), conflict)

    @unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
    def test_h15_embedded_agent_preserves_big_integer_through_watch_dump_check_and_diff(self):
        jar, _ = default_artifact_paths()
        fixtures = Path(__file__).resolve().parent / "fixtures"
        options = dict(check=True, capture_output=True, encoding="utf8", timeout=40,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        subprocess.run(["javac", "--release", "11", "-cp", str(jar), "-d", str(self.root),
                        *(str(fixtures / name) for name in ("ProbeReview.java", "ProbeNumbers.java",
                                                            "live/BaseMetaTileEntity.java"))], **options)
        output = subprocess.run(["java", "-cp", os.pathsep.join((str(self.root), str(jar))),
                                 "ProbeNumbers"], **options)
        numeric, text = map(json.loads, output.stdout.splitlines())
        big = (1 << 60) + 1
        raw = numeric["machines"][0]["fields"]
        self.assertEqual(raw["total"], big)
        self.assertEqual(raw["negative"], -(1 << 90))
        self.assertEqual(raw["text"], str(big))
        self.frames = [numeric]
        history = self.root / "history.jsonl"
        expect = f"extra.total={big}"
        hit, _ = self.probe("--machine", "15410", "--until", expect, "--require-match",
                            "--safe-integers", "--history", history)
        self.assertTrue(hit["matched"])
        for doc in (hit, read(history)):
            self.assertIn(["machines", 0, "fields", "extra", "total"], doc["integer_paths"])
            self.assertNotIn(["machines", 0, "fields", "extra", "text"], doc["integer_paths"])
        dump, _ = self.probe("--machine", "15410", "--safe-integers", mode="dump")
        for name in ("total", "units", "gauge", "negative"):
            self.assertIn(["fields", "extra", name], dump[0]["integer_paths"])
        self.assertNotIn(["fields", "extra", "text"], dump[0]["integer_paths"])
        check = ("check", "--snapshot", self.snapshot, "--expect")
        self.result(*check, expect)
        self.result(*check, f"extra.text={big}", rc=1)
        before = self.root / "numeric.json"
        shutil.copyfile(self.snapshot, before)
        self.frames = [text]
        self.probe("--machine", "15410", mode="dump")
        self.result(*check, f"extra.gauge={big}", rc=1)
        self.compare(before, self.snapshot, rc=1)

    def test_h15_legacy_extension_values_do_not_prove_a_type_match(self):
        big = (1 << 60) + 1
        row = machine()
        row["fields"].update(units=big, total=str(big))
        self.frames = [frame(row)]
        self.probe("--machine", "15410", mode="dump")

        def downgrade(data):
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.3"

        old = self.edited(self.snapshot, downgrade)
        self.result("check", "--snapshot", old, "--expect", f"extra.units={big}")
        bad = self.result("check", "--snapshot", old, "--expect", f"extra.total={big}", rc=3)
        self.assertEqual(bad["reason"], "legacy_number_unverified")
        self.assertEqual(self.compare(old, old)["reason"], "legacy_number_unverified")
        for root in ("raw", "extra", "mOutputItem*"):
            entry = {"fields": {root: {"zero": "0", "debt": "-1", "title": "007", "value": 31}}}
            self.assertTrue(legacy_number_unverified(entry, {root + ".zero"}))
            self.assertTrue(legacy_number_unverified(entry, {root + ".debt"}))
            self.assertFalse(legacy_number_unverified(entry, {root + ".title", root + ".value"}))
