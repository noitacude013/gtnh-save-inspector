"""Check that offline CLI replay and strict diffs select the rows the scan saw."""

import json

from gtnh_save_inspector.machines import registry
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


def tile(mid, **fields):
    return {"id": "gregtech:gt.blockmachines", "mID": mid, "x": 1, "y": 49, "z": 1, **fields}


class OfflineSelectorsTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "synthetic"
        (self.world / "region").mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Audit"}}))
        self.source = ("--world", self.world, "--profile", "2.8.4")
        self.a = self.root / "a.json"
        self.b = self.root / "b.json"

    def place(self, *tiles):
        (self.world / "region" / "r.0.0.mca").write_bytes(build_region({0: list(tiles)}))

    def plugin(self, name):
        path = self.root / (name + ".py")
        path.write_text(f"""from gtnh_save_inspector.extractors.base import Extractor
class Custom(Extractor):
    name = {name!r}
    priority = 1
    def matches(self, te): return "mID" in te
    def extract(self, te): return {{"machineName": "MTEEyeOfHarmony", "value": te["x"]}}
""", encoding="utf8")
        return ("--plugin", path)

    def previous(self):
        def stamp(doc):
            doc["tool_version"] = doc["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.2"
        return self.edited(self.a, stamp)

    def replay(self, path, count, *args, rc=0):
        return self.result("check", "--snapshot", path, *args, "--expect-count", count, rc=rc)

    def strict_diff(self, a, b, *args, rc=0):
        return self.result("diff", "--a", a, "--b", b, "--strict", "--max-changes", 0, *args, rc=rc)

    def test_b03_plugin_named_like_the_fallback_is_still_a_plugin(self):
        self.place(tile(15410))
        for name in ("GTMachine", "dummy"):
            self.result(*self.plugin(name), "scan", *self.source, "--strict", "--out", self.a)
            for path in (self.a, self.previous()):
                self.replay(path, 1)
                self.replay(path, 1, "--machine", 15410)

    def test_h01_legacy_id_and_signature_aliases_survive_scan_check_and_diff(self):
        for pack, mid, keys in (("2.8.4", 2741, {}), ("2.9.0", 28001, {}),
                                ("2.8.4", 999999, {"Amps": 2, "maxAmp": 4})):
            source = ("--world", self.world, "--profile", pack)
            for path, progress in ((self.a, 2), (self.b, 5)):
                self.place(tile(mid, mProgresstime=progress, **keys))
                self.result("scan", *source, "--all", "--strict", "--out", path)
            self.strict_diff(self.a, self.b, "--machine", mid, rc=1)
            for selector in ("GTMachineProfile", "GTMachine"):
                with self.subTest(pack=pack, mid=mid, selector=selector):
                    flags = ("--machine", selector)
                    self.result("check", *source, *flags, "--expect-count", 0, rc=1)
                    for path in (self.a, self.previous()):
                        self.replay(path, 0, *flags, rc=1)
                        self.replay(path, 1, *flags)
                    self.strict_diff(self.a, self.b, *flags, rc=1)
                    narrow = self.root / "narrow.json"
                    self.result("scan", *source, *flags, "--strict", "--out", narrow)
                    self.replay(narrow, 1)

    def test_h01_all_name_table_only_ids(self):
        for pack in registry().profiles:
            ids = sorted(set(map(int, pack._id_names)) - pack._machines.keys())
            self.assertEqual(len(ids), {"2.8.4": 21, "2.9.0": 115}[pack.pack])
            self.place(*(tile(mid, x=i % 16, z=i // 16) for i, mid in enumerate(ids)))
            source = ("--world", self.world, "--profile", pack.pack)
            self.result("scan", *source, "--all", "--out", self.a, "--strict")
            for selector in ("GTMachineProfile", "GTMachine"):
                self.result("check", *source, "--machine", selector, "--expect-count", len(ids))
                self.replay(self.a, len(ids), "--machine", selector)

    def test_h02_auto_names_and_signatures_stay_with_the_original_pack(self):
        source = ("--world", self.world)
        for mid, selected, other in ((119, "High Pressure Alloy Smelter", "High Pressure Steam Alloy Smelter"),
                                     (12070, "Name Remover", "去命名器")):
            self.place(tile(mid, mHasBeenUpdated=1))
            self.result("scan", *source, "--all", "--out", self.a, "--strict")
            for selector, rc in ((selected, 0), (other, 1)):
                self.result("check", *source, "--machine", selector, "--expect-count", 1, rc=rc)
                self.replay(self.a, 1, "--machine", selector, rc=rc)
        self.place(dict(TILE_ENTITIES[0], mID=12501))
        self.result("scan", *source, "--all", "--out", self.a, "--strict")
        self.result("check", *source, "--machine", 12501, "--expect-count", 1)
        self.replay(self.a, 1, "--machine", 12501)
        self.replay(self.a, 1)

    def test_h02_auto_same_display_different_java_packages(self):
        source = ("--world", self.world)
        old, new = (profile.machine_for_id(12791).class_name for profile in registry().profiles)
        self.assertNotEqual(old, new)
        self.place(tile(12791, fueltype=1))
        self.result("scan", *source, "--all", "--out", self.a, "--strict")
        for selector, rc in ((old, 0), (new, 1)):
            self.result("check", *source, "--machine", selector, "--expect-count", 1, rc=rc)
            self.replay(self.a, 1, "--machine", selector, rc=rc)
        ambiguous = self.edited(self.a, lambda doc: doc["entries"][0]["fields"].pop("machineClass"))
        self.replay(ambiguous, 0, "--machine", old, rc=3)

    def test_h02_schema_exposes_full_class_only_for_ambiguous_offline_labels(self):
        for mid, ambiguous in ((12791, True), (15410, False)):
            rows = self.result("machines", "--query", mid, "--schema", "--field", "machineClass")
            self.assertEqual({row["pack"] for row in rows}, {"2.8.4", "2.9.0"})
            for row in rows:
                if not ambiguous:
                    self.assertEqual(row["missing_fields"], ["machineClass"])
                    continue
                self.assertEqual(row["missing_fields"], [])
                field, = row["fields"]
                self.assertEqual((field["name"], field["kind"], field["source"], field["live"]),
                                 ("machineClass", "string", "registry", False))

    def test_x02_generic_row_may_not_declare_registration_aliases(self):
        self.place(tile(999999))
        self.result("scan", *self.source, "--all", "--out", self.a, "--strict")
        self.replay(self.a, 1, "--machine", 999999)
        for field in ("machineName", "machineClass", "machineDisplay", "machineDisplayZh", "machineCategory"):
            value = "hatch" if field == "machineCategory" else "MTEHatchEnergy"
            self.replay(self.a, 1, "--machine", value, rc=1)
            path = self.edited(self.a, lambda doc: doc["entries"][0]["fields"].update({field: value}))
            self.assertIn("scope_conflict", self.replay(path, 1, "--machine", value, rc=3)["scope"]["reasons"])
            self.strict_diff(path, path, rc=3)
        for label in ("NeverSeen", "GTMachineProfile", "GTMultiblock"):
            path = self.edited(self.a, lambda doc: doc["entries"][0].update(machine=label))
            self.assertIn("scope_conflict", self.replay(path, 1, "--machine", label, rc=3)["scope"]["reasons"])
        self.place(tile(999999, mProgresstime=1, mMaxProgresstime=8))
        self.result("scan", *self.source, "--compact", "--out", self.a, "--strict")
        self.replay(self.a, 1)

    def test_x03_unknown_selector_on_empty_evidence(self):
        self.place(tile(15410))
        self.result("scan", *self.source, "--machine", 56789765, "--out", self.a, "--strict")
        self.replay(self.a, 0)
        name = "NeverSeenMachine00000"
        path = self.edited(self.a, lambda doc: doc["snapshot"]["meta"]["scope"].update(machine=name))
        self.replay(path, 0, rc=3)
        self.replay(path, 0, "--machine", name, rc=3)
        self.strict_diff(path, path, rc=3)
        self.place(tile(15410))
        self.result("scan", *self.source, "--machine", "VENDING_MACHINE_CONTROLLER",
                    "--out", self.a, "--strict")
        self.replay(self.a, 0, "--machine", "VENDING_MACHINE_CONTROLLER")
        self.place(dict(x=1, y=40, z=1, id="other"))
        for plugin in ("Meter", "My-Meter", "My Meter", "my_meter", "传感器-1"):
            self.result(*self.plugin(plugin), "scan", *self.source, "--machine", plugin,
                        "--out", self.a, "--strict")
            self.replay(self.a, 0)
            self.replay(self.a, 0, "--machine", plugin)

    def test_x03_outer_count_and_page_must_describe_the_actual_view(self):
        self.place(tile(15410))
        view = self.result("scan", *self.source, "--all", "--out", self.a, "--strict")
        wrong = dict(offset=0, limit=1, returned=0, total=100, truncated=True, next_offset=1)
        for change in (dict(count=0, page=wrong), dict(count=0), dict(count=True), dict(page=wrong),
                       dict(page={**view["page"], "returned": True}), dict(page=None)):
            path = self.edited(self.a, lambda doc: doc.update(change))
            self.assertIn("scope_conflict", self.replay(path, 1, rc=3)["scope"]["reasons"])
            self.strict_diff(path, path, rc=3)
        for args, count, rc in (((), 4, 0), (("--offset", 0, "--limit", 6), 4, 0),
                                (("--offset", 1, "--limit", 2), 2, 3), (("--offset", 20), 0, 3),
                                (("--limit", 2), 2, 3)):
            view = self.scan("--all", "--compact", *args, "--out", self.a)
            self.b.write_text(json.dumps(view), encoding="utf8")
            check = self.replay(self.b, count, rc=rc)
            self.assertNotIn("scope_conflict", check["scope"]["reasons"])
            self.replay(self.a, 4 if "--offset" in args else count, rc=0 if "--offset" in args else rc)

    def test_x07_repeating_a_plugin_filter_does_not_expand_the_saved_machine_range(self):
        self.place(tile(15410), tile(40, x=2))
        plugin = self.plugin("Meter")
        machine = ("--machine", 15410)
        name = ("--where", "machineName=MTEEyeOfHarmony")
        filters = (*name, "--where", "value=2")
        self.result(*plugin, "scan", *self.source, "--all", "--out", self.a, "--strict")
        self.replay(self.a, 0, *filters, rc=1)
        self.result(*plugin, "check", *self.source, *machine, *filters, "--expect-count", 0)
        for where in ((), name):
            self.result(*plugin, "scan", *self.source, *machine, *where, "--out", self.a, "--strict")
            self.replay(self.a, 1)
            self.replay(self.a, 0, *machine, *filters)
            self.assertIn("target_not_covered", self.replay(self.a, 0, *filters, rc=3)["scope"]["reasons"])
            self.result(*plugin, "scan", *self.source, *where, "--out", self.a, "--strict")
            self.replay(self.a, 1, *where)
            self.assertIn("target_not_covered", self.replay(self.a, 0, *filters, rc=3)["scope"]["reasons"])

    def test_x07_builtin_category_does_not_prove_an_id_scan_includes_other_multiblocks(self):
        self.place(tile(15410, mProgresstime=1), tile(15411, x=2, mProgresstime=2))
        machine = ("--machine", 15410)
        category = ("--where", "machineCategory=multiblock")
        filters = (*category, "--where", "progress=2")
        self.result("check", *self.source, *machine, *filters, "--expect-count", 0)
        for where in ((), category):
            self.result("scan", *self.source, *where, "--out", self.a, "--strict")
            self.replay(self.a, 0, *filters, rc=1)
            self.result("scan", *self.source, *machine, *where, "--out", self.a, "--strict")
            self.replay(self.a, 0, *machine, *filters)
            self.assertIn("target_not_covered", self.replay(self.a, 0, *filters, rc=3)["scope"]["reasons"])

    def test_x07_replaying_the_original_dimension_or_box_preserves_the_plugin_query(self):
        self.place(tile(15410), tile(40, x=2))
        plugin = self.plugin("Meter")
        name = ("--where", "machine=Meter")
        for spatial in (("--dim", 0), ("--box", "0,0,0,15,255,15")):
            self.result(*plugin, "scan", *self.source, *spatial, *name, "--out", self.a, "--strict")
            self.replay(self.a, 1, *spatial, *name)
            self.replay(self.a, 0, *spatial, *name, "--where", "value=2", rc=3)
            self.replay(self.a, 0, "--box", "2,0,0,15,255,15", *name, rc=3)
