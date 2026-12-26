"""CLI regressions for preview naming, omission evidence and diff permissions."""

import json
from unittest import mock

from gtnh_save_inspector.core.preview import fingerprint
from tests._build import Raw, gzipped, nbt_root
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


PREFIX = "eyeOfHarmonyOutput"


def tank(n):
    return {**{f"k{i}": i for i in range(10)}, "x": n}


class PreviewTest(CommandTest):
    def setUp(self):
        super().setUp()
        world = self.root / "world"
        self.region = world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Preview"}}))
        self.source = ("--world", world, "--profile", "2.8.4")
        self.a, self.b = self.root / "a.json", self.root / "b.json"
        self.diff = ("diff", "--a", self.a, "--b", self.b, "--strict")

    def capture(self, path, values):
        self.region.write_bytes(build_region({0: [dict(TILE_ENTITIES[0], **values)]}))
        return self.result("scan", *self.source, "--strict", "--out", path)["entries"][0]

    def edit(self, path, change, version=None):
        data = json.loads(path.read_bytes())
        row = data["entries"][0]
        if version:
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = version
            if version in ("1.3", "1.3.1"):
                row.pop("preview_count", None)
        change(row)
        path.write_text(json.dumps(data), encoding="utf8")

    def masks(self, field, rc=0):
        self.result(*self.diff, "--ignore", field, "--max-changes", 0, rc=rc)
        self.result(*self.diff, "--allow-field", field, rc=rc)

    def test_eoh_literal_wins_before_preview_ordering(self):
        for root in ("itemOutput", "fluidOutput"):
            field = root + ".a.b"
            for other in ("zz", "z0.x"):
                for path, n in ((self.a, 1), (self.b, 2)):
                    values = {PREFIX + "a.b": 99, "a": {"b": n}, "z0": {"x": 8},
                              other: 9, **{f"k{i}": i for i in range(5)}}
                    row = self.capture(path, {PREFIX + root: values})
                    self.assertEqual(row["fields"][root]["a.b"], 99)
                    for source in (self.source, ("--snapshot", path)):
                        self.result("check", *source, "--where", field + "=99",
                                    "--expect-count", 0, rc=1)
                        self.result("check", *source, "--expect", f"{field}={n}", rc=1)
                        self.result("check", *source, "--expect", field + "=99")
                self.masks(field, 1)
                self.masks(root)

    def test_old_eoh_and_ordinary_hidden_literal_never_authorize_nested_change(self):
        for version, root, child, key in (("1.3.2", "itemOutput", "a", "b"),
                                         ("1.3.1", "extra.bundle", "box", "sub")):
            for path, n in ((self.a, 1), (self.b, 2)):
                values = {child: {key: n}, **{f"k{i}": i for i in range(7)}, "z": 0}
                raw = PREFIX + root if root == "itemOutput" else "bundle"
                self.capture(path, {raw: values})
                hidden = (PREFIX if root == "itemOutput" else "") + child + "." + key
                self.edit(path, lambda r: r["preview_hashes"].update(
                    {root: fingerprint({hidden: 99})}), version)
            field = ".".join((root, child, key))
            self.result("check", "--snapshot", self.a, "--expect", field + "=1", rc=3)
            self.result("check", "--snapshot", self.a, "--where", field + "=99",
                        "--expect-count", 0, rc=3)
            self.result("check", "--snapshot", self.a, "--expect", root + ".k0=0")
            self.masks(field, 1)
            self.masks(root)

    def test_stored_is_a_map_even_with_stack_keys(self):
        for values in ({"stored.id": 1}, {"stored.FluidName": "oxygen", "stored.Amount": 42}):
            for path, n in ((self.a, 1), (self.b, 2)):
                row = self.capture(path, {**values, "stored.fluid.hydrogen": n})
                self.assertEqual(row["fields"]["stored"]["fluid.hydrogen"], n)
                self.result("check", "--snapshot", path, "--expect", f"stored.fluid.hydrogen={n}")
            self.result(*self.diff, "--max-changes", 0, rc=1)
            self.masks("stored.id", 1)
            self.masks("stored.fluid.hydrogen")

    def test_colliding_output_names_survive_either_insertion_order(self):
        for path, n in ((self.a, 1), (self.b, 2)):
            values = {PREFIX + "value": n, "value": 4, PREFIX * 2 + "value": 5, "id": 1}
            raw = dict(reversed(values.items())) if n == 2 else values
            row = self.capture(path, {PREFIX + "itemOutput": raw})
            self.assertEqual(row["fields"]["itemOutput"], values)
        self.result(*self.diff, "--max-changes", 0, rc=1)
        self.masks("itemOutput.value", 1)
        self.masks("itemOutput." + PREFIX + "value")

    def test_lost_stack_and_eoh_fields_require_recapture(self):
        stack = {"id": 1, "count": 1, "damage": 0}
        for version, name, value in (("1.3.1", "mSingleRecipeCheck", stack),
                                     ("1.3.1", "checkRecipeResult", stack),
                                     ("1.3.2", "stored", stack),
                                     ("1.3.2", "itemOutput", {"value": 4})):
            for path in (self.a, self.b):
                self.capture(path, {})
                self.edit(path, lambda r: r["fields"].update({name: value}), version)
            result = self.result(*self.diff, "--max-changes", 0, rc=3)
            self.assertIn("preview_unverified", result["comparison"]["reasons"])
            self.assertEqual(result["changes"], [])

    def test_java_nul_does_not_equal_two_replacement_characters(self):
        lost = "\ufffd\ufffd"
        with mock.patch("tests.test_region.nbt_root",
                        lambda data: nbt_root(data).replace(b"XX", b"\xc0\x80")):
            row = self.capture(self.a, {"note": "XX"})
        self.assertEqual(row["fields"]["extra"]["note"], "\0")
        self.capture(self.b, {"note": lost})
        self.result(*self.diff, "--max-changes", 0, rc=1)
        for path in (self.a, self.b):
            self.edit(path, lambda r: r["fields"]["extra"].update(note=lost), "1.3.1")
        self.result(*self.diff, "--max-changes", 0, rc=3)
        self.result("check", "--snapshot", self.a, "--expect", "extra.note=" + lost, rc=3)

    def test_missing_digest_with_rebalanced_count_or_unrelated_replacement(self):
        for mode in ("drop", "sync", "wrong"):
            def strip(row):
                digest = row["preview_hashes"].pop("extra.box")
                if mode == "sync":
                    row["preview_count"] -= 1
                if mode == "wrong":
                    row["preview_hashes"]["extra.typo"] = digest

            for path, n in ((self.a, 1), (self.b, 2)):
                self.capture(path, {"box": tank(n), "box2": tank(4)})
                self.edit(path, strip)
            result = self.result(*self.diff, "--max-changes", 0, rc=3)
            self.assertEqual(result["comparison"]["preview_unverified"], 1)

    def test_zero_count_cannot_hide_a_complete_preview_of_data_with_a_tail(self):
        for value in (tank(1), (3, list(range(9))), Raw(7, b"x" * 33)):
            for path in (self.a, self.b):
                self.capture(path, {"box": value})
                self.edit(path, lambda r: r.update(preview_count=0, preview_hashes={}))
            self.result(*self.diff, "--max-changes", 0, rc=3)
        for path in (self.a, self.b):
            self.capture(path, {"...": "1 more", **{f"k{i}": i for i in range(8)}})
        self.result(*self.diff, "--max-changes", 0)

    def test_dotted_root_and_scalar_alias_share_their_permission(self):
        for path, n in ((self.a, 1), (self.b, 2)):
            self.capture(path, {"gt.covers": {"mode": n}})
        self.masks("gt.covers")
        self.masks("gt.covers.mode")
        self.masks("gt", 1)
        self.capture(self.b, {"gt.covers": {"mode": 2, "extra": 2}})
        self.masks("gt.covers.mode", 1)

    def test_child_digest_uses_the_public_output_name_across_versions(self):
        for path, n in ((self.a, 1), (self.b, 2)):
            row = self.capture(path, {PREFIX + "itemOutput": {PREFIX + "foo": tank(n)}})
            self.assertEqual(list(row["preview_hashes"]), ["itemOutput.foo"])
        for legacy in (False, True):
            if legacy:
                for path in (self.a, self.b):
                    self.edit(path, lambda r: r["preview_hashes"].update(
                        {"itemOutput." + PREFIX + "foo": r["preview_hashes"].pop("itemOutput.foo")}),
                        "1.3.2")
            self.masks("itemOutput.foo")
            self.masks("itemOutput." + PREFIX + "foo", 1)

    def test_array_masks_cover_visible_and_hidden_children_but_not_siblings(self):
        for path, n in ((self.a, 1), (self.b, 2)):
            first = {"fluids": {**tank(n), "a0": n}}
            self.capture(path, {"tanks": (10, [first, {"level": 1}])})
        self.masks("extra.tanks[0].fluids")
        self.capture(self.b, {"tanks": (10, [{"fluids": {**tank(1), "a0": 2}}, {"level": 1}])})
        self.masks("extra.tanks[0].fluids.a0")
        self.masks("extra.tanks[0].fluids")
        self.masks("extra.tanks[0]")
        self.masks("extra.tanks[1]", 1)
        self.capture(self.b, {"tanks": (10, [first, {"level": 2}])})
        self.masks("extra.tanks[0]", 1)
        self.masks("extra.tanks[0],extra.tanks[1].level")

    def test_literal_list_selector_cannot_mask_an_array_after_truncation(self):
        for path, n in ((self.a, 1), (self.b, 2)):
            values = {"a": (3, [n]), "a[0]": 99, **{f"k{i}": i for i in range(7)}}
            row = self.capture(path, {"bundle": values})
            self.assertEqual(row["fields"]["extra"]["bundle"]["a[0]"], 99)
        self.masks("extra.bundle.a[0]", 1)
        for path, n in ((self.a, 1), (self.b, 2)):
            values = {"a": (3, [n]), "z": 99, **{f"k{i}": i for i in range(7)}}
            self.capture(path, {"bundle": values})
            self.edit(path, lambda r: r["preview_hashes"].update(
                {"extra.bundle": fingerprint({"a[0]": 99})}), "1.3.2")
        self.masks("extra.bundle.a[0]", 1)
