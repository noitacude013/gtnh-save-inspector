"""Independent expectations for capture, selection, live witnesses and replay."""

import json

from tests.test_v13_cli import CommandTest
from tests.test_v132_live import LiveProbeCase, frame, machine
from tests.test_v134_live import runtime
from tests.test_v135_live import EYE, OLD


class ScopeAssertions:
    def compare(self, path, *options, rc=0):
        return self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0,
                           *options, rc=rc)

    def verify_count(self, path, count, *options, rc=0):
        result = self.result("check", "--snapshot", path, "--expect-count", count, *options, rc=rc)
        self.assertEqual(result["status"], {0: "PASS", 1: "FAIL", 3: "INCONCLUSIVE"}[rc])
        return result

    def inconsistent(self, path, count):
        check = self.verify_count(path, count, rc=3)
        diff = self.compare(path, rc=3)
        self.assertIn("scope_conflict", check["scope"]["reasons"])
        self.assertIn("scope_conflict", diff["comparison"]["reasons"])


class OfflineCoverage(ScopeAssertions, CommandTest):
    def test_empty_is_provable_for_an_enumerated_offline_world(self):
        path = self.root / "empty.json"
        self.scan("--all", "--machine", 999999, "--strict", "--out", path)
        self.verify_count(path, 0)
        self.compare(path)

    def test_filtered_rows_need_evidence_for_the_rejected_rows(self):
        path = self.root / "filtered.json"
        self.scan("--profile", "2.8.4", "--all", "--where", "mID!=15410", "--strict", "--out", path)
        self.verify_count(path, 3)
        self.compare(path)
        # Four candidates, of which three survived. Two available IDs or
        # a field census for a different predicate cannot explain those rows.
        for patch in (
            dict(selection=dict(candidates=4, available={"mID": 2}, missing={"mID": 2}, unresolved={"mID": 0})),
            dict(selection=dict(candidates=4, available={"progress": 4}, missing={"progress": 0})),
            dict(selection=dict(candidates=4, available={}, missing={})),
            dict(profile_source="auto"),
        ):
            with self.subTest(patch=patch):
                changed = self.edited(path, lambda d: d["snapshot"]["meta"]["scope"].update(patch))
                self.inconsistent(changed, 3)
        changed = self.edited(path, lambda d: d["snapshot"]["meta"].update(live=True))
        self.inconsistent(changed, 3)

    def test_empty_candidate_census_cannot_verify_a_typo_even_if_status_was_cleared(self):
        path = self.root / "unknown.json"
        result = self.scan("--all", "--machine", 999999, "--where", "misspelled=1",
                           "--out", path, "--strict", rc=3)
        self.assertIn("missing_fields", result["snapshot"]["meta"]["scope"]["reasons"])
        changed = self.edited(path, lambda d: d["snapshot"]["meta"]["scope"].update(
            status="complete", reasons=[], missing_fields=[]))
        self.assertIn("missing_fields", self.verify_count(changed, 0, rc=3)["scope"]["reasons"])
        self.compare(changed, rc=3)

    def test_object_to_number_cannot_prove_zero_violations(self):
        path = self.root / "rows.json"
        self.scan("--all", "--strict", "--out", path)
        for condition in ("fields=0", "fields!=0"):
            with self.subTest(condition=condition):
                flags = ("--where", condition, "--expect-count", 0)
                direct = self.check("--all", *flags, rc=3)
                replay = self.result("check", "--snapshot", path, *flags, rc=3)
                for result in (direct, replay):
                    self.assertIn("missing_fields", result["scope"]["reasons"])
        self.verify_count(path, 0, "--where", "mID=999999")


