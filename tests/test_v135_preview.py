"""Native NBT, saved evidence and public CLI tests for bounded previews."""

import json

from gtnh_save_inspector.core.preview import fingerprint
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


ITEM = "storedUpgradeItem"
COUNT = "stacksizeOfStoredUpgradeItems"
PREFIX = "eyeOfHarmonyOutput"


def forge(size, both=False):
    values = {"mID": 15411, **{str(i) + ITEM: {"id": i + 1, "Count": 1} for i in range(size)}}
    if both:
        values.update({str(i) + COUNT: i + 1 for i in range(size)})
    return values


class PreviewTest(CommandTest):
    def setUp(self):
        super().setUp()
        world = self.root / "world"
        self.region = world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Previews"}}))
        self.source = ("--world", world, "--profile", "2.8.4")
        self.a, self.b = self.root / "a.json", self.root / "b.json"
        self.diff = ("diff", "--strict", "--a", self.a, "--b", self.b)

    def place(self, *rows):
        tiles = [dict(TILE_ENTITIES[0], x=i, **values) for i, values in enumerate(rows, 1)]
        self.region.write_bytes(build_region({0: tiles}))

    def capture(self, path, values):
        self.place(values)
        return self.result("scan", *self.source, "--strict", "--out", path)["entries"][0]

    def edit(self, path, change, version=None):
        data = json.loads(path.read_bytes())
        if version:
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = version
        change(data["entries"][0])
        path.write_text(json.dumps(data), encoding="utf8")

    def masks(self, name, rc):
        self.result(*self.diff, "--ignore", name, "--max-changes", 0, rc=rc)
        self.result(*self.diff, "--allow-field", name, rc=rc)

    def test_r01_real_count_survives_item_hint_and_legacy_merge(self):
        def old(row):
            row["fields"]["upgrades"]["..."]["item"] = "1 more"
            row["preview_kinds"]["upgrades"] = "map"

        for size in (16, 17):
            for n, dest in enumerate((self.a, self.b), 1):
                row = self.capture(dest, {**forge(size), "..." + COUNT: n})
                self.assertEqual(row["fields"]["upgrades"]["..."], {"count": n})
                self.result("check", "--snapshot", dest, "--expect", f"upgrades.....count={n}")
            self.result(*self.diff, "--max-changes", 0, rc=1)
            self.masks("upgrades.....count", 0)
        for dest in (self.a, self.b):
            self.edit(dest, old, "1.3.4")
        self.result(*self.diff, "--max-changes", 0, rc=1)
        self.result("check", "--snapshot", self.a, "--require-field", "upgrades....")
        self.capture(self.b, forge(17))
        self.result(*self.diff, "--max-changes", 0, rc=1)

    def test_r01_literal_index_in_the_clipped_group_is_not_overwritten(self):
        for n, dest in enumerate((self.a, self.b), 1):
            row = self.capture(dest, {**forge(16), "..." + ITEM: {"id": n}})
            self.assertEqual(row["fields"]["upgrades"]["..."]["item"], {"id": n})
            self.result("check", "--snapshot", dest, "--expect", f"upgrades.....item.id={n}")
            self.result("diff", "--a", dest, "--b", dest, "--strict", "--max-changes", 0)
        self.result(*self.diff, "--max-changes", 0, rc=1)

        def lost(row):
            row["fields"]["upgrades"]["..."]["item"] = "1 more"
            row["preview_kinds"]["upgrades"] = "map"

        for dest in (self.a, self.b):
            self.edit(dest, lost, "1.3.4")
        self.result(*self.diff, "--max-changes", 0, rc=3)

    def test_f03_merged_hints_are_not_readings(self):
        def old(row):
            row["fields"]["upgrades"]["..."] = {"item": "1 more", "count": "1 more"}
            row["preview_kinds"]["upgrades"] = "merged"

        self.capture(self.a, forge(16, both=True))
        for source in (self.source, ("--snapshot", self.a)):
            self.result("check", *source, "--require-field", "upgrades....", rc=1)
            self.result("check", *source, "--expect", "upgrades....!=0", rc=3)
            self.result("check", *source, "--where", "upgrades....!=0", "--expect-count", 1, rc=3)
            self.result("check", *source, "--expect", "upgrades.15.count=16")
        self.capture(self.a, forge(17, both=True))
        self.capture(self.b, forge(17, both=True))
        self.edit(self.b, old, "1.3.4")
        for source in (self.source, ("--snapshot", self.a), ("--snapshot", self.b)):
            self.result("check", *source, "--require-field", "upgrades....", rc=3)
            self.result("check", *source, "--expect", "upgrades....!=0", rc=3)
            self.result("check", *source, "--where", "upgrades....!=0", "--expect-count", 1, rc=3)
            self.result("check", *source, "--require-field", "upgrades.0")
        self.result(*self.diff, "--max-changes", 0)

    def test_f03_hidden_member_of_visible_upgrade_is_unknown(self):
        self.capture(self.a, {**forge(16), "z" + ITEM: {"id": 99}, "z" + COUNT: 1})
        self.result("check", "--snapshot", self.a, "--expect", "upgrades.z.count=1")
        self.result("check", "--snapshot", self.a, "--require-field", "upgrades.z.item", rc=3)
        self.result("check", "--snapshot", self.a, "--require-field", "upgrades.z.item.id", rc=3)
        self.result("check", "--snapshot", self.a, "--require-field", "upgrades.0.count", rc=1)
        self.capture(self.b, {**forge(16), "z" + COUNT: 1})
        self.result("check", "--snapshot", self.b, "--require-field", "upgrades.z.item", rc=1)
        self.result("check", "--snapshot", self.b, "--require-field", "upgrades.z.item.id", rc=1)

    def test_f15_f03_grouping_an_upgrade_requires_evidence_for_both_members(self):
        report = self.root / "groups.json"
        args = ("scan", *self.source, "--group-by")
        for hidden, visible in (("item", "count"), ("count", "item")):
            for size in (15, 16):
                if hidden == "item":
                    rows = [{**forge(size), "z" + ITEM: {"id": n}, "z" + COUNT: 1} for n in (111, 222)]
                else:
                    base = {"mID": 15411, **{str(i) + COUNT: i + 1 for i in range(size)}}
                    rows = [{**base, "z" + ITEM: {"id": 1}, "z" + COUNT: n} for n in (111, 222)]
                self.place(*rows)
                # The root digest distinguishes the two complete collections.
                # A known member and a separate intact index are still usable.
                self.assertEqual(len(self.result(*args, "upgrades", "--strict")["groups"]), 2)
                for path in ("upgrades.z." + visible, "upgrades.0"):
                    groups = self.result(*args, path, "--strict")["groups"]
                    self.assertEqual([g["count"] for g in groups], [2])
                if size == 15:
                    self.assertEqual(len(self.result(*args, "upgrades.z", "--strict")["groups"]), 2)
                    continue
                for path in ("upgrades.z", "fields.upgrades.z"):
                    result = self.result(*args, path, "--strict", "--report", report, rc=3)
                    self.assertEqual(result["status"], "INCONCLUSIVE")
                    self.assertIn(path, result["scope"]["missing_fields"])
                    self.assertEqual(result["groups"], [{"value": None, "count": 2,
                                                         "unverified_members": [hidden]}])
                    saved = json.loads(report.read_bytes())
                    self.assertEqual(saved["exit_code"], 3)
                    self.assertEqual(saved["observations"]["groups"], result["groups"])
                self.assertEqual(self.result(*args, "upgrades.z")["status"], "PARTIAL")

    def test_f04_unresolved_mask_cannot_cover_two_byte_type_changes(self):
        for dest, value in ((self.a, Raw(7, b"AB")), (self.b, {"hex": "4142"})):
            self.capture(dest, {"stored.a": {"x": 1}, "stored.a.b": {"c": {"d": value}},
                                "stored.a.b.c": {"d": value}})
            self.result("check", "--snapshot", dest, "--expect", "fields.stored.a.b.c.d!=0", rc=3)
        changes = self.result(*self.diff, "--max-changes", 0, rc=1)["changes"][0]["fields"]
        self.assertEqual(set(changes), {"stored.a%2Eb.c.d.__type__", "stored.a%2Eb%2Ec.d.__type__"})
        for key in ("fields.stored.a.b.c.d", "stored.a.b", "stored.a.b.c"):
            self.masks(key, 1)
        self.masks("stored", 0)

    def test_f05_cross_writer_equal_tail_hash_cannot_verify_eoh_keys(self):
        for root in ("itemOutput", "fluidOutput"):
            before = self.root / "before.json"
            for dest, key in ((self.a, PREFIX + "zz"), (self.b, PREFIX * 2 + "zz")):
                self.capture(dest, {PREFIX + root: {**{str(i): i for i in range(8)}, key: 20}})
            self.result(*self.diff, "--max-changes", 0, rc=1)
            before.write_bytes(self.a.read_bytes())

            def old(row, repetitions=1):
                row.pop("preview_kinds")
                row["preview_hashes"][root] = fingerprint({PREFIX * repetitions + "zz": 20})

            self.edit(self.a, old, "1.3.2")
            self.result("diff", "--strict", "--a", before, "--b", self.a, "--max-changes", 0, rc=3)
            for a, b in ((self.a, self.b), (self.b, self.a)):
                args = ("diff", "--strict", "--a", a, "--max-changes", 0)
                self.result(*args, "--b", a)
                report = self.result(*args, "--b", b, rc=3)
                self.assertIn("preview_unverified", report["comparison"]["reasons"])
            self.edit(self.b, lambda row: old(row, 2), "1.3.2")
            self.result(*self.diff, "--max-changes", 0, rc=1)

    def test_f06_old_compact_plugin_can_lose_a_shadowing_null(self):
        plugin = self.root / "sample.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Sample(Extractor):
    name = "Sample"
    priority = 1
    def matches(self, te): return te.get("id") == "demo:meter"
    def extract(self, te):
        return {"tank": {"k": 1}, **({"tank.k": None} if te["shadow"] else {})}
