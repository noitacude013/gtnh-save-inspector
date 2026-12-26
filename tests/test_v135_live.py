"""Probe protocol 21 acceptance tests. Only synthetic in-process JVMs are used."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gtnh_save_inspector.filters import matches, parse_filters
from gtnh_save_inspector.gui import server
from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.live.changes import format_changes
from gtnh_save_inspector.live.convert import agent_filter, machine_to_entry, probe_machine_options
from gtnh_save_inspector.live.evidence import legacy_extension_unverified
from gtnh_save_inspector.machines import registry
from tests.test_v132_live import LiveProbeCase, frame, machine, read
from tests.test_v134_live import runtime


EYE = "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony"
HATCH = "tectech.thing.metaTileEntity.hatch.MTEHatchDebugDataAccess"
OLD = "tectech.thing.metaTileEntity.single.MTEDebugStructureWriter"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RUN = dict(check=True, capture_output=True, encoding="utf8", timeout=30,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def compile_fixture(folder, jar, source):
    classes = []
    for full in (EYE, HATCH, OLD):
        package, name = full.rsplit(".", 1)
        path = folder / (name + ".java")
        parent = " extends MultiBlockBase" if full == EYE else ""
        path.write_text(f"package {package}; class MultiBlockBase {{}} "
                        f"public class {name}{parent} {{ public int mProgresstime=25; }}", "utf8")
        classes.append(path)
    subprocess.run(["javac", "--release", "11", "-cp", str(jar), "-d", str(folder),
                    str(source), str(FIXTURES / "live/BaseMetaTileEntity.java"), *map(str, classes)], **RUN)


def run_fixture(folder, jar, options, *rows):
    path = folder / "frames.jsonl"
    path.unlink(missing_ok=True)
    subprocess.run(["java", "-cp", os.pathsep.join((str(folder), str(jar))), "ProbeCoverage",
                    options, *rows], cwd=folder, **RUN)
    result, done = map(json.loads, path.read_text("utf8").splitlines())
    assert done["status"] == "done"
    return result


class Replay(LiveProbeCase):
    def test_f13_decimal_comparison_needs_live_protocol_evidence(self):
        marker = {"$decimal": "1.000000000000000001"}
        row = runtime(15410, EYE)
        row["fields"].update(mOutputItem4=marker, q={"$decimal": "0"}, exponent={"$decimal": "1E+10"})
        rule = parse_filters(["extra.q=0"])
        for protocol in (None, 20, "21"):
            self.assertFalse(matches(machine_to_entry(row, protocol=protocol), rule))
        for plugin in ({}, {"extractor": "Meter"}):
            self.assertFalse(matches({"fields": {"extra": row["fields"]}, **plugin}, rule))
        self.frames = [frame(row)]
        args = ("--machine", 15410, "--where", "extra.q=0", "--require-match")
        self.probe(*args, "--until", "mOutputItem*.mOutputItem4=1", rc=1)
        self.probe(*args, "--until", "mOutputItem*.mOutputItem4>1")
        self.probe("--machine", 15410, mode="dump")
        check = ("check", "--snapshot", self.snapshot)
        self.result(*check, "--expect", "mOutputItem*.mOutputItem4=1.000000000000000001",
                    "--expect", "extra.exponent=10000000000")
        self.result(*check, "--where", "extra.q=0", "--expect-count", 0, rc=1)
        self.error(*check, "--expect", "extra.q.$decimal!=0")
        for bad in ({"$decimal": 1}, {"$decimal": "NaN"}, {"$decimal": "1_0"},
                    {"$decimal": "1", "other": True}, {"$invalidNumber": True}):
            path = self.edited(self.snapshot, lambda doc: doc["entries"][0]["fields"]["extra"].update(q=bad))
            self.result("check", "--snapshot", path, "--expect", "extra.q!=0", rc=3)
            self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0, rc=3)

    def test_f13_unreadable_numbers_are_detected_before_clipping(self):
        opts = ("--machine", 15410)
        for length in (7, 8):
            for tail in (0, {"$invalidNumber": True}, {"$decimal": "NaN"},
                         {"fluid": "water"}, {"fluid": "water", "amount": None},
                         {"fluid": "water", "amount": {"text": "0"}}):
                row = machine()
                row["fields"]["xCounter"] = [0] * length + [tail]
                self.frames = [frame(row)]
                rc = 0 if tail == 0 else 3
                self.probe(*opts, mode="dump", rc=rc)
                self.result("diff", "--a", self.snapshot, "--b", self.snapshot,
                            "--strict", "--max-changes", 0, rc=rc)
                if rc:
                    for selector in ("extra.xCounter", "extra"):
                        self.probe(*opts, "--until", selector + "!=0", "--require-match", rc=3)
                    self.probe(*opts, "--where", "extra.xCounter!=0", "--until", "progress>0",
                               "--require-match", rc=3)

    def test_f13_o12_wrong_protocol_cannot_turn_a_decimal_into_a_hit(self):
        row = runtime(15410, EYE)
        row["fields"]["q"] = {"$decimal": "1.0"}
        good = runtime(15410, EYE)
        good["fields"]["q"] = {"$decimal": "1.000000000000000001"}
        args = ("--machine", 15410, "--until", "extra.q!=1", "--require-match")
        self.frames = [frame(row)]
        self.probe(*args, rc=1)
        app = SimpleNamespace(workspace=str(self.root))
        with patch.object(server.LiveSession, "_run"), patch.object(server, "clear_stop_flag"), \
                patch.object(server, "attach_agent"):
            session = server.LiveSession(app, os.getpid(), machine="15410", until=["extra.q!=1"])
            session.thread.join(1)
            rules = parse_filters(session.until)
            for proto in ("21", 21.0, 20, True, None, "missing"):
                bad = dict(frame(row), probeProtocol=proto)
                if proto == "missing":
                    del bad["probeProtocol"]
                self.frames = [bad]
                _, report = self.probe(*args, rc=3)
                self.assertEqual(report["reason"], "incomplete_sample")
                session._process(bad, [], rules, [[]])
                self.assertIsNone(session.alert)
                self.frames.append(frame(good))
                self.probe(*args, samples=2)
                self.result("check", "--snapshot", self.snapshot, "--expect", "extra.q>1")
            session._process(frame(good), [], rules, [[]])
            self.assertEqual(session.alert["count"], 1)
        bad = self.edited(self.snapshot, lambda doc: doc["snapshot"]["meta"]["scope"].update(probe_protocol=20))
        self.result("check", "--snapshot", bad, "--expect", "extra.q!=1", rc=3)
        self.result("diff", "--a", bad, "--b", bad, "--strict", "--max-changes", 0, rc=3)

    def old(self):
        def edit(doc):
            scope = doc["snapshot"]["meta"]["scope"]
            doc["tool_version"] = scope["tool_version"] = "1.3.4"
            scope.pop("probe_protocol", None)
        return self.edited(self.snapshot, edit)

    def test_f01_legacy_category_does_not_cover_reassigned_id(self):
        self.frames = [frame(runtime(15499, HATCH), machine(91, 105))]
        self.probe("--profile", "2.9.0", "--machine", "hatch", mode="dump")
        old = self.old()
        for query in (("--machine", "15499"), ("--where", "mID=15499"),
                      ("--where", "machineName=MTEHatchDebugDataAccess")):
            self.result("check", "--snapshot", old, *query, "--expect-count", 1, rc=3)
        self.result("check", "--snapshot", old, "--machine", 91, "--expect-count", 1)

    def test_f01_pinned_hatch_dump_and_trigger_have_the_same_id_boundary(self):
        for dim in (93, 180):
            native = dict(runtime(15499, HATCH), dim=dim)
            other = dict(runtime(15499, "addon.UnknownHatch", 105), dim=dim)
            options = ("--dim", dim, "--profile", "2.9.0", "--machine")
            self.frames = [frame(native)]
            for mode in ("dump", "watch"):
                until = ("--until", "mID=15499", "--require-match") if mode == "watch" else ()
                self.probe(*options, "hatch", *until, mode=mode)
                old = self.old()
                for query in (("--machine", 15499), ("--where", "mID=15499"),
                              ("--machine", 15499, "--where", "mID=15499")):
                    result = self.result("check", "--snapshot", old, *query, "--expect-count", 1, rc=3)
                    self.assertIn("target_not_covered", result["scope"]["reasons"])
            self.frames = [frame(native, other)]
            self.probe(*options, 15499, mode="dump", rc=3)
            for path in (self.snapshot, self.old()):
                result = self.result("check", "--snapshot", path, "--machine", 15499, "--expect-count", 1, rc=3)
                self.assertIn("identity_conflict", result["scope"]["reasons"])

    def test_f02_legacy_default_cannot_prove_id_or_category(self):
        self.frames = [frame(runtime(15410, EYE))]
        self.probe(mode="dump")
        old = self.old()
        for name in ("15410", "multiblock", "MTEEyeOfHarmony"):
            self.result("check", "--snapshot", old, "--machine", name, "--expect-count", 1, rc=3)
            self.result("diff", "--a", old, "--b", old, "--machine", name, "--strict",
                        "--max-changes", 0, rc=3)

    def test_f02_explicit_legacy_samples_keep_count_and_position_checks(self):
        before = self.root / "before.json"
        rows = [runtime(15410, "addon.CustomEyeMultiBlock"), runtime(15410, "addon.CustomEye", 105)]
        self.frames = [frame(*rows)]
        self.probe("--machine", "multiblock", mode="dump")
        old = self.old()
        for count in (1, 2):
            self.result("check", "--snapshot", old, "--machine", "multiblock",
                        "--expect-count", count, rc=int(count != 2))
        self.probe("--machine", 15410, mode="dump")
        shutil.copyfile(self.old(), before)
        self.frames = [frame(*rows, runtime(15410, "addon.CustomEye", 106))]
        self.probe("--machine", 15410, mode="dump")
        changed = self.old()
        args = ("diff", "--strict", "--machine", 15410, "--max-changes", 0, "--a", before)
        self.result(*args, "--b", before)
        response = self.result(*args, "--b", changed, rc=3)
        self.assertIn("live_coverage", response["comparison"]["reasons"])

    def test_f13_legacy_extension_scope(self):
        row = machine(999999)
        row["fields"].update(big={"fluid": "water", "amount": 0}, prec=1 << 60, decimals=[1.0], small=5,
                             exact=(1 << 60) + 1)
        self.frames = [frame(row)]
        self.probe("--machine", 999999, mode="dump")
        old = self.old()
        entry = read(old)["entries"][0]
        for path in ("raw.big", "raw.big.amount", "raw.prec", "raw.decimals"):
            self.assertTrue(legacy_extension_unverified(entry, {path}))
        self.assertFalse(legacy_extension_unverified(entry, {"raw.small", "raw.big.fluid", "raw.exact"}))
        self.result("check", "--snapshot", old, "--expect", "raw.small=5")
        self.result("check", "--snapshot", old, "--expect", "raw.big.amount=0", rc=3)
        self.result("diff", "--a", old, "--b", old, "--strict", "--max-changes", 0, rc=3)

    def test_f13_legacy_decimal_rounding_includes_stored_and_hidden_values(self):
        samples = (
            ({"param": 1.0}, "extra.param=1"),
            ({"stored.fluid.a": 1.0}, "stored.fluid.a=1"),
            ({"decimals": [1] * 8 + [1.0]}, None),
            ({**{f"count{i}": i for i in range(33)}, "x": 1.0}, None),
        )
        for fields, rule in samples:
            m = runtime(15410, EYE)
            m["fields"].update(fields)
            m["fields"]["stored.safe"] = 5
            self.frames = [frame(m)]
            self.probe("--machine", 15410, mode="dump")
            old = self.old()
            for source, rc in ((old, 3), (self.snapshot, 0)):
                if rule:
                    self.result("check", "--snapshot", source, "--expect", rule, rc=rc)
                self.result("check", "--snapshot", source, "--expect", "stored.safe=5")
                self.result("diff", "--a", source, "--b", source, "--strict", "--max-changes", 0, rc=rc)
        for exact in (5, (1 << 60) + 1):
            m = runtime(15410, EYE)
            m["fields"].update({"stored.safe": exact, "param": exact, "counter": [exact] * 8})
            self.frames = [frame(m)]
            self.probe("--machine", 15410, mode="dump")
            old = self.old()
            self.result("check", "--snapshot", old, "--expect", f"stored.safe={exact}",
                        "--expect", f"extra.param={exact}")
            self.result("diff", "--a", old, "--b", old, "--strict", "--max-changes", 0)

    def test_f13_legacy_trigger_cannot_recertify_rounded_or_invented_values(self):
        row = machine(999999)
        row["fields"].update(big={"fluid": "water", "amount": 0}, missing={"fluid": "water", "amount": 0},
                             prec=1 << 60)
        self.frames = [frame(row)]
        for rule in ("raw.big.amount=0", "raw.missing.amount=0", f"raw.prec={1 << 60}"):
            for mode in ("dump", "watch"):
                until = ("--until", rule, "--require-match") if mode == "watch" else ()
                self.probe("--machine", 999999, *until, mode=mode)
                self.result("check", "--snapshot", self.snapshot, "--expect", rule)
                result = self.result("check", "--snapshot", self.old(), "--expect", rule, rc=3)
                reasons = result["scope"]["reasons"]
                self.assertIn("legacy_number_unverified", reasons)
                self.assertEqual("legacy_filter_unverified" in reasons, mode == "watch")

    def test_o08_runtime_class_replacement_and_stable_identity(self):
        before = self.root / "before.json"
        for index, name in enumerate(("MTEPipeData", "MTEPipeBlockData")):
            self.frames = [frame(runtime(15473, "tectech.thing.metaTileEntity.pipe." + name))]
            self.probe("--machine", 15473, mode="dump")
            if not index:
                shutil.copyfile(self.snapshot, before)
            args = ("diff", "--a", before, "--b", self.snapshot, "--strict", "--max-changes", 0)
            report = self.result(*args, rc=index)
            if index:
                change = report["changes"][0]
                self.assertTrue(change["identity_changed"])
                text, _ = self.invoke(*args, rc=index)
                for line in (text, "\n".join(format_changes([change]))):
                    self.assertIn("MTEPipeData -> tectech.thing.metaTileEntity.pipe.MTEPipeBlockData", line)

    def test_o08_binary_names_in_default_package_and_simple_name_bridges(self):
        before = self.root / "before.json"
        for name in ("Outer$A$Common", "Outer$B$Common", "Common"):
            self.frames = [frame(dict(machine(999999), fullClass=name, **{"class": "Common"}))]
            self.probe("--machine", 999999, mode="dump")
            if not before.exists():
                shutil.copyfile(self.snapshot, before)
            self.result("diff", "--a", before, "--b", self.snapshot, "--strict",
                        "--max-changes", 0, rc=1 if name == "Outer$B$Common" else 0)

    def test_o08_pipe_parent_same_id_legacy_and_protocol21_coverage(self):
        parent = "tectech.thing.metaTileEntity.pipe.MTEPipeData"
        child = "tectech.thing.metaTileEntity.pipe.MTEPipeBlockData"
        for legacy in (False, True):
            first = self.root / "first.json"
            for name in (parent, child):
                self.frames = [frame(runtime(15470, parent), runtime(15473, name, 105))]
                self.probe("--machine", "15470,15473", mode="dump")
                path = self.old() if legacy else self.snapshot
                if name == parent:
                    shutil.copyfile(path, first)
            args = ("diff", "--a", first, "--b", path, "--strict", "--max-changes", 0)
            self.result(*args, rc=1)
            report = self.result(*args, "--machine", "MTEPipeData", rc=3 if legacy else 1)
            self.assertEqual(report["comparison"]["reasons"], ["target_not_covered"] if legacy else [])
            change, = report["changes"]
            self.assertTrue(change["identity_changed"])
            self.assertTrue(change["selection_changed"])

    def test_f02_filter_aliases_compare_actual_capture_sets(self):
        self.frames = [frame(runtime(15410, EYE))]
        before = self.root / "before.json"
        for first, second, rc in (
            ((), ("--machine", "multiblock"), 0),
            (("--machine", "multiblock"), ("--machine", "multiblock", "--all"), 0),
            (("--machine", "gtmultiblock", "--all"), ("--all",), 0),
            (("--machine", "gtmultiblock", "--all"), ("--machine", "multiblock", "--all"), 3),
        ):
            self.probe(*first, mode="dump")
            shutil.copyfile(self.snapshot, before)
            self.probe(*second, mode="dump")
            self.result("diff", "--a", before, "--b", self.snapshot, "--strict", "--max-changes", 0, rc=rc)
        self.frames = [frame(runtime(15410, EYE), machine(40, 105))]
        self.probe("--machine", "gtmultiblock", "--all", mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--machine", 40, "--expect-count", 1)

    def test_f02_older_stamp_cannot_claim_new_default_filter(self):
        self.frames = [frame(runtime(15410, EYE))]
        self.probe(mode="dump")
        for extra in (False, True):
            def downgrade(doc):
                doc["tool_version"] = "1.3.4"
                if extra:
                    doc["snapshot"]["meta"]["scope"].pop("tool_version")
            legacy = self.edited(self.snapshot, downgrade)
            self.result("check", "--snapshot", legacy, "--machine", "15410", "--expect-count", 1, rc=3)
            self.result("diff", "--a", legacy, "--b", legacy, "--machine", "15410",
                        "--strict", "--max-changes", 0, rc=3)
            self.result("diff", "--a", legacy, "--b", self.snapshot, "--strict", "--max-changes", 0, rc=3)

    def test_o12_gui_alert_requires_the_requested_dimension(self):
        app = SimpleNamespace(workspace=str(self.root))
        with patch.object(server.LiveSession, "_run"), patch.object(server, "clear_stop_flag"), \
                patch.object(server, "attach_agent") as attach:
            session = server.LiveSession(app, os.getpid(), dims=["180"], until=["progress>5"])
            session.thread.join(1)
            self.assertIn(";mbids=", attach.call_args.args[1])
            rules = parse_filters(session.until)
            session._process(frame(dict(machine(progress=9), dim=0)), [], rules, [[]])
            self.assertIsNone(session.alert)
            self.assertIn("incomplete_sample", session.state()["scope"]["reasons"])
            session._process(frame(machine(progress=9)), [], rules, [[]])
            self.assertEqual(session.alert["count"], 1)

    def test_o12_out_of_scope_row_cannot_trigger_or_mask_later_hit(self):
        wrong = frame(dict(machine(progress=9), dim=0))
        opts = ("--dim", "180", "--machine", 15410)
        wait = (*opts, "--until", "progress>5", "--require-match")
        for invalid in (wrong, *(dict(frame(machine(progress=9)), missingDims=dims)
                                 for dims in ([180], [180.0], ["180"], 180, None, [True]))):
            self.frames = [frame(machine()), invalid]
            _, report = self.probe(*wait, samples=2, rc=3)
            self.assertEqual(report["reason"], "incomplete_sample")
            self.frames.append(frame(machine(progress=8)))
            _, report = self.probe(*wait, samples=3)
            self.assertEqual(report["reason"], "matched")
            self.assertEqual(read(self.snapshot)["entries"][0]["fields"]["progress"], 8)
        self.frames = [wrong]
        error = self.error("probe", "dump", "--pid", os.getpid(), "--out", self.root / "bad.jsonl",
                           "--timeout", 1, *opts, rc=3)
        self.assertEqual(error["reason"], "incomplete_sample")


@unittest.skipUnless(shutil.which("java") and shutil.which("javac"), "needs JDK")
class EmbeddedAgent(LiveProbeCase):
    def setUp(self):
        super().setUp()
        self.jar, _ = default_artifact_paths()
        compile_fixture(self.root, self.jar, FIXTURES / "ProbeCoverage.java")

    def sample(self, selector, *rows, cap=20, profile=None):
        pack = registry().profile_named(profile)
        options, _ = probe_machine_options(selector, False, pack)
        result = run_fixture(self.root, self.jar, options + ";max=" + str(cap), *rows)
        self.assertEqual(result["probeProtocol"], 21)
        self.frames = [result]
        return result

    def test_r03_precise_class_budget_and_excluded_siblings(self):
        native, ext = "15410:" + EYE, "15410:extension"
        # Apply the previous union without evidence-only IDs as the
        # negative control. The extension would consume the sole slot.
        old = run_fixture(self.root, self.jar, f";filter=={EYE},#15410;max=1", ext, native)
        self.assertEqual(old["machines"][0]["class"], "Extension")
        for cap in (1, 3):
            result = self.sample("MTEEyeOfHarmony", ext, native, cap=cap)
            self.assertEqual([m["x"] for m in result["machines"]], [105])
            self.assertTrue(result["classIdExcluded"])
            opts = ("--machine", "MTEEyeOfHarmony", "--max", cap)
            self.probe(*opts, mode="dump")
            self.probe(*opts, "--until", "progress=25", "--require-match")
            self.result("check", "--snapshot", self.snapshot, "--machine", 15410, "--expect-count", 1, rc=3)
        self.assertEqual(self.sample("MTEEyeOfHarmony", ext, cap=1)["count"], 0)
        self.assertEqual(self.sample("MTEEyeOfHarmony", native, ext, cap=1)["machines"][0]["x"], 104)
        self.assertFalse(self.sample("MTEEyeOfHarmony", native)["classIdExcluded"])
        self.probe("--machine", "MTEEyeOfHarmony", mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--machine", 15410, "--expect-count", 1)
        self.assertEqual(self.sample("15410,MTEEyeOfHarmony", ext, native)["count"], 2)

    def test_f02_same_class_beyond_the_registered_ids(self):
        native = "15410:" + EYE
        for selector in (None, "multiblock", "15410"):
            opts = ["--machine", selector] if selector else []
            for extra in (("999999:" + EYE,), ()):
                result = self.sample(selector, native, *extra)
                if extra and selector != "15410":
                    # Category sampling finds both directions of a conflict:
                    # a known class on another ID and a new class on a known ID.
                    self.assertEqual(result["count"], 2)
                    self.probe(*opts, mode="dump", rc=3)
                    for target in ((), ("--machine", "multiblock"), ("--where", "machineName=MTEEyeOfHarmony")):
                        self.result("check", "--snapshot", self.snapshot, *target, "--expect-count", 1, rc=3)
                    continue
                self.assertEqual(result["excludedClasses"], [EYE] if extra else [])
                self.probe(*opts, mode="dump")
                check = ("check", "--snapshot", self.snapshot)
                self.result(*check, "--machine", "15410", "--expect-count", 1)
                for name in ("MTEEyeOfHarmony", EYE, "Eye of Harmony", "鸿蒙之眼"):
                    self.result(*check, "--machine", name, "--expect-count", 1, rc=3 if extra else 0)
                for clause in ("machine=MTEEyeOfHarmony", "machineName=MTEEyeOfHarmony",
                               "machineDisplay=Eye of Harmony", "fields.machineDisplayZh=鸿蒙之眼",
                               "machineCategory=multiblock"):
                    with self.subTest(selector=selector, extra=extra, clause=clause):
                        broader = selector == "15410" and clause.startswith("machineCategory")
                        self.result(*check, "--where", clause, "--expect-count", 1, rc=3 if extra or broader else 0)
                        self.result(*check, "--where", clause, "--where", "mID=15410", "--expect-count", 1)
                self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--strict",
                            "--machine", "MTEEyeOfHarmony", "--max-changes", 0, rc=3 if extra else 0)
            missing = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"]["scope"].pop(
                "excluded_runtime_classes"))
            self.result("check", "--snapshot", missing, "--machine", "MTEEyeOfHarmony", "--expect-count", 1, rc=3)

    def test_f01_category_collects_unknown_and_foreign_siblings(self):
        opts = ("--machine", "hatch", "--profile", "2.9.0")
        native = "15499:" + HATCH
        old_filter = agent_filter("hatch", registry().profile_named("2.9.0"))
        old = run_fixture(self.root, self.jar, ";filter=" + old_filter, native, "15499:extension")
        self.assertEqual(old["count"], 1)
        for extra in ("extension", OLD):
            result = self.sample("hatch", native, "15499:" + extra, profile="2.9.0")
            self.assertEqual(result["count"], 2)
            self.probe(*opts, mode="dump", rc=3)
            self.result("check", "--snapshot", self.snapshot, "--machine", 15499, "--expect-count", 1, rc=3)
        # Auto can recognize and skip a different category. That
        # narrower selection still cannot prove the whole numeric ID.
        self.sample("hatch", native, "15499:" + OLD)
        self.probe("--machine", "hatch", mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--machine", 15499, "--expect-count", 1, rc=3)
        self.sample("hatch", native, profile="2.9.0")
        self.probe(*opts, mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--machine", 15499, "--expect-count", 1)

    def test_r03_auto_category_budget_respects_unions_and_foreign_siblings(self):
        old, new = "15499:" + OLD, "15499:" + HATCH
        for selector, target in (("hatch", new), ("hatch,15410", "15410:" + EYE)):
            result = self.sample(selector, old, target, cap=1)
            self.assertEqual([m["x"] for m in result["machines"]], [105])
            self.probe("--machine", selector, "--max", 1, mode="dump")
            self.probe("--machine", selector, "--max", 1,
                       "--until", "runtime_full_class=" + target.split(":")[1], "--require-match")
            if selector == "hatch":
                # This hatch has no decoded progress counter.
                self.probe("--machine", selector, "--max", 1, "--until", "progress=25", "--require-match", rc=3)
            result = self.sample(selector, target, old, cap=3)
            self.assertEqual(result["excludedClasses"], [OLD])
            self.probe("--machine", selector, "--max", 3, mode="dump")
            self.result("check", "--snapshot", self.snapshot, "--machine", 15499, "--expect-count", 1, rc=3)
        for union in ("hatch,machine", "hatch,15499", "hatch," + OLD, "hatch,MTEDebugStructureWriter"):
            self.assertEqual(self.sample(union, old, new)["count"], 2, union)
        self.assertEqual(self.sample("hatch", old, new, profile="2.9.0")["count"], 2)

    def test_f02_default_and_explicit_category_include_extensions(self):
        old = run_fixture(self.root, self.jar, ";mbonly=true", "15410:" + EYE, "15410:extension")
        self.assertEqual(old["count"], 1)
        for selector in (None, "gtmultiblock", "multiblock"):
            result = self.sample(selector, "15410:" + EYE, "15410:extension")
            self.assertEqual(result["count"], 2)
            self.probe(*(["--machine", selector] if selector else []), mode="dump")
            self.result("check", "--snapshot", self.snapshot, "--machine", 15410, "--expect-count", 2)
            if selector is None:
                before = self.root / "before.json"
                shutil.copyfile(self.snapshot, before)
                self.sample(None, "15410:" + EYE, "15410:extension", "15410:extension")
                self.probe(mode="dump")
                self.result("diff", "--a", before, "--b", self.snapshot, "--machine", "15410",
                            "--strict", "--max-changes", 0, rc=3)

    def test_f13_exact_numbers_missing_amount_and_decimal_only_difference(self):
        opts = ("--machine", 999999)
        result = self.sample("999999", "999999:measure")
        fields = result["machines"][0]["fields"]
        self.assertEqual(fields["big"]["amount"], 1 << 32)
        self.assertEqual(fields["prec"], (1 << 60) + 1)
        self.assertEqual(fields["decimals"], [{"$decimal": "1.000000000000000001"}])
        for rounded in ("raw.prec=1152921504606846976", "raw.big.amount=0"):
            _, report = self.probe(*opts, "--until", rounded, "--require-match", rc=1)
            self.assertEqual(report["reason"], "samples_exhausted")
        self.probe(*opts, "--until", "raw.prec=1152921504606846977", "--require-match")
        self.probe(*opts, mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--expect", "raw.big.amount=4294967296")
        before = self.root / "before.json"
        shutil.copyfile(self.snapshot, before)
        changed = self.sample("999999", "999999:changed")
        fields["decimals"] = changed["machines"][0]["fields"]["decimals"]
        self.frames = [result]
        self.probe(*opts, mode="dump")
        self.result("diff", "--a", before, "--b", self.snapshot, "--strict", "--max-changes", 0, rc=1)
        diff = ("diff", "--a", before, "--b", self.snapshot, "--strict")
        for mask in (("--allow-field",), ("--max-changes", 0, "--ignore")):
            self.result(*diff, *mask, "raw.decimals[0].$decimal", rc=1)
            self.result(*diff, *mask, "raw.decimals[0]")
        missing = self.sample("999999", "999999:missing")
        self.assertIsNone(missing["machines"][0]["fields"]["missing"]["amount"])
        self.probe(*opts, "--until", "raw.missing.amount=0", "--require-match", rc=3)
        self.probe(*opts, mode="dump", rc=3)
        self.result("check", "--snapshot", self.snapshot, "--expect", "raw.missing.amount=0", rc=3)

    def test_f13_decimal_zero_atomic_counter_and_unsupported_number(self):
        opts = ("--machine", 999999)
        result = self.sample("999999", "999999:decimal")
        values = result["machines"][0]["fields"]
        self.assertEqual(values["counters"], [(1 << 60) + 1])
        self.assertEqual(values["prec"], {"$decimal": "0"})
        self.assertEqual(values["big"]["amount"], {"$decimal": "0.0"})
        for key in ("raw.prec", "raw.big.amount"):
            self.probe(*opts, "--until", key + "!=0", "--require-match", rc=1)
            self.probe(*opts, "--until", key + "=0", "--require-match")
            self.result("check", "--snapshot", self.snapshot, "--expect", key + "=0")
            self.result("check", "--snapshot", self.snapshot, "--expect", key + "!=0", rc=1)
        self.probe(*opts, "--safe-integers", mode="dump")
        self.result("check", "--snapshot", self.snapshot, "--expect", "raw.exact>1")
        before = self.root / "before.json"
        shutil.copyfile(self.snapshot, before)
        diff = ("diff", "--a", before, "--b", self.snapshot, "--strict", "--max-changes", 0)
        self.result(*diff)
        self.sample("999999", "999999:increment")
        self.probe(*opts, mode="dump")
        self.assertEqual(set(self.result(*diff, rc=1)["changes"][0]["fields"]), {"raw"})
        missing = self.sample("999999", "999999:unsupported")["machines"][0]["fields"]
        marker = {"$invalidNumber": True}
        self.assertEqual(missing["counters"], [marker])
        self.assertEqual(missing["limits"], [marker, marker])
        self.assertEqual(missing["scalar"], marker)
        self.probe(*opts, mode="dump", rc=3)
        self.assertEqual(set(read(self.snapshot)["entries"][0]["invalid_fields"]),
                         {"raw.counters[0]", "raw.limits[0]", "raw.limits[1]", "raw.scalar"})
        self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--strict", "--max-changes", 0, rc=3)