class OnlineCoverage(ScopeAssertions, LiveProbeCase):
    def test_agent_stamps_are_integers_at_capture_and_replay(self):
        options = ("--all", "--until", "progress=1", "--require-match")
        self.frames = [dict(frame(machine()), tick=-1)]
        self.probe(*options)
        self.verify_count(self.snapshot, 1)
        original = self.root / "valid-time.json"
        original.write_bytes(self.snapshot.read_bytes())
        for key, value in (("time", True), ("tick", False), ("time", []), ("tick", {}),
                           ("time", "not a clock"), ("tick", 1.5), ("time", None)):
            with self.subTest(key=key, value=value):
                self.frames = [dict(frame(machine()), **{key: value})]
                miss, report = self.probe(*options, rc=3)
                self.assertFalse(miss["matched"])
                self.assertEqual(report["reason"], "incomplete_sample")
                self.verify_count(self.snapshot, 0, rc=3)
                if value is not None:
                    changed = self.edited(original, lambda d: d["snapshot"]["meta"]["scope"].update({key: value}))
                    self.verify_count(changed, 1, rc=3)
                    self.compare(changed, rc=3)
        self.frames = [dict(machines=[machine()])]
        self.probe(*options)
        self.verify_count(self.snapshot, 1)

    def test_corrupt_row_cannot_witness_a_hit_on_an_unrelated_field(self):
        opts = ("--machine", 15410, "--profile", "2.8.4", "--until", "mID=15410", "--require-match")
        for key in ("stackSize", "fluidAmount"):
            bad = machine()
            bad["fields"].update({str(i) + key: 1 if i < 31 else "1" for i in range(32)})
            self.frames = [frame(bad)]
            rows, report = self.probe(*opts, rc=3)
            self.assertFalse(rows["matched"])
            self.assertEqual(report["reason"], "invalid_fields")
            self.result("check", "--snapshot", self.snapshot, "--expect", "mID=15410", rc=3)
            self.frames = [frame(bad, machine(x=101))]
            _, report = self.probe(*opts)
            self.assertEqual([w["pos"][0] for w in report["evidence"]["machines"]], [101])
            self.frames = [frame(bad), frame(machine())]
            rows, _ = self.probe(*opts, samples=2)
            self.assertEqual([row["matched"] for row in rows], [False, True])
            self.result("check", "--snapshot", self.snapshot, "--expect", "mID=15410")

    def test_replayed_machine_frames_prove_neither_a_hit_nor_a_complete_miss(self):
        options = ("--machine", 15410, "--profile", "2.8.4", "--dim", 180,
                   "--interval", 100, "--until", "progress=1", "--require-match")
        for first, second, progress in ((200, 100, 1), (0, 0, 1), (0, 0, 0)):
            with self.subTest(first=first, second=second, progress=progress):
                self.frames = [dict(frame(machine(progress=0)), elapsedMs=first),
                               dict(frame(machine(progress=progress)), elapsedMs=second)]
                rows, report = self.probe(*options, samples=2, rc=3)
                self.assertFalse(any(row["matched"] for row in rows))
                self.assertEqual(report["reason"], "incomplete_sample")
                self.verify_count(self.snapshot, 0, rc=3)
                self.compare(self.snapshot, rc=3)

        # A rewind cannot reset the high-water mark. A new sample after it
        # can still witness a hit, even if the host clock went backwards.
        self.frames = [dict(frame(machine(x=i, progress=int(i > 0)), stamp=1000-i), elapsedMs=t)
                       for i, t in enumerate((300, 100, 200, 400))]
        rows, _ = self.probe(*options, samples=4, timeout=0)
        self.assertEqual([row["matched"] for row in rows], [False, False, False, True])
        self.verify_count(self.snapshot, 1)
        self.frames = [frame(machine(progress=0)), frame(machine())]
        self.probe(*options, samples=2)

    def test_live_count_and_comparison_both_require_an_observed_target(self):
        for rows, selector in (([], ()), ([machine()], ("--machine", "91"))):
            with self.subTest(selector=selector):
                self.frames = [frame(*rows)]
                self.probe("--all")
                self.verify_count(self.snapshot, 0, *selector, rc=3)
                diff = self.compare(self.snapshot, *selector, rc=3)
                self.assertIn("live_coverage", diff["comparison"]["reasons"])
        self.verify_count(self.snapshot, 1, "--machine", 15410)
        self.compare(self.snapshot, "--machine", 15410)

    def test_live_count_cannot_hide_identity_conflicts_during_selection(self):
        normal = runtime(15410, EYE, 105)
        # The ID is a multiblock but the observed JVM class is a
        # registered single-block machine. Filtering by category drops it.
        conflict = runtime(15410, OLD)
        for bad in (conflict, dict(machine(91), fields={"mID": 15410})):
            with self.subTest(other=bad):
                self.frames = [frame(normal, bad)]
                options = ("--profile", "2.8.4", "--machine", "multiblock")
                rows, report = self.probe(*options, mode="dump", rc=3)
                self.assertEqual(len(rows), 1)
                self.assertEqual(report["reason"], "identity_conflict")
                self.verify_count(self.snapshot, 1, "--machine", 15410, rc=3)
                self.compare(self.snapshot, "--machine", 15410, rc=3)
                # An unambiguous witness still establishes an existential hit.
                self.probe(*options, "--require-match", "--until", "mID=15410")
        self.frames = [frame(normal, machine(91))]
        self.probe(*options, mode="dump")
        self.verify_count(self.snapshot, 1, "--machine", 15410)
        self.compare(self.snapshot, "--machine", 15410)

        # An older writer kept no proof about conflicts in the omitted row.
        def legacy(document):
            document["tool_version"] = document["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        old = self.edited(self.snapshot, legacy)
        self.verify_count(old, 1, "--machine", "multiblock")
        self.verify_count(old, 1, "--machine", 15410, rc=3)
        self.compare(old, "--machine", 15410, rc=3)

    def test_alias_equivalence_is_based_on_the_requested_jvm_tests(self):
        before = self.root / "before.json"
        self.frames = [frame(runtime(15410, EYE))]
        self.probe("--machine", EYE, mode="dump")
        before.write_bytes(self.snapshot.read_bytes())
        self.probe("--machine", "MTEEyeOfHarmony", mode="dump")
        self.result("diff", "--a", before, "--b", self.snapshot, "--max-changes", 0, "--strict")
        self.verify_count(self.snapshot, 1, "--machine", EYE)
        self.probe("--machine", 15410, mode="dump")
        self.result("diff", "--a", before, "--b", self.snapshot, "--max-changes", 0, "--strict", rc=3)

    def test_live_registration_cannot_be_disguised_as_custom_payload(self):
        self.frames = [frame(runtime(15410, EYE))]
        self.probe("--all", mode="dump")
        self.verify_count(self.snapshot, 1)

        def relabel(document):
            row = document["entries"][0]
            row["machine"] = "Meter"
            row["fields"].pop("machineName")
            row["fields"]["machineCategory"] = "hatch"
        self.inconsistent(self.edited(self.snapshot, relabel), 1)
        alias = self.edited(self.snapshot, lambda d: d["entries"][0].update(extractor="Meter"))
        self.inconsistent(alias, 1)

    def test_short_name_cannot_exclude_an_instance_of_a_qualified_class(self):
        normal = runtime(15410, EYE, 105)
        simple = dict(machine(), **{"class": "MTEEyeOfHarmony"})
        self.frames = [frame(normal, simple)]
        self.probe("--all", mode="dump")
        for name in (EYE, "MTEEyeOfHarmony", "multi.MTEEyeOfHarmony"):
            with self.subTest(name=name):
                self.verify_count(self.snapshot, 1, "--machine", name, rc=3)
                self.compare(self.snapshot, "--machine", name, rc=3)
        for name in ("MTE", 15410):
            self.verify_count(self.snapshot, 2, "--machine", name)
            self.compare(self.snapshot, "--machine", name)
        self.probe("--machine", "MTEEyeOfHarmony", mode="dump", rc=3)
        self.frames = [frame(normal, runtime(15410, "addon.MTEEyeOfHarmony"))]
        self.probe("--all", mode="dump")
        self.verify_count(self.snapshot, 1, "--machine", EYE)
        self.compare(self.snapshot, "--machine", EYE)

    def test_short_name_is_not_a_negative_witness_for_the_same_qualified_class(self):
        condition = "runtime_full_class!=" + EYE
        options = ("--machine", 15410)
        for row, rc in ((dict(machine(), **{"class": "MTEEyeOfHarmony"}), 3),
                        (runtime(15410, EYE), 1), (runtime(15410, "addon.MTEEyeOfHarmony"), 0)):
            with self.subTest(rc=rc):
                self.frames = [frame(row)]
                self.probe(*options, "--until", condition, "--require-match", rc=rc)
                self.probe(*options, mode="dump")
                self.result("check", "--snapshot", self.snapshot, "--expect", condition, rc=rc)
                self.verify_count(self.snapshot, 1, *options, "--where", condition, rc=3 if rc else 0)

    def test_live_writer_metadata_and_trigger_scope_have_to_agree(self):
        self.frames = [frame(machine(), machine(x=110, progress=2))]
        self.probe("--all", "--until", "progress=2", "--require-match")
        self.verify_count(self.snapshot, 1)
        self.compare(self.snapshot)
        for patch in (dict(tool_version="unsupported"), dict(raw_count=3),
                      dict(until_selection=dict(candidates=1, available={"progress": 1}, missing={"progress": 0})),
                      dict(until_selection=dict(candidates=2, available={}, missing={}))):
            changed = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"]["scope"].update(patch))
            self.inconsistent(changed, 1)
        changed = self.edited(self.snapshot, lambda d: d["snapshot"]["meta"].update(live=False))
        self.inconsistent(changed, 1)

    def test_contradictory_frames_cannot_trigger_or_mask_a_later_hit(self):
        options = ("--all", "--until", "progress=2", "--require-match")
        for patch in (dict(count=0), dict(count=True), dict(count=2), dict(elapsedMs=-1),
                      dict(failedDims="180"), dict(missingDims=[93], failedDims=[93])):
            with self.subTest(patch=patch):
                self.frames = [dict(frame(machine(progress=2)), **patch)]
                miss, report = self.probe(*options, rc=3)
                self.assertFalse(miss["matched"])
                self.assertEqual(report["reason"], "incomplete_sample")
                self.frames.append(frame(machine(progress=2, x=8)))
                frames, report = self.probe(*options, samples=2)
                self.assertEqual([sample["matched"] for sample in frames], [False, True])
                self.assertEqual(report["evidence"]["machines"][0]["pos"][0], 8)
        # An honest partial census elsewhere leaves a valid witness usable.
        self.frames = [dict(frame(machine(progress=2)), failedDims=[93])]
        self.probe(*options)

    def test_witness_and_snapshot_share_coordinate_checks(self):
        options = ("--all", "--until", "mID=15410", "--require-match")
        for patch in (dict(chunk=[0, 0]), dict(x=1 << 40), dict(dim=1 << 40), dict(duplicatePosition=1)):
            with self.subTest(patch=patch):
                self.frames = [frame(dict(machine(), **patch))]
                miss, _ = self.probe(*options, rc=3)
                self.assertFalse(miss["matched"])
                self.verify_count(self.snapshot, 1, rc=3)
                self.compare(self.snapshot, rc=3)
        self.frames = [frame(dict(machine(x=-1), chunk=[-1, 6]))]
        self.probe(*options)
        self.verify_count(self.snapshot, 1)
        self.compare(self.snapshot)

    def test_chunk_modified_is_boolean_at_capture_and_replay(self):
        for value, rc in ((True, 0), (False, 1), (1, 3), ("true", 3)):
            with self.subTest(value=value):
                self.frames = [frame(dict(machine(), chunkModified=value))]
                self.probe("--all", "--until", "chunk_modified=true", "--require-match", rc=rc)
                self.result("check", "--snapshot", self.snapshot, "--expect", "chunk_modified=true", rc=rc)


class WireCoverage(LiveProbeCase):
    def emit(self, pid, options, java=None):
        opts = dict(pair.split("=", 1) for pair in options.split(";"))
        damaged = json.dumps(dict(_session=opts["session"], **frame(machine())))
        with open(opts["out"], "a", encoding="utf-8") as stream:
            stream.write(damaged.replace('"mProgresstime": 1', self.inject) + "\n")
        super().emit(pid, options, java)

    def test_duplicate_key_and_rounded_reading_are_not_witnesses(self):
        options = ("--all", "--until", "progress=2", "--require-match")
        for insert in ('"mProgresstime": 0, "mProgresstime": 2',
                       '"mProgresstime": 2.000000000000000001'):
            with self.subTest(insert=insert):
                self.inject = insert
                self.frames = [frame(machine())]
                _, report = self.probe(*options, rc=3)
                self.assertEqual(report["reason"], "incomplete_sample")
                self.frames = [frame(machine(progress=2, x=6))]
                _, report = self.probe(*options)
                self.assertEqual(report["evidence"]["machines"][0]["pos"][0], 6)
