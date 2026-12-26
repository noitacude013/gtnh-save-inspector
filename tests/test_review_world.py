"""Regression cases for offline scan evidence (v1.3 review)."""

import json
from unittest import mock
import zipfile

from gtnh_save_inspector import services
from gtnh_save_inspector.core.region import RegionError, RegionFile
from gtnh_save_inspector.core.preview import fingerprint, preview_unknown
from gtnh_save_inspector.core.snapshot import diff, matches_machine, remaining_fields
from gtnh_save_inspector.extractors.base import Extractor
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class WorldReviewTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "test-world"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Review"}}))

    def write(self, *tes):
        self.region.write_bytes(build_region({0: list(tes)}))

    def query(self, *args, rc=3):
        return self.result("check", "--world", self.world, "--profile", "2.8.4", *args, rc=rc)

    def test_categories_select_structured_fields_including_saved_rows(self):
        data = self.scan("--all", "--profile", "2.8.4")
        for category in ("machine", "pipe", "hatch", "other", "storage", "multiblock"):
            expected = [row for row in data["entries"]
                        if row["fields"]["machineCategory"] == category]
            result = self.scan("--profile", "2.8.4", "--machine", category, "--strict")
            self.assertEqual(result["entries"], expected)
            self.assertEqual([row for row in data["entries"] if matches_machine(row, category)],
                             expected)
        self.assertFalse(matches_machine({"machine": "MTEOtherThing", "fields": {}}, "other"))

    def test_mass_fabricator_names_need_exact_case(self):
        self.write(dict(TILE_ENTITIES[0], mID=461))
        for name, count in (("MTEMassFabricator", 0), ("MTEMassfabricator", 1)):
            self.query("--machine", name, "--expect-count", count, rc=0)
        err = self.error("scan", "--world", self.world, "--machine", "mtemassfabricator")
        self.assertIn("ambiguous", err["error"])
        data = services.capture_snapshot(str(self.world), include_fallback=True)
        row = data.entries[0]
        self.assertFalse(matches_machine(row, "MTEMassFabricator"))
        self.assertTrue(matches_machine(row, "MTEMassfabricator"))

    def test_mask_ignores_both_copies_of_an_extracted_scalar(self):
        a, b = self.root / "a.json", self.root / "b.json"
        for key, path in (("broken", a), ("fixed", b)):
            self.write(dict(TILE_ENTITIES[0], shutDownReason={"key": key, "other": 3}))
            self.result("scan", "--world", self.world, "--out", path)
        options = ("diff", "--a", a, "--b", b)
        mask = "shutDownReason.key,shutdown"
        self.assertEqual(self.result(*options, "--allow-field", mask)["unexpected"], 0)
        self.assertEqual(self.result(*options, "--ignore", mask, "--max-changes", 0)["count"], 0)
        self.result(*options, "--ignore", "shutDownReason,shutdown", "--max-changes", 0)

    def test_independent_literal_path_preserves_nested_change(self):
        fields = {"tag": {"before": {"key": "A"}, "after": {"key": "B"}},
                  "tag.key": {"before": "A", "after": "different"}}
        self.assertEqual(remaining_fields(fields, {"tag.key"}), {"tag": fields["tag"]})
        fields["tag.key"]["after"] = "B"
        self.assertEqual(remaining_fields(fields, {"tag.key"}), {"tag": fields["tag"]})

    def test_plugin_payload_is_separate_from_machine_registration(self):
        payload = {"temperature": 100}

        class Custom(Extractor):
            name = "custom"

            def extract(self, te):
                return payload

        self.write(TILE_ENTITIES[0])
        with mock.patch.object(services, "find_extractor", return_value=Custom()):
            snap = services.capture_snapshot(str(self.world), include_fallback=True)
        path = self.root / "plugin.json"
        snap.save(str(path))
        self.assertEqual(payload, {"temperature": 100})
        row = services.load_snapshot(str(path))["entries"][0]
        self.assertEqual(row["machine"], "custom")
        self.assertEqual(row["fields"]["mID"], 15410)
        for name in ("15410", "MTEEyeOfHarmony", "multiblock", "custom"):
            self.assertTrue(matches_machine(row, name), name)
        self.result("check", "--snapshot", path, "--machine", "15410", "--expect-count", 0, rc=1)
        self.write(dict(id="mod:thermometer", mID=92, x=1, y=1, z=1))
        with mock.patch.object(services, "find_extractor", return_value=Custom()):
            data = services.scan(str(self.world), mte="92")
        self.assertTrue(matches_machine(data["entries"][0], "92"))
        self.assertNotIn("machineClass", data["entries"][0]["fields"])

    def test_inconsistent_header_is_a_gap_including_point_selection(self):
        for offset, count in ((0, 1), (2, 0), (1, 1)):
            raw = bytearray(build_region({0: [TILE_ENTITIES[0]]}))
            raw[:4] = bytes((0, 0, offset, count))
            self.region.write_bytes(raw)
            with self.assertRaises(RegionError):
                RegionFile(raw).read_slot_bytes(0)
            for extra in ((), ("--pos", "1,49,1")):
                result = self.query("--machine", 15410, "--expect-count", 0, *extra)
                self.assertEqual(result["scope"]["parse_errors"], 1)

    def test_invalid_position_cannot_prove_absence(self):
        for axis in ("x", "y", "z"):
            te = dict(TILE_ENTITIES[0])
            del te[axis]
            self.write(te)
            for extra in ((), ("--pos", "1,49,1"), ("--box", "0,0,0,15,255,15")):
                result = self.query("--machine", 15410, "--expect-count", 0, *extra)
                self.assertIn("invalid_positions", result["scope"]["reasons"])
        # Even with a missing Z, X=1 cannot refer to an X=2 block.
        self.query("--machine", 15410, "--expect-count", 0, "--pos", "2,49,1", rc=0)

    def test_misplaced_chunk_or_entity_preserves_rows_but_marks_partial(self):
        for slot, x in ((0, 17), (1, 17)):
            self.region.write_bytes(build_region({slot: [dict(TILE_ENTITIES[0], x=x)]},
                                                 positions={slot: (0, 0)}))
            result = self.query("--machine", 15410, "--expect-count", 1)
            self.assertEqual(result["observations"]["count"], 1)
            self.assertIn("parse_errors", result["scope"]["reasons"])

    def test_hidden_entities_participate_in_position_check(self):
        for te in (TILE_ENTITIES[1], {"id": "Chest"}):
            self.write(TILE_ENTITIES[0], dict(te, x=1, y=49, z=1))
            for options in ((), ("--machine", 15410), ("--all",)):
                result = self.query("--pos", "1,49,1", "--expect-count", 1, *options)
                self.assertEqual(result["scope"]["duplicates"], 1)

    def test_boolean_state_change_has_no_numeric_delta(self):
        def doc(active):
            return {"entries": [{"machine": "unit", "dim": "DIM_1", "pos": [1, 1, 1],
                                 "fields": {"active": active}}]}
        for old, new in ((False, True), (True, False), (True, 1)):
            result = diff(doc(old), doc(new))
            self.assertIsNone(result["changes"][0]["fields"]["active"]["delta"])

    def test_multiple_independent_roots_are_not_silently_selected(self):
        self.write(TILE_ENTITIES[0])
        path = self.root / "multi.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name in ("Beta", "Alpha"):
                archive.write(self.world / "level.dat", name + "/level.dat")
                archive.write(self.region, name + "/region/r.0.0.mca")
        err = self.error("check", "--world", path, "--expect-count", 0)
        self.assertIn("multiple worlds", err["error"])
        path.unlink()  # The rejected archive must not stay open on Windows.

    def capture_preview(self, name, number):
        tank = {f"k{i}": i for i in range(8)}
        tank["amount"] = number
        self.write(dict(TILE_ENTITIES[0], customTank=tank,
                        customData=Raw(7, bytes(32) + bytes([number])),
                        customList=(3, list(range(8)) + [number])))
        path = self.root / name
        result = self.result("scan", "--world", self.world, "--out", path, "--strict")
        self.assertEqual(result["entries"], services.load_snapshot(str(path))["entries"])
        return path

    def test_truncation_digests_expose_omitted_changes(self):
        a = self.capture_preview("a.json", 100)
        b = self.capture_preview("b.json.gz", 200)
        row = services.load_snapshot(str(a))["entries"][0]
        self.assertNotIn("_preview_hashes", row["fields"])
        self.assertNotIn("amount", row["fields"]["extra"]["customTank"])
        self.assertTrue(preview_unknown(row, "extra.customTank.amount"))
        self.assertFalse(preview_unknown(row, "extra.customTank.k0"))
        self.assertFalse(preview_unknown(row, "extra.nonexistent"))
        self.assertEqual(row["fields"], services.load_snapshot(str(b))["entries"][0]["fields"])
        args = ("diff", "--a", a, "--b", b)
        report = self.result(*args, "--max-changes", 0, rc=1)
        changes = report["changes"][0]["fields"]
        self.assertEqual({v["preview_path"] for v in changes.values()},
                         {"extra.customData", "extra.customList", "extra.customTank"})
        self.result(*args, "--ignore", "extra", "--max-changes", 0)
        self.result(*args, "--allow-field", "extra.customTank,extra.customData,extra.customList")
        self.result(*args, "--allow-field", "extra.customTank", rc=1)
        self.result("diff", "--a", a, "--b", a, "--max-changes", 0)

    def test_hidden_requirement_is_unknown_not_missing(self):
        a = self.capture_preview("a.json", 100)
        self.result("check", "--snapshot", a, "--require-field", "extra.customTank.amount", rc=3)
        self.result("check", "--snapshot", a, "--require-field", "extra.customTank.k0")
        self.result("check", "--snapshot", a, "--require-field", "extra.nonexistent", rc=1)

    def test_older_previews_produce_explicit_warning_without_false_content_change(self):
        a = self.capture_preview("a.json", 100)
        legacy = services.load_snapshot(str(a))
        legacy["tool_version"] = "1.2"
        legacy["entries"][0].pop("preview_hashes")
        legacy["entries"][0].pop("preview_count")
        b = self.root / "legacy.json"
        b.write_text(json.dumps(legacy), encoding="utf8")
        report = self.result("diff", "--a", a, "--b", b, "--strict", rc=3)
        self.assertEqual(report["comparison"]["preview_unverified"], 3)
        self.assertEqual(report["changes"], [])
        report = self.result("diff", "--a", b, "--b", b, "--strict", rc=3)
        self.assertTrue(report["comparison"]["preview_warning"])
        self.assertEqual(self.result("diff", "--a", b, "--b", b)["status"], "PARTIAL")

    def test_fingerprints_are_order_independent_for_compounds_and_type_aware(self):
        self.assertEqual(fingerprint({"k": 1, "x": b"z"}), fingerprint({"x": b"z", "k": 1}))
        self.assertNotEqual(fingerprint([1, 2]), fingerprint([2, 1]))
        self.assertNotEqual(fingerprint([1, 2]), fingerprint([True, 2]))
        self.assertNotEqual(fingerprint(b"z"), fingerprint("z"))

    def test_preview_evidence_uses_the_decoded_name(self):
        items = {f"slot{i}": i for i in range(10)}
        self.write(dict(TILE_ENTITIES[0], eyeOfHarmonyOutputitemOutput=items))
        entry = services.scan(str(self.world))["entries"][0]
        self.assertIn("itemOutput", entry["preview_hashes"])
        self.assertTrue(preview_unknown(entry, "itemOutput.slot9"))
        self.assertFalse(preview_unknown(entry, "itemOutput.slot1"))
