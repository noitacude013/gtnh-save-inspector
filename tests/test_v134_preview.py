"""Public CLI regressions for field identity, preview evidence and masks."""

import json

from gtnh_save_inspector.core.preview import fingerprint
from gtnh_save_inspector.filters import resolve_field
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


PREFIX = "eyeOfHarmonyOutput"


class PreviewIntegrityTest(CommandTest):
    def setUp(self):
        super().setUp()
        world = self.root / "world"
        self.region = world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Fields"}}))
        self.source = ("--world", world, "--profile", "2.8.4")
        self.point = (*self.source, "--pos", "1,49,1", "--strict")
        self.a, self.b = self.root / "a.json", self.root / "b.json"
        self.diff = ("diff", "--strict", "--a", self.a, "--b", self.b)

    def place(self, values):
        self.region.write_bytes(build_region({0: [dict(TILE_ENTITIES[0], **values)]}))

    def capture(self, path, values):
        self.place(values)
        return self.result("scan", *self.source, "--strict", "--out", path)["entries"][0]

    def edit(self, path, change, version=None):
        data = json.loads(path.read_bytes())
        entry = data["entries"][0]
        if version:
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = version
            entry.pop("preview_kinds", None)
        change(entry)
        path.write_text(json.dumps(data), encoding="utf8")

    def masks(self, name, rc=0):
        self.result(*self.diff, "--max-changes", 0, "--ignore", name, rc=rc)
        self.result(*self.diff, "--allow-field", name, rc=rc)

    def test_b01_literal_wins_at_both_sides_of_the_limit(self):
        report = self.root / "report.json"
        child = "slot[0].energy"
        for attr, root in (("test", "extra.test"), (PREFIX + "itemOutput", "itemOutput")):
            path = root + "." + child
            for size in (8, 9):
                with self.subTest(path=path, size=size):
                    value = {**{f"x{i}": i for i in range(size - 2)},
                             "slot[0]": {"energy": 1}, child: 99}
                    row = self.capture(self.a, {attr: value})
                    self.assertEqual(resolve_field(row, path), 99)
                    for source in ((*self.source, "--all"), (*self.source, "--machine", 15410),
                                   ("--snapshot", self.a)):
                        args = ("check", *source, "--expect-count", 1)
                        self.result(*args, "--expect", path + "=99")
                        self.result(*args, "--expect", path + "=1", "--report", report, rc=1)
                        verdict = json.loads(report.read_bytes())
                        self.assertEqual(verdict["status"], "FAIL")
                        self.assertEqual(verdict["evidence"]["machines"][0]["values"][path], 99)
                        self.result("check", *source, "--where", path + "=99", "--expect-count", 0, rc=1)
                    self.result("check", *self.source, "--machine", 15410,
                                "--expect", "fields." + path + "=1", rc=1)
                    self.result("check", *self.source, "--machine", 15410,
                                "--where", "fields." + path + "=99", "--expect-count", 0, rc=1)
                    shown = self.result("show", *self.point, "--fields", path)
                    self.assertEqual(resolve_field(shown, path), 99)
                    self.assertEqual(self.result("dump", *self.point)["nbt"][attr][child], 99)

    def test_b01_legacy_bracket_parent_cannot_authorize_a_nested_change(self):
        for attr, root in (("test", "extra.test"), (PREFIX + "itemOutput", "itemOutput")):
            path = root + ".slot[0].energy"
            for n, dest in enumerate((self.a, self.b), 1):
                value = {**{f"x{i}": i for i in range(7)}, "slot[0]": {"energy": n}, "z": 99}
                self.capture(dest, {attr: value})
                self.edit(dest, lambda r: r["preview_hashes"].update(
                    {root: fingerprint({"slot[0].energy": 99})}), "1.3.3")
                self.result("check", "--snapshot", dest, "--expect", f"{path}={n}", rc=3)
                self.result("check", "--snapshot", dest, "--require-field", path, rc=3)
                self.result("check", "--snapshot", dest, "--where", path + "=99",
                            "--expect-count", 0, rc=3)
                self.result("check", "--snapshot", dest, "--expect", root + ".x0=0")
            self.masks(path, 1)
            self.masks(root)

    def test_b01_repeated_indices_and_chained_shadows(self):
        for key in ("slot[08]", "slot[2]phi", "slot[1][7]"):
            values = {**{f"x{i}": i for i in range(7)}, key: {"energy": 1}, key + ".energy": 99}
            row = self.capture(self.a, {PREFIX + "fluidOutput": values})
            self.assertEqual(resolve_field(row, f"fluidOutput.{key}.energy"), 99)
        chains = {f"x{i}": (3, [i]) for i in range(9)}
        for i in range(9):
            chains[f"x{i}[0]"] = {"y": 1}
            chains[f"x{i}[0].y"] = 99
        row = self.capture(self.a, {"bundle": chains})
        for i in range(9):
            self.assertIn(resolve_field(row, f"extra.bundle.x{i}[0].y"), (99, None))

    def test_b01_clipping_cannot_redirect_an_ordinary_path_to_a_dotted_parent(self):
        path = "extra.box.z.child.k"
        for n, dest in enumerate((self.a, self.b), 1):
            fields = {**{f"x{i}": i for i in range(7)},
                      "z": {"child": {"k": 99}}, "z.child": {"k": n}}
            row = self.capture(dest, {"box": fields})
            self.assertNotIn("z", row["fields"]["extra"]["box"])
            self.assertEqual(row["fields"]["extra"]["box"]["z.child"], {"k": n})
            for source in (self.source, ("--snapshot", dest)):
                self.result("check", *source, "--expect", f"{path}={n}", rc=3)
                self.result("check", *source, "--where", path + "=99", "--expect-count", 0, rc=3)
        self.masks(path, 1)
        self.masks("extra.box.z.child")

    def test_h09_size_hint_is_not_data_even_when_the_literal_has_identical_text(self):
        old = {str(i): i for i in range(9)}
        new = {**old, "...": "1 more"}
        del new["7"]
        path = 'extra.box....="1 more"'
        for dest, values, kind, code in ((self.a, old, "map", 3), (self.b, new, "literal", 0)):
            row = self.capture(dest, {"box": values})
            self.assertEqual(row["preview_kinds"]["extra.box"], kind)
            self.assertEqual(row["fields"]["extra"]["box"]["..."], "1 more")
            for source in (self.source, ("--snapshot", dest)):
                for flag in ("--expect", "--where"):
                    self.result("check", *source, flag, path, "--expect-count", 1, rc=code)
                self.result("check", *source, "--require-field", "extra.box....", rc=code)
        for version in (None, "1.3.3"):
            if version:
                for dest in (self.a, self.b):
                    self.edit(dest, lambda r: None, version)
                self.result("check", "--snapshot", self.a, "--expect", path, rc=3)
                self.result("check", "--snapshot", self.b, "--expect", path)
            self.result(*self.diff, "--max-changes", 0, rc=1)
            self.masks("extra.box.7", 1)
            self.masks("extra.box")

    def test_x01_changing_preview_kind_cannot_turn_a_hint_into_a_reading(self):
        values = {"box": {str(i): i for i in range(9)}}
        for dest in (self.a, self.b):
            self.capture(dest, values)
        self.result(*self.diff, "--max-changes", 0)
        for kind in (None, "literal", "bytes", "stack", "list", "merged"):
            with self.subTest(kind=kind):
                kinds = {"extra.box": kind} if kind else {}
                self.edit(self.a, lambda row: row.update(preview_kinds=kinds))
                for flag in ("--expect", "--where"):
                    self.result("check", "--snapshot", self.a, flag, 'extra.box....="1 more"',
                                "--expect-count", 1, rc=3)
                self.result("check", "--snapshot", self.a, "--require-field", "extra.box....", rc=3)
                result = self.result(*self.diff, "--max-changes", 0, rc=3)
                self.assertIn("preview_unverified", result["comparison"]["reasons"])

    def test_x01_unrelated_digest_cannot_replace_the_tail_behind_a_real_marker(self):
        def replace(row):
            row["preview_hashes"].pop("extra.tank")
            row["preview_hashes"]["unrelated"] = "0" * 64

        for version in (None, "1.3.3"):
            for dest, n in ((self.a, 1), (self.b, 2)):
                box = {**{f"k{i}": i for i in range(8)}, "...": "val", "z": n}
                self.capture(dest, {"tank": box})
                if version:
                    self.edit(dest, lambda r: None, version)
            self.result(*self.diff, "--max-changes", 0, rc=1)
            for dest in (self.a, self.b):
                self.edit(dest, replace)
            result = self.result(*self.diff, "--max-changes", 0, rc=3)
            self.assertIn("preview_unverified", result["comparison"]["reasons"])

            def redirect(row):
                row["preview_hashes"]["extra.tank.k0"] = row["preview_hashes"].pop("unrelated")
                if "preview_kinds" in row:
                    row["preview_kinds"]["extra.tank.k0"] = row["preview_kinds"].pop("extra.tank")

            for dest in (self.a, self.b):
                self.edit(dest, redirect)
            self.result(*self.diff, "--max-changes", 0, rc=3)

    def test_h09_unbounded_stored_data_can_have_a_real_marker_at_the_preview_limit(self):
        values = {**{f"stored.k{i}": i for i in range(8)}, "stored....": "1 more"}
        for other in ({}, {"tail": {str(i): i for i in range(10)}}):
            for dest in (self.a, self.b):
                self.capture(dest, {**values, **other})
                self.result("check", "--snapshot", dest, "--expect", 'stored....="1 more"')
            self.result(*self.diff, "--max-changes", 0)

    def test_b02_complete_map_with_byte_preview_shape(self):
        fields = {"box": {"hex": "aa" * 32, "length": 33}}
        self.capture(self.a, fields)
        self.capture(self.b, fields)
        for version in (None, "1.3.3", "1.3.2"):
            if version:
                for dest in (self.a, self.b):
                    self.edit(dest, lambda r: None, version)
            self.result(*self.diff, "--max-changes", 0)
            self.result("check", "--snapshot", self.a, "--expect", "extra.box.length=33")
        for dest in (self.a, self.b):
            row = self.capture(dest, {**fields, "tail": Raw(7, b"x" * 33)})
            self.assertEqual(row["preview_kinds"], {"extra.tail": "bytes"})
        self.result(*self.diff, "--max-changes", 0)
        self.edit(self.a, lambda r: r.update(preview_count=0, preview_hashes={}))
        self.result(*self.diff, "--max-changes", 0, rc=3)

    def test_b04_different_tail_hash_rules_do_not_establish_a_change(self):
        records = {PREFIX + f"item{i}": {"id": i + 1, "Count": 1} for i in range(10)}
        raw = {PREFIX + "itemOutput": records}
        self.capture(self.a, raw)
        self.capture(self.b, raw)
        old_digest = fingerprint(dict(list(records.items())[8:]))
        self.edit(self.a, lambda r: r["preview_hashes"].update(itemOutput=old_digest), "1.3.2")
        for a, b in ((self.a, self.b), (self.b, self.a)):
            result = self.result("diff", "--a", a, "--b", b, "--max-changes", 0, rc=3)
            self.assertEqual(result["changes"], [])
            self.assertIn("preview_unverified", result["comparison"]["reasons"])
            self.result("diff", "--a", a, "--b", a, "--max-changes", 0)

    def test_h05_empty_legacy_compact_object_does_not_expose_extractor_metadata(self):
        plugin = self.root / "mask.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Mask(Extractor):
    priority = 1
    name = "Masking"
    def matches(self, te): return te.get("id") == "aux:meter"
    def extract(self, te): return {"extractor": None}
