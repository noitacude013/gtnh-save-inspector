"""Cross-version assertions for bounded data, native strings and plugin fields."""

import json
from unittest import mock
import warnings

from gtnh_save_inspector import services
from gtnh_save_inspector.core.nbt import NbtError, parse_nbt
from gtnh_save_inspector.core.preview import fingerprint
from gtnh_save_inspector.filters import resolve_field
from tests._build import gzipped, nbt_root
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest, WORLD


def tank(x):
    return {**{str(i): i for i in range(10)}, "x": x}


class PreviewReviewTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "world"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Preview"}}))
        self.source = ("--world", self.world, "--profile", "2.8.4")
        self.a, self.b = self.root / "a.json", self.root / "b.json"

    def capture(self, path, data, rc=0):
        self.region.write_bytes(build_region({0: [dict(TILE_ENTITIES[0], **data)]}))
        return self.result("scan", *self.source, "--strict", "--out", path, rc=rc)["entries"][0]

    def compare(self, *args, rc=0):
        return self.result("diff", "--a", self.a, "--b", self.b, *args, rc=rc)

    def edit(self, path, version, edit):
        data = json.loads(path.read_bytes())
        row = data["entries"][0]
        if version:
            data["tool_version"] = version
            data["snapshot"]["meta"]["scope"]["tool_version"] = version
            row.pop("preview_count", None)
        edit(row)
        path.write_text(json.dumps(data), encoding="utf8")

    def test_literal_dotted_name_wins_before_both_caps(self):
        for parent, count in (("bundle", 7), ("", 31)):
            values = {"box.sub": 99, "box": {"sub": 1}, **{f"k{i}": i for i in range(count)}}
            name = "extra.bundle.box.sub" if parent else "extra.box.sub"
            entry = self.capture(self.a, {parent: values} if parent else values)
            self.assertEqual(resolve_field(entry, name), 99)
            for source in (self.source, ("--snapshot", self.a)):
                self.result("check", *source, "--where", name + "=99", "--expect-count", 0, rc=1)
                self.result("check", *source, "--expect", name + "=1", rc=1)
                self.result("check", *source, "--expect", name + "=99")

    def test_more_collisions_than_slots_never_selects_the_other_value(self):
        values = {}
        for i in range(12):
            values[f"box{i}"] = {"sub": 1}
            values[f"box{i}.sub"] = 99
        entry = self.capture(self.a, {"bundle": values})
        for i in range(12):
            self.assertIn(resolve_field(entry, f"extra.bundle.box{i}.sub"), (99, None))
        self.result("check", "--snapshot", self.a, "--where", "extra.bundle.box9.sub=99",
                    "--expect-count", 0, rc=3)

    def test_old_hidden_dotted_key_is_unknown_but_a_visible_sibling_is_known(self):
        values = {"box": {"sub": 1}, **{f"k{i}": i for i in range(7)}, "z": 99}
        entry = self.capture(self.a, {"bundle": values})
        self.assertEqual(resolve_field(entry, "extra.bundle.box.sub"), 1)
        self.edit(self.a, "1.3.1", lambda r: r["preview_hashes"].update(
            {"extra.bundle": fingerprint({"box.sub": 99})}))
        args = ("check", "--snapshot", self.a)
        self.result(*args, "--where", "extra.bundle.box.sub=99", "--expect-count", 0, rc=3)
        self.result(*args, "--require-field", "extra.bundle.box.sub", rc=3)
        self.result(*args, "--expect", "extra.bundle.box.sub=1", rc=3)
        self.result(*args, "--expect", "extra.bundle.k1=1")

    def test_item_state_is_compared_before_and_after_the_display_limit(self):
        for extra in ([], list("abcdz"), [f"k{i}" for i in range(30)]):
            def item(energy, count=1):
                tag = {"id": 1, "Damage": 0, "Count": count, **dict.fromkeys(extra, 0),
                       "tag": {"energy": energy}}
                return {"mID": 15331, "eHold": tag}

            left = self.capture(self.a, item(1))
            right = self.capture(self.b, item(2))
            self.assertEqual(left["fields"]["heldItem"], {"id": 1, "count": 1, "damage": 0})
            self.assertEqual(left["fields"], right["fields"])
            change = self.compare("--max-changes", 0, rc=1)["changes"][0]
            self.assertIn("heldItem.__omitted__", change["fields"])
            self.compare("--ignore", "heldItem.count", "--max-changes", 0, rc=1)
            self.compare("--allow-field", "heldItem")
            self.capture(self.b, item(1, count=2))
            self.compare("--ignore", "heldItem.count", "--max-changes", 0)
            self.capture(self.b, item(1))
            self.compare("--max-changes", 0)

    def test_old_item_summary_cannot_prove_zero_changes(self):
        for path in (self.a, self.b):
            self.capture(path, {"mID": 15331, "eHold": {"id": 1, "Count": 1}})
            self.edit(path, "1.3.1", lambda row: None)
        result = self.compare("--max-changes", 0, rc=3)
        self.assertIn("preview_unverified", result["comparison"]["reasons"])
        self.assertEqual(result["changes"], [])

    def test_hidden_stack_nan_is_rejected_and_control_ids_are_not_items(self):
        item = {"id": 1, "Count": 1, "tag": {"energy": float("nan")}}
        row = self.capture(self.a, {"mID": 15331, "eHold": item}, rc=3)
        self.assertIn("heldItem", row["invalid_fields"])
        self.result("check", "--snapshot", self.a, "--expect-count", 1, rc=3)
        fields = self.capture(self.b, {"gt.covers": {"id": 1, "mode": "safe"},
                                       "shutDownReason": {"key": "idle", "id": 10}})["fields"]
        self.assertEqual(fields["gt.covers"], {"id": 1, "mode": "safe"})
        self.assertEqual(fields["gt.covers.mode"], "safe")
        self.assertEqual(fields["shutDownReason"]["key"], "idle")

    def test_plugin_payload_is_queryable_despite_selector_metadata(self):
        plugin = self.root / "meter.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "ReadyMeter"
    priority = 1
    def matches(self, te):
        return te.get("mID") == 15410
    def extract(self, te):
        return {"extractor": "shadow", "source_identity": "shadow", "machine": "sensor",
                "fields.extractor": "literal", "fields.xxx": "legacy"}
