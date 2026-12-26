"""Comparisons distinguish observed changes from unknown or mismatched coverage."""

import copy
from pathlib import Path
import tempfile
import unittest

from gtnh_save_inspector import services
from gtnh_save_inspector.core.snapshot import Snapshot, diff
from gtnh_save_inspector.machines import get_active_profile, set_active_profile


FIXTURE = str(Path(__file__).parent / "fixtures" / "world")


def scope(payload):
    return payload["snapshot"]["meta"]["scope"]


def subset(payload, entries):
    result = copy.deepcopy(payload)
    result["entries"] = copy.deepcopy(entries)
    scope(result)["count"] = len(entries)
    scope(result)["selection"]["candidates"] = len(entries)
    return result


class ComparisonScopeTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_active_profile, get_active_profile())
        set_active_profile(None)
        self.a = services.capture_snapshot(FIXTURE).to_dict()
        self.b = subset(self.a, self.a["entries"][:2])

    def test_complete_capture_allows_real_additions_and_removals(self):
        scope(self.b).update(dims=["DIM_0"], sort="mID", top=100, limit=100)
        self.b["snapshot"]["source"] = "new-backup.zip"
        for row in self.b["entries"]:
            row["dim"] = "DIM_0"
        for first, second, expected in ((self.a, self.b, "removed"), (self.b, self.a, "added")):
            result = diff(first, second)
            self.assertEqual(result["comparison"]["status"], "comparable")
            self.assertEqual(result["comparison"]["compared"], 2)
            self.assertEqual(result["comparison"]["unobserved"], {"a_only": 0, "b_only": 0})
            self.assertEqual([row["status"] for row in result["changes"]], [expected])
            self.assertNotIn("scope", result["meta_diff"])

    def test_mismatched_or_partial_capture_suppresses_false_removals(self):
        for key, value, reason in (
            ("profile", "2.9.0", "profile_mismatch"),
            ("dims", ["DIM-1"], "dims_mismatch"),
            ("bounds", [0, 0, 0, 10, 70, 10], "bounds_mismatch"),
            ("include_fallback", True, "fallback_mismatch"),
            ("machine", "15410", "machine_mismatch"),
            ("where", ["mID!=140"], "where_mismatch"),
            ("kind", "live", "source_mismatch"),
            ("level_name", "Another world", "source_mismatch"),
            ("parse_errors", 1, "parse_errors"),
            ("truncated", True, "limit_reached"),
        ):
            with self.subTest(reason=reason):
                b = copy.deepcopy(self.b)
                scope(b)[key] = value
                if key == "kind":
                    scope(b).pop("selector_exceptions", None)  # Offline-only capture metadata.
                result = diff(self.a, b)
                self.assertEqual(result["changes"], [])
                self.assertEqual(result["comparison"]["status"], "partial")
                self.assertIn(reason, result["comparison"]["reasons"])
                self.assertEqual(result["comparison"]["unobserved"], {"a_only": 1, "b_only": 0})
                raw = diff(self.a, b, allow_partial=True)
                self.assertEqual(raw["changes"][0]["status"], "removed")
                self.assertTrue(raw["changes"][0]["uncertain"])
                self.assertIn(reason, raw["comparison"]["reasons"])

    def test_filtered_membership_can_change_without_a_machine_being_removed(self):
        scope(self.a)["where"] = ["progress > 0", "machineCategory=multiblock"]
        scope(self.b)["where"] = ["machineCategory == 'multiblock'", "progress>0"]
        result = diff(self.a, self.b)
        self.assertEqual(result["comparison"]["reasons"], ["filtered_scope"])
        self.assertFalse(result["changes"])
        self.assertEqual(diff(self.a, self.a)["comparison"]["status"], "comparable")

    def test_trigger_is_a_subset_of_the_loaded_machines(self):
        rows = self.a["entries"]
        common = dict(candidates=rows, sample={"machines": [{}] * 3}, dims=[0], until="mID=15410")
        full = Snapshot(source="live:14", entries=rows, meta=services.live_metadata(
            **common, entries=rows, role="watch",
        )).to_dict()
        trigger = Snapshot(source="live:14", entries=rows[:1], meta=services.live_metadata(
            **common, entries=rows[:1], role="trigger",
        )).to_dict()
        result = diff(trigger, full)
        self.assertEqual(result["changes"], [])
        self.assertEqual(result["comparison"]["unobserved"]["b_only"], 2)
        self.assertIn("live_coverage", result["comparison"]["reasons"])
        self.assertIn("where_mismatch", result["comparison"]["reasons"])
        self.assertEqual(diff(trigger, trigger)["comparison"]["status"], "comparable")

    def test_canonical_positions_survive_lookup_and_duplicates_are_never_overwritten(self):
        row = self.a["entries"][0]
        self.assertIs(services.snapshot_entry(self.a, "DIM_0", row["pos"]), row)
        self.assertIsNone(services.snapshot_entry(self.a, "DIM_0", [42, 64, 42]))
        duplicate = dict(row, dim="0", fields={"progress": -1000})
        b = subset(self.a, self.a["entries"] + [duplicate])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            services.snapshot_entry(b, 0, row["pos"])
        self.assertEqual(services.assess_snapshot(b)["duplicates"], 1)
        for raw in (False, True):
            result = diff(self.a, b, allow_partial=raw)
            self.assertEqual(result["changes"], [])
            self.assertEqual(result["comparison"]["compared"], 2)
            self.assertEqual(result["comparison"]["duplicates"], {"a": 0, "b": 1})
            self.assertIn("duplicate_positions", result["comparison"]["reasons"])

    def test_invalid_positions_are_excluded_and_cannot_manufacture_removals(self):
        b = copy.deepcopy(self.a)
        b["entries"][0]["pos"] = [None, 49, 1]
        result = diff(self.a, b)
        self.assertEqual(result["changes"], [])
        self.assertIn("invalid_positions", result["comparison"]["reasons"])
        self.assertEqual(result["comparison"]["invalid"]["b"], 1)
        self.assertEqual(services.assess_snapshot(b)["status"], "partial")

    def test_projection_limits_field_comparison_to_visible_values(self):
        b = copy.deepcopy(self.a)
        b["snapshot"]["meta"]["scope"] = services.project_scope(
            scope(b), fields=["progress"], entries=b["entries"],
        )
        for entry in b["entries"]:
            entry["fields"] = {"progress": entry["fields"].get("progress")}
        b["entries"][0]["fields"]["progress"] += 87
        result = diff(self.a, b)
        self.assertIn("field_mismatch", result["comparison"]["reasons"])
        self.assertEqual(len(result["changes"]), 1)
        self.assertEqual(list(result["changes"][0]["fields"]), ["progress"])
        self.assertEqual(result["changes"][0]["fields"]["progress"]["delta"], 87)
        self.assertGreater(result["comparison"]["unobserved_fields"], 0)

    def test_extreme_finite_values_keep_a_json_safe_difference(self):
        b = copy.deepcopy(self.a)
        self.a["entries"][0]["fields"] = {"float": -1e308, "integer": 10 ** 500}
        b["entries"][0]["fields"] = {"float": 1e308, "integer": 0.25}
        changes = diff(self.a, b)["changes"][0]["fields"]
        self.assertEqual(changes["float"], {"before": -1e308, "after": 1e308, "delta": None})
        self.assertIsNone(changes["integer"]["delta"])

    def test_nested_projection_does_not_compare_the_entire_parent_dictionary(self):
        a = subset(self.a, self.a["entries"][:1])
        a["entries"][0]["fields"] = {"stored": {"fluid.hydrogen": 0, "other": 42}}
        b = copy.deepcopy(a)
        b["snapshot"]["meta"]["scope"] = services.project_scope(
            scope(b), fields=["stored.fluid.hydrogen"], entries=b["entries"],
        )
        b["entries"][0]["fields"] = {"stored": {"fluid.hydrogen": 0}}
        self.assertEqual(diff(a, b)["changes"], [])
        b["entries"][0]["fields"]["stored"]["fluid.hydrogen"] = 8
        changes = diff(a, b)["changes"]
        self.assertEqual(changes[0]["fields"]["stored.fluid.hydrogen"]["delta"], 8)

    def test_incorrect_scope_shape_or_record_count_is_unknown(self):
        for key, value in (
            ("count", 500), ("selection", "bad"), ("selection", {"candidates": []}),
            ("projection", None), ("dims", [[1]]), ("bounds", {"x": 0}), ("where", [42]),
            ("where", ["oops"]), ("fields", 2), ("reasons", {"error": True}), ("stats", []),
            ("profile", []), ("machine", {"id": 1}), ("status", ["complete"]),
        ):
            with self.subTest(key=key, value=value):
                b = copy.deepcopy(self.b)
                scope(b)[key] = value
                assessed = services.assess_snapshot(b)
                self.assertEqual(assessed["status"], "unknown")
                self.assertEqual(assessed["reasons"], ["invalid_scope"])
                self.assertIsInstance(assessed["selection"], dict)
                self.assertEqual(assessed["count"], 2)
                self.assertEqual(diff(self.a, b)["changes"], [])
                self.assertEqual(diff(self.a, b)["comparison"]["status"], "unknown")

    def test_legacy_raw_sets_are_labeled_and_mixed_sets_are_not_assumed_complete(self):
        self.a["snapshot"]["meta"].pop("scope")
        self.assertEqual(services.assess_snapshot(self.a)["reasons"], ["missing_scope"])
        self.assertEqual(diff(self.a, self.b)["changes"], [])
        self.b["snapshot"]["meta"].pop("scope")
        legacy = diff(self.a, self.b)
        self.assertEqual(legacy["comparison"]["status"], "unknown")
        self.assertEqual(legacy["changes"][0]["status"], "removed")
        self.assertTrue(legacy["changes"][0]["uncertain"])
        self.b["snapshot"]["meta"]["dims"] = ["DIM-1"]
        self.assertFalse(diff(self.a, self.b)["changes"])

    def test_file_api_requires_opt_in_for_unscoped_legacy_additions(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = str(Path(tmp) / "old-a.json")
            after = str(Path(tmp) / "old-b.json")
            for path, data in ((before, self.a), (after, self.b)):
                Snapshot(source="old", entries=data["entries"], tool_version="1.2").save(path)
            status = services.snapshot_summary(before)["scope"]
            self.assertEqual(status["reasons"], ["missing_scope"])
            result = services.diff_files(before, after)
            self.assertEqual(result["changes"], [])
            self.assertEqual(result["comparison"]["unobserved"], {"a_only": 1, "b_only": 0})
            raw = services.diff_files(before, after, allow_partial=True)
            self.assertEqual(raw["changes"][0]["status"], "removed")
            self.assertTrue(raw["changes"][0]["uncertain"])

    def test_qualified_additions_and_removals_on_complete_files_keep_machine_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = str(Path(tmp) / "full.json")
            after = str(Path(tmp) / "short.json")
            for path, data in ((before, self.a), (after, self.b)):
                Snapshot(source="save", entries=data["entries"], meta=data["snapshot"]["meta"]).save(path)
            for wanted in ("140", "砖高炉", "Bricked Blast Furnace", "BrickedBlast", "MTEBrickedBlastFurnace"):
                with self.subTest(wanted=wanted):
                    removed = services.diff_files(before, after, machine=wanted)
                    added = services.diff_files(after, before, machine=wanted)
                    self.assertEqual(removed["comparison"]["status"], "comparable")
                    self.assertEqual(added["comparison"]["status"], "comparable")
                    self.assertEqual(removed["changes"][0]["status"], "removed")
                    self.assertEqual(added["changes"][0]["status"], "added")
            self.assertFalse(services.diff_files(before, after, machine="14")["changes"])

    def test_file_diff_filters_resolve_both_sides_of_machine_replacement(self):
        old = self.a["entries"][0]
        new = self.a["entries"][2]
        b = copy.deepcopy(self.a)
        b["entries"][0].update(machine=new["machine"], fields=new["fields"])
        with tempfile.TemporaryDirectory() as tmp:
            paths = [str(Path(tmp) / name) for name in ("before.json", "after.json.gz")]
            for path, payload in zip(paths, (self.a, b)):
                Snapshot(source=path, entries=payload["entries"], meta=payload["snapshot"]["meta"]).save(path)
            self.assertEqual(services.snapshot_summary(paths[0])["scope"]["status"], "complete")
            for wanted in ("15410", "EyeOfHarmony", "MTEEyeOfHarmony", "鸿蒙之眼",
                           "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony",
                           "140", "Bricked Blast Furnace", "砖高炉"):
                with self.subTest(wanted=wanted):
                    result = services.diff_files(*paths, machine=wanted)
                    self.assertEqual(len(result["changes"]), 1)
                    change = result["changes"][0]
                    self.assertEqual(change["machine_before"], old["machine"])
                    self.assertEqual(change["machine_after"], new["machine"])
            self.assertFalse(services.diff_files(*paths, machine="154")["changes"])
            self.assertFalse(services.diff_files(*paths, machine="MTEPurificationUnitClarifier")["changes"])