""", encoding="utf8")
        self.region.write_bytes(build_region({0: [dict(id="aux:meter", x=1, y=49, z=1)]}))
        for dest, flags in ((self.a, ("--compact",)), (self.b, ())):
            self.result("--plugin", plugin, "scan", *self.source, "--all", "--strict",
                        "--out", dest, *flags)
            self.result("check", "--snapshot", dest, "--expect", "extractor=Masking", rc=3)
            self.result("check", "--snapshot", dest, "--require-field", "extractor", rc=1)
        self.edit(self.a, lambda r: r["fields"].clear(), "1.3.2")
        self.edit(self.b, lambda r: None, "1.3.2")
        for dest, rc in ((self.a, 3), (self.b, 1)):
            self.result("check", "--snapshot", dest, "--expect", "extractor=Masking", rc=3)
            self.result("check", "--snapshot", dest, "--require-field", "extractor", rc=rc)

    def test_h07_old_prefix_collisions_require_recapture(self):
        for root in ("itemOutput", "fluidOutput"):
            self.capture(self.a, {PREFIX + root: {"value": 1, PREFIX + "value": 4}})
            for flag in ("--expect", "--where"):
                self.result("check", "--snapshot", self.a, flag, root + ".value=4", "--expect-count", 1, rc=1)
            self.edit(self.a, lambda r: r["fields"].update({root: {"value": 4}}), "1.3.2")
            for flag in ("--expect", "--where"):
                self.result("check", "--snapshot", self.a, flag, root + ".value=4", "--expect-count", 1, rc=3)
            for key in ("value", "numberOfItems"):
                for path, n in ((self.a, 1), (self.b, 2)):
                    values = {key: n, PREFIX + key: 4}
                    if key == "value":
                        values = {PREFIX + key: n, key: 4, **{f"k{i}": i for i in range(5)}, "z": 0, "zz": 0}
                    self.capture(path, {PREFIX + root: values})
                self.result(*self.diff, "--max-changes", 0, rc=1)

                def collapse(row):
                    visible = row["fields"][root]
                    visible.pop(PREFIX + key)
                    visible[key] = 4

                for path in (self.a, self.b):
                    self.edit(path, collapse, "1.3.2")
                self.result(*self.diff, "--max-changes", 0, rc=3)
                self.result("check", "--snapshot", self.a, "--expect", root + "." + key + "=4", rc=3)

    def test_h07_child_digest_does_not_prove_an_unprefixed_scalar_survived(self):
        path = "itemOutput.foo"
        child = {f"k{i}": i for i in range(9)}
        for dest, n in ((self.a, 1), (self.b, 2)):
            self.capture(dest, {PREFIX + "itemOutput": {"foo": n, PREFIX + "foo": child}})
        self.result(*self.diff, "--max-changes", 0, rc=1)

        def collapse(row):
            fields = row["fields"]["itemOutput"]
            fields["foo"] = fields.pop(PREFIX + "foo")

        for dest in (self.a, self.b):
            self.edit(dest, collapse, "1.3.2")
            self.result("check", "--snapshot", dest, "--expect", path + ".k0=0", rc=3)
            self.result("check", "--snapshot", dest, "--require-field", path, rc=3)
        self.result(*self.diff, "--max-changes", 0, rc=3)

    def test_h13_strict_parent_resolves_encoded_literal_keys(self):
        for raw, path in (("gt.covers", "gt.covers"), ("demo.box", "extra.demo.box"),
                          ("slot[0]", "extra.slot[0]"), ("rate%", "extra.rate%")):
            self.place({raw: {**{f"k{i}": i for i in range(8)}, "z": float("nan")}})
            for names in ((), ("--fields", path), ("--fields", "fields." + path)):
                data = self.error("show", *self.point, *names, rc=3)
                self.assertEqual(data["reason"], "invalid_fields")
            self.result("show", *self.point, "--fields", "progress")

    def test_h14_absent_and_clipped_compounds_keep_parent_permission(self):
        def covers(n):
            return {"gt.covers": {f"k{i}": i for i in range(n)}}

        for small, large in (({}, {"gt.covers": {"mode": 1}}), (covers(8), covers(9))):
            for left, right in ((small, large), (large, small)):
                self.capture(self.a, left)
                self.capture(self.b, right)
                self.result(*self.diff, "--max-changes", 0, rc=1)
                self.masks("gt.covers")
                self.masks("gt", 1)

    def test_h14_dotted_parent_and_leaf_agree_in_queries_and_masks(self):
        field = "gt.covers.meter.mode"
        for dest, n in ((self.a, 1), (self.b, 2)):
            self.capture(dest, {"gt.covers": {"meter": {"mode": n}}})
            for source in (self.source, ("--snapshot", dest)):
                self.result("check", *source, "--require-field", field, "--expect", f"{field}={n}")
            shown = self.result("show", *self.point, "--fields", "fields." + field)
            self.assertEqual(shown["fields"], {"gt.covers": {"meter": {"mode": n}}})
        self.masks(field)
        self.masks("gt.covers.meter")