""", encoding="utf8")
        for n, dest in enumerate((self.a, self.b)):
            tile = dict(id="demo:meter", x=1, y=49, z=1, shadow=not n)
            self.region.write_bytes(build_region({0: [tile]}))
            self.result("--plugin", plugin, "scan", *self.source, "--all", "--strict", "--out", dest,
                        "--compact")
        self.result(*self.diff, "--max-changes", 0, rc=1)
        for dest in (self.a, self.b):
            self.edit(dest, lambda row: None, "1.3.2")
        self.result(*self.diff, "--max-changes", 0, rc=1)
        self.edit(self.a, lambda row: row["fields"].pop("tank.k"))
        self.result(*self.diff, "--max-changes", 0, rc=3)
        self.result("check", "--snapshot", self.a, "--require-field", "tank.k", rc=3)
        for dest in (self.a, self.b):
            self.edit(dest, lambda row: row.update(fields={"tank": {"k": {"x": 1}}, "tank.k": 1}))
        self.result(*self.diff, "--max-changes", 0, rc=3)
        for dest in (self.a, self.b):
            self.edit(dest, lambda row: row.update(fields={"scalar": 1}))
        self.result(*self.diff, "--max-changes", 0)

    def test_f06_masking_changed_parent_cannot_approve_lost_literal_null(self):
        from gtnh_save_inspector import services

        plugin = self.root / "shadow.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Shadow(Extractor):
    name = "Shadow"
    priority = 1
    def matches(self, te): return te.get("id") == "demo:meter"
    def extract(self, te):
        return {"tank": {"k": 1, "mode": te["mode"]}, **({"tank.k": None} if not te["mode"] else {})}
""", encoding="utf8")
        for mode, path in enumerate((self.a, self.b)):
            tile = dict(id="demo:meter", x=1, y=49, z=1, mode=mode)
            self.region.write_bytes(build_region({0: [tile]}))
            self.result("--plugin", plugin, "scan", *self.source, "--all", "--strict", "--out", path,
                        "--compact")
        for path in (self.a, self.b):
            self.edit(path, lambda row: None, "1.3.2")
        # Retaining the null proves this change even with the parent ignored.
        self.masks("tank", 1)
        self.edit(self.a, lambda row: row["fields"].pop("tank.k"))
        for left, right in ((self.a, self.b), (self.b, self.a)):
            args = ("diff", "--strict", "--a", left, "--b", right)
            self.result(*args, "--max-changes", 0, rc=1)
            self.result(*args, "--allow-field", "tank.mode", rc=1)
            for flags in (("--ignore", "tank", "--max-changes", 0), ("--allow-field", "fields.tank")):
                result = self.result(*args, *flags, rc=3)
                self.assertIn("preview_unverified", result["comparison"]["reasons"])
            service = services.diff_files(str(left), str(right), ignore=["tank"])
            self.assertIn("preview_unverified", service["comparison"]["reasons"])
        for n, path in enumerate((self.a, self.b)):
            self.edit(path, lambda row, n=n: row["fields"].update(unrelated=n))
        self.masks("tank", 1)
        self.result(*self.diff, "--ignore", "tank", "--allow-field", "unrelated", rc=3)
        self.result(*self.diff, "--allow-field", "tank", "--ignore", "unrelated", rc=3)
        for path in (self.a, self.b):
            self.edit(path, lambda row: row["fields"].update({"tank.k": 2, "tank.mode": 0, "unrelated": 0}))
        self.masks("tank", 0)

    def test_f07_invalid_hidden_readings_cover_decoded_aliases(self):
        hidden = {**{f"k{i}": i for i in range(8)}, "z": float("nan")}
        for machine, profile, name, paths in (
            (15755, "2.9.0", "condensate", ("condensate", "condensateStacks")),
            (15411, "2.8.4", "0" + ITEM, ("upgrades", "upgrades.0.item")),
            (15411, "2.8.4", "a[%].b" + ITEM, ("upgrades", "upgrades.a[%].b.item")),
        ):
            self.place({"mID": machine, name: hidden})
            args = ("show", "--world", self.source[1], "--profile", profile, "--pos", "1,49,1",
                    "--strict", "--fields")
            for path in paths:
                error = self.error(*args, path, rc=3)
                self.assertEqual(error["reason"], "invalid_fields")
            self.result(*args, "mID")

    def test_f07_valid_aliases_and_legacy_paths_are_comparable(self):
        for machine, profile, raw, keys in (
            (15755, "2.9.0", "condensate", ("condensate", "condensateStacks")),
            (15411, "2.8.4", "0" + ITEM, ("upgrades.0.item",)),
            (15411, "2.8.4", "a[%].b" + ITEM, ("upgrades.a%5B%25%5D%2Eb.item",)),
        ):
            self.source = ("--world", self.source[1], "--profile", profile)
            for n, dest in enumerate((self.a, self.b), 1):
                hidden = {**{f"k{i}": i for i in range(8)}, "z": n}
                row = self.capture(dest, {"mID": machine, raw: hidden})
                self.assertEqual(set(row["preview_hashes"]), set(keys))
                self.result("diff", "--a", dest, "--b", dest, "--strict", "--max-changes", 0)
            self.result(*self.diff, "--max-changes", 0, rc=1)

            def old(row):
                for name in ("preview_hashes", "preview_kinds"):
                    if machine == 15755:
                        del row[name]["condensateStacks"]
                    else:
                        row[name][keys[0].removesuffix(".item") + ITEM] = row[name].pop(keys[0])
                row["preview_count"] = 1

            self.edit(self.a, old, "1.3.4")
            self.result("diff", "--a", self.a, "--b", self.a, "--strict", "--max-changes", 0)
            self.result(*self.diff, "--max-changes", 0, rc=1)
            self.capture(self.b, {"mID": machine, raw: {**hidden, "z": 1}})
            self.result(*self.diff, "--max-changes", 0)

    def test_f15_group_by_includes_only_the_selected_tail_evidence(self):
        for limit, build in (
            (32, lambda size, n: Raw(7, bytes(size - 1) + bytes([n]))),
            (8, lambda size, n: (3, [0] * (size - 1) + [n])),
            (8, lambda size, n: {**{str(i): 0 for i in range(size - 1)}, "z": n}),
        ):
            for size in (limit, limit + 1):
                self.place(*({"sig": build(size, n), "other": build(limit + 1, i)}
                             for i, n in enumerate((1, 2, 1))))
                args = ("scan", *self.source, "--strict", "--group-by", "fields.extra.sig")
                groups = self.result(*args)["groups"]
                self.assertEqual([g["count"] for g in groups], [2, 1])
                if size > limit:
                    self.assertEqual(groups[0]["value"], groups[1]["value"])
                    self.assertEqual(len({g["preview_hashes"]["value"] for g in groups}), 2)
                    self.assertEqual(self.invoke(*args)[0].count("preview_hashes="), 2)
                else:
                    self.assertNotIn("preview_hashes", groups[0])
                for dest, n in ((self.a, 1), (self.b, 2)):
                    self.capture(dest, {"sig": build(size, n)})
                self.result(*self.diff, "--max-changes", 0, rc=1)
        self.place(*({"box": {"sig.a": (3, [0] * 8 + [n])}} for n in (1, 2)))
        groups = self.result("scan", *self.source, "--strict", "--group-by", "extra.box")["groups"]
        self.assertEqual(len({g["preview_hashes"]["value.sig%2Ea"] for g in groups}), 2)

    def test_o01_marker_kind_must_agree_with_business_fields(self):
        for raw, path in (("gt.covers", "gt%2Ecovers"), (PREFIX + "itemOutput", "itemOutput"),
                          ("bag", "extra.bag")):
            for n, dest in enumerate((self.a, self.b), 1):
                row = self.capture(dest, {raw: {"...": n, **{str(i): 0 for i in range(8)}}})
                self.assertEqual(row["preview_kinds"][path], "literal")
            self.result(*self.diff, "--max-changes", 0, rc=1)
            for dest in (self.a, self.b):
                self.edit(dest, lambda row: row["preview_kinds"].update({path: "map"}))
            self.result(*self.diff, "--max-changes", 0, rc=3)

    def test_o10_synthetic_report_names_are_not_data_masks(self):
        for n, dest in enumerate((self.a, self.b), 1):
            box = {**{str(i): i for i in range(8)}, "__omitted__": 0, "z": n}
            self.capture(dest, {"box": box})
        self.masks("extra.box.__omitted__", 1)
        self.masks("extra.box", 0)
        self.capture(self.a, {"stored.x": Raw(7, b"AB")})
        self.capture(self.b, {"stored.x": {"hex": "4142"}})
        self.masks("stored.x.__type__", 1)
        self.masks("stored.x", 0)

    def test_o01_stored_entries_with_a_real_size_marker_are_not_clipped(self):
        for n, dest in enumerate((self.a, self.b), 1):
            marker = f"{n} more"
            row = self.capture(dest, {"mID": 13106, "stored": Raw(7, b"\x01"),
                                      "stored.box": {"...": marker, **{str(i): i for i in range(8)}},
                                      "tail": (3, list(range(9)))})
            self.assertEqual(row["fields"]["storedEntries"]["box"]["..."], marker)
            self.result("check", "--snapshot", dest, "--expect", f'storedEntries.box....="{marker}"')
        self.result(*self.diff, "--max-changes", 0, rc=1)