""", encoding="utf8")
        options = ("--world", WORLD, "--profile", "2.8.4", "--machine", "15410")
        row = self.result("--plugin", plugin, "scan", *options, "--strict", "--out", self.a,
                          "--fields", "fields.extractor,fields.source_identity,"
                          "fields.fields.extractor,fields.fields.xxx")["entries"][0]
        self.assertEqual(row["fields"], {"extractor": "shadow", "source_identity": "shadow",
                                         "fields.extractor": "literal", "fields.xxx": "legacy"})
        self.assertEqual(row["extractor"], "ReadyMeter")
        for source in (("--plugin", plugin, "check", *options),
                       ("check", "--snapshot", self.a, "--machine", "15410")):
            for key in ("extractor", "source_identity"):
                self.result(*source, "--where", key + "=shadow", "--expect-count", 0, rc=1)
                self.result(*source, "--where", "fields." + key + "=shadow",
                            "--expect", key + "=shadow", "--expect-count", 1)
            self.result(*source, "--expect", "machine=ReadyMeter", "--expect", "fields.machine=sensor")
            self.result(*source, "--where", "fields.fields.xxx=legacy", "--expect-count", 1,
                        "--expect", "fields.fields.extractor=literal", "--expect", "fields.extractor=shadow")

    def test_reason_keys_are_read_before_compaction(self):
        args = {f"param{i}": i for i in range(8)}
        data = {"shutDownReason": {"key": "broken", **args},
                "checkRecipeResult": {"key": "blocked", **args}}
        self.capture(self.a, data)
        for source in (self.source, ("--snapshot", self.a)):
            self.result("check", *source, "--require-field", "shutdown,checkRecipe",
                        "--expect", "shutdown=broken", "--expect", "checkRecipe=blocked")

    def test_literal_root_uses_consistent_masks_across_writers(self):
        for child in (False, True):
            for path, n in ((self.a, 1), (self.b, 2)):
                value = {"data": tank(n)} if child else tank(n)
                self.capture(path, {"gt.covers": value})
            for version in (None, "1.3.1", "1.3"):
                if version:
                    for path in (self.a, self.b):
                        self.edit(path, version, lambda row: row.update(preview_hashes={
                            k.replace("%2E", "."): v for k, v in row["preview_hashes"].items()}))
                self.compare("--ignore", "gt.covers", "--max-changes", 0)
                self.compare("--allow-field", "gt.covers")
                self.compare("--ignore", "gt", "--max-changes", 0, rc=1)
                self.compare("--allow-field", "gt", rc=1)
            self.capture(self.b, {"gt.covers": {"data": tank(1)} if child else tank(1)})
            self.compare("--strict", "--max-changes", 0)

    def test_array_mask_keeps_stderr_clean_with_warning_errors(self):
        self.capture(self.a, {"tanks": (10, [{"fluids": tank(1)}])})
        self.capture(self.b, {"tanks": (10, [{"fluids": tank(2)}])})
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            self.compare("--ignore", "extra.tanks[0].fluids", "--max-changes", 0)

    def test_literal_marker_does_not_prevent_dotted_root_migration(self):
        value = {"...": "literal", **tank(1)}
        self.capture(self.b, {"gt.covers": value})
        self.capture(self.a, {"gt.covers": value})
        self.edit(self.a, "1.3.1", lambda row: row["preview_hashes"].update(
            {"gt.covers": row["preview_hashes"].pop("gt%2Ecovers")}))
        self.compare("--strict", "--max-changes", 0)
        self.capture(self.b, {"gt.covers": dict(value, x=3)})
        self.compare("--ignore", "gt.covers", "--max-changes", 0)
        self.compare("--ignore", "gt", "--max-changes", 0, rc=1)

    def test_partial_evidence_is_not_comparable_even_if_both_lost_the_same_digest(self):
        for version in (None, "1.3.1", "1.3"):
            for path, n in ((self.a, 1), (self.b, 2)):
                self.capture(path, {"box": tank(n), "box2": tank(3)})
                self.edit(path, version, lambda r: r["preview_hashes"].pop("extra.box"))
            result = self.compare("--max-changes", 0, "--strict", rc=3)
            self.assertIn("preview_unverified", result["comparison"]["reasons"])
            self.assertEqual(result["comparison"]["preview_unverified"], 1)
            self.assertEqual(result["changes"], [])

    def test_actual_marker_shaped_data_is_not_an_omission(self):
        for path in (self.a, self.b):
            self.capture(path, {"stuff": {"...": "1 more"}, "list": (8, ["... 3 more"]),
                                "custom": {"length": 220, "hex": "11"}})
        self.compare("--strict", "--max-changes", 0)
        self.result("check", "--snapshot", self.a, "--require-field", "extra.stuff.no", rc=1)

    def test_different_visible_keys_keep_only_verified_sibling_changes(self):
        def simulate_older_order(row):
            row["fields"]["extra"]["box"] = {**{str(i): i for i in range(9, 1, -1)},
                                              "...": "2 more"}
            row["preview_hashes"]["extra.box"] = fingerprint({"0": 0, "1": 1})

        data = {"box": {str(i): i for i in range(10)}, "sibling": 7}
        self.capture(self.a, data)
        self.edit(self.a, "1.3", simulate_older_order)
        self.capture(self.b, data)
        result = self.compare("--strict", "--max-changes", 0, rc=3)
        self.assertIn("preview_unverified", result["comparison"]["reasons"])
        self.assertEqual(result["changes"], [])
        self.capture(self.b, dict(data, sibling=8))
        change = self.compare("--strict", rc=3)["changes"][0]["fields"]["extra"]
        self.assertEqual(change["before"]["box"], change["after"]["box"])
        self.assertEqual((change["before"]["sibling"], change["after"]["sibling"]), (7, 8))

    def test_nonfinite_flags_cannot_prove_true_or_false(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            row = self.capture(self.a, {"mActive": bad}, rc=3)
            self.assertTrue({"mActive", "active"} <= set(row["invalid_fields"]))
            for source in (self.source, ("--snapshot", self.a)):
                self.result("check", *source, "--expect", "active=true", rc=3)
                self.result("check", *source, "--expect", "active=false", rc=3)
        self.capture(self.a, {"mActive": 1})
        self.result("check", "--snapshot", self.a, "--expect", "active=true")

    def test_java_modified_utf8_round_trip_and_distinct_changes(self):
        # Bytes from DataOutputStream.writeUTF for U+1F600 / U+1F601.
        for path, code, last in ((self.a, "\U0001f600", 0x80), (self.b, "\U0001f601", 0x81)):
            raw = b"\xed\xa0\xbd\xed\xb8" + bytes([last])

            def java_root(data):
                return nbt_root(data).replace(b"ABCDEF", raw).replace(b"xx", b"\xc0\x80")

            self.assertEqual(parse_nbt(java_root({"ABCDEF": "xx"})), {code: "\0"})
            self.assertEqual(parse_nbt(nbt_root({"note": "中文" + code}))["note"], "中文" + code)
            with mock.patch("tests.test_region.nbt_root", java_root):
                self.capture(path, {"note": "ABCDEF"})
            self.result("check", "--snapshot", path, "--expect", "extra.note=" + code)
            self.result("check", *self.source, "--where", "extra.note=" + code, "--expect-count", 0, rc=1)
        self.compare("--max-changes", 0, rc=1)
        for invalid in (b"\xed\xa0\xbd", b"\xed\xb8\x80", b"\xff\xff\xff"):
            with self.assertRaises(NbtError):
                parse_nbt(nbt_root({"x": "ABC"}).replace(b"ABC", invalid))

    def test_only_old_ambiguous_java_text_is_flagged(self):
        for count in (1, 6):
            self.capture(self.a, {"note": "\ufffd" * count})
            self.result("check", "--snapshot", self.a, "--expect-count", 1)
            self.edit(self.a, "1.3.1", lambda row: None)
            expected = 3 if count == 6 else 0
            self.result("check", "--snapshot", self.a, "--expect-count", 1, rc=expected)
            if count == 6:
                row = services.load_snapshot(str(self.a))["entries"][0]
                self.assertIn("extra.note", row["invalid_fields"])

    def test_lost_java_text_is_unobserved_without_hiding_verified_siblings(self):
        lost, actual = "\ufffd" * 6, "\U0001f600"
        for old, new in (({"note": lost}, {"note": actual}),
                         ({"box": {lost: 1}}, {"box": {actual: 1}}),
                         ({"box": (8, [lost])}, {"box": (8, [actual])})):
            self.capture(self.a, dict(old, mark=1))
            self.edit(self.a, "1.3.1", lambda row: None)
            for mark in (1, 2):
                self.capture(self.b, dict(new, mark=mark))
                for a, b in ((self.a, self.b), (self.b, self.a)):
                    result = self.result("diff", "--a", a, "--b", b, "--max-changes", 0, rc=3)
                    self.assertGreater(result["comparison"]["unobserved_fields"], 0)
                    self.assertEqual(result["total_changes"], int(mark != 1))
                    if mark != 1:
                        self.assertNotIn(lost, json.dumps(result["changes"], ensure_ascii=False))
