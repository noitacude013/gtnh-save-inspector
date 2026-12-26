"""Assertions and comparisons must agree across capture and CLI replay."""

import json

from gtnh_save_inspector import services
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest, WORLD


class ReplayEvidenceTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.saved = self.root / "capture.json"

    def world(self, *tiles):
        folder = self.root / "custom"
        (folder / "region").mkdir(parents=True, exist_ok=True)
        (folder / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Fixture"}}))
        (folder / "region" / "r.0.0.mca").write_bytes(build_region({0: list(tiles)}))
        return folder

    def test_unknown_id_cannot_claim_a_registered_name(self):
        row = dict(id="BaseMetaTileEntity", mID=999999, mProgresstime=10, mMaxProgresstime=20,
                   x=2, y=64, z=1, machineName="MTEEyeOfHarmony")
        world = self.world(row, TILE_ENTITIES[0])
        scan = self.result("scan", "--world", world, "--profile", "2.8.4", "--all",
                           "--out", self.saved, "--strict")
        self.assertEqual(scan["count"], 2)
        self.assertEqual(scan["entries"][1]["machine"], "GTMultiblock")
        old = self.edited(self.saved, lambda data: data["entries"][1].update(
            machine_alias="MTEEyeOfHarmony"))
        for source in (("--world", world, "--profile", "2.8.4"),
                       ("--snapshot", self.saved), ("--snapshot", old)):
            args = ("check", *source, "--machine", "MTEEyeOfHarmony", "--expect-count", 1)
            self.result(*args, "--expect", "mID=15410")
            self.result(*args, "--expect", "mID=999999", rc=1)
            self.result("check", *source, "--machine", 999999, "--expect-count", 1)

    def test_external_registered_fields_cannot_disagree_with_the_profile(self):
        self.scan("--all", "--profile", "2.8.4", "--out", self.saved)
        doc = services.load_snapshot(self.saved)
        self.assertEqual(doc["entries"][-1]["fields"]["mID"], 40)
        for edit in (lambda r: r["fields"].update(machineCategory="pipe"),
                     lambda r: r["fields"].update(machineName="MTEEyeOfHarmony"),
                     lambda r: r["fields"].update(machineIds=[40, 140]),
                     lambda r: r["fields"].update(mID=140, machineIds=[]),
                     lambda r: r.update(fields={"progress": 1}),
                     lambda r: r.update(machine="MTEEyeOfHarmony")):
            path = self.edited(self.saved, lambda d: edit(d["entries"][-1]))
            for flags in (("--where", "machineCategory=hatch"), ("--machine", "hatch"),
                          ("--machine", 40)):
                result = self.result("check", "--snapshot", path, *flags, "--expect-count", 0, rc=3)
                self.assertIn("scope_conflict", result["scope"]["reasons"])
            self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)
        self.result("check", "--snapshot", self.saved, "--where", "machineCategory=hatch",
                    "--expect-count", 1)

    def test_excluded_runtime_aliases_and_overlapping_ids_block_catalog_inference(self):
        eye = TILE_ENTITIES[0]
        pipe = dict(x=2, y=49, z=1, id="BaseMetaPipeEntity", mID=15410, mConnections=3)
        cases = (
            (dict(pipe, id="BaseMetaTileEntity", mID=40, machineName="EyeOfHarmonyAlias"),
             (), "EyeOfHarmony"),
            (dict(eye, mID=999999, x=2), ("--machine", 15410), "MTEEyeOfHarmony"),
            (pipe, (), "15410"),
            (pipe, ("--machine", "MTEEyeOfHarmony"), "15410"),
        )
        for tile, original, query in cases:
            with self.subTest(tile=tile["mID"], original=original):
                source = ("--world", self.world(eye, tile), "--profile", "2.8.4")
                saved = ("--snapshot", self.saved)
                diff = ("diff", "--a", self.saved, "--b", self.saved, "--machine", query, "--max-changes", 0)
                self.result("scan", *source, *original, "--strict", "--out", self.saved)
                self.result("check", *saved, *original, "--expect-count", 1)
                self.result("check", *source, "--machine", query, "--expect-count", 1, rc=1)
                result = self.result("check", *saved, "--machine", query, "--expect-count", 1, rc=3)
                self.assertIn("target_not_covered", result["scope"]["reasons"])
                self.result(*diff, rc=3)
                if query != "EyeOfHarmony":
                    field = "mID" if query.isdecimal() else "machine"
                    self.result("check", *saved, "--where", field + "=" + query, "--expect-count", 1, rc=3)
                self.result("scan", *source, "--all", "--strict", "--out", self.saved)
                self.result("check", *saved, "--machine", query, "--expect-count", 2)
                self.result(*diff)

    def test_filtered_snapshots_need_selector_evidence_for_a_new_catalog_query(self):
        self.scan("--strict", "--out", self.saved)
        self.result("check", "--snapshot", self.saved, "--machine", 15410, "--expect-count", 1)
        old = self.edited(self.saved, lambda d: d["snapshot"]["meta"]["scope"].pop("selector_exceptions"))
        self.result("check", "--snapshot", old, "--expect-count", 3)
        self.result("check", "--snapshot", old, "--machine", 15410, "--expect-count", 1, rc=3)
        for bad in (None, {}, {"excluded": [True], "custom_aliases": False, "overflow": False}):
            edited = self.edited(self.saved, lambda d: d["snapshot"]["meta"]["scope"].update(
                selector_exceptions=bad))
            self.result("check", "--snapshot", edited, "--expect-count", 3, rc=3)

    def test_boolean_changes_survive_recursion_and_unrelated_masks(self):
        source = self.baseline()
        for before, after, mask in ((True, 1, "value"), (False, 0, "value"),
                                    ({"flag": True}, {"flag": 1}, "value.flag"),
                                    ([False], [0], "value"),
                                    ({"items": [{"ok": True}]}, {"items": [{"ok": 1}]}, "value.items")):
            data = services.load_snapshot(source)
            data["entries"][0]["fields"]["value"] = before
            self.saved.write_text(json.dumps(data), encoding="utf8")
            revised = self.edited(self.saved, lambda d: d["entries"][0]["fields"].update(value=after))
            args = ("diff", "--a", self.saved, "--b", revised)
            for flags in (("--max-changes", 0), ("--ignore", "value.other", "--max-changes", 0),
                          ("--allow-field", "value.other")):
                result = self.result(*args, *flags, rc=1)
                self.assertEqual(len(result["changes"]), 1)
            self.result(*args, "--ignore", mask, "--max-changes", 0)
            self.result(*args, "--allow-field", mask)
        # Integer and integral floating point readings still compare by value.
        other = self.edited(self.saved, lambda d: d["entries"][0]["fields"].update(progress=29178.0))
        self.result("diff", "--a", self.saved, "--b", other, "--max-changes", 0)

    def test_repeated_dimension_exclusion_does_not_widen_capture(self):
        flags = ("--dim", 0, "--where", "dim!=DIM1")
        self.scan(*flags, "--strict", "--out", self.saved)
        self.check(*flags, "--expect-count", 3)
        self.result("check", "--snapshot", self.saved, *flags, "--expect-count", 3)
        for different in (("--dim", 0), ("--where", "dim!=DIM2"), ("--dim", 1, "--where", "dim!=DIM1")):
            self.result("check", "--snapshot", self.saved, *different, "--expect-count", 3, rc=3)

    def test_replay_saved_plugin_conditions_without_loading_the_plugin(self):
        plugin = self.root / "custom.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Gauge(Extractor):
    name = "MyGauge"
    priority = 1
    def matches(self, te): return te.get("mID") in (15410, 40)
    def extract(self, te): return {"reading": 7}
""", encoding="utf8")
        for flags, expected in ((("--where", "machine=MyGauge"), 1),
                                (("--machine", 15410, "--where", "reading>9"), 0),
                                (("--machine", "MyGauge", "--where", "reading>9"), 0)):
            self.result("--plugin", plugin, "scan", "--world", WORLD, *flags, "--out", self.saved,
                        "--strict")
            self.result("check", "--snapshot", self.saved, *flags, "--expect-count", expected)
        for rule in ("reading>1", "readign>9"):
            self.result("check", "--snapshot", self.saved, "--machine", "MyGauge",
                        "--where", rule, "--expect-count", 0, rc=3)

    def test_custom_selector_witness_survives_a_zero_match_filter(self):
        world = self.world(dict(TILE_ENTITIES[0], machineName="CustomCore"))
        flags = ("--machine", "CustomCore", "--where", "progress>40000")
        self.result("scan", "--world", world, *flags, "--out", self.saved, "--strict")
        self.result("check", "--snapshot", self.saved, *flags, "--expect-count", 0)
        self.result("check", "--snapshot", self.saved, "--machine", "CustomCroe",
                    "--where", "progress>40000", "--expect-count", 0, rc=3)

    def test_unregistered_raw_category_cannot_select_a_registered_group(self):
        unknown = dict(id="BaseMetaTileEntity", mID=999999, x=2, y=49, z=1, machineCategory="multiblock")
        source = ("--world", self.world(TILE_ENTITIES[0], unknown), "--profile", "2.8.4")
        query = ("--machine", "multiblock")
        for selection in ((), query, ("--all",)):
            self.result("scan", *source, *selection, "--out", self.saved, "--strict")
            for src in (source, ("--snapshot", self.saved)):
                self.result("check", *src, *query, "--expect-count", 1, "--expect", "mID=15410")
        self.result("check", "--snapshot", self.saved, "--machine", 999999, "--expect-count", 1)

    def test_plugin_source_registration_cannot_be_rewritten_by_an_external_snapshot(self):
        plugin = self.root / "meter.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "Meter"
    priority = 1
    def matches(self, te): return True
    def extract(self, te): return {"reading": 2, "machineName": "aux"}
""", encoding="utf8")
        world = self.world(TILE_ENTITIES[0],
                           dict(TILE_ENTITIES[0], x=2, mID=999999),
                           dict(id="BaseMetaPipeEntity", mID=15410, x=3, y=49, z=1, mConnections=3),
                           dict(id="custom", x=4, y=49, z=1))
        self.result("--plugin", plugin, "scan", "--world", world, "--profile", "2.8.4", "--all",
                    "--strict", "--out", self.saved)
        for query, n in (("MTEEyeOfHarmony", 2), ("pipe", 1), ("15410", 2), ("Meter", 4)):
            self.result("check", "--snapshot", self.saved, "--machine", query, "--expect-count", n)
        for edit in (lambda s, f: s.update(aliases=["mtehatchenergy"]),
                     lambda s, f: s.pop("mID"),
                     lambda s, f: s.pop("aliases"),
                     lambda s, f: f.update(machineClass="MTEHatchEnergy"),
                     lambda s, f: (s.update(machineCategory="hatch"), f.update(machineCategory="hatch"))):
            path = self.edited(self.saved, lambda d: edit(d["entries"][0]["source_identity"],
                                                         d["entries"][0]["fields"]))
            for query in ("MTEHatchEnergy", "15410", "hatch"):
                result = self.result("check", "--snapshot", path, "--machine", query, "--expect-count", 1, rc=3)
                self.assertIn("scope_conflict", result["scope"]["reasons"])
            self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)
        missing = self.edited(self.saved, lambda d: d["entries"][0].pop("source_identity"))
        self.result("check", "--snapshot", missing, "--expect-count", 4, rc=3)
        malformed = self.edited(self.saved, lambda d: d["entries"][0]["source_identity"].update(mID=15410.0))
        self.assertIn("invalid source identity", self.error("check", "--snapshot", malformed)["error"])

    def test_explicit_field_prefix_cannot_evade_zero_match_protection(self):
        self.scan("--out", self.saved)
        for key in ("mID=40", "machineCategory=hatch", "machineName=MTEHatchEnergy"):
            for prefix in ("", "fields."):
                where = ("--where", prefix + key, "--expect-count", 0)
                self.check(*where, rc=3)
                self.result("check", "--snapshot", self.saved, *where, rc=3)
                self.check("--all", *where, rc=1)
        self.check("--all", "--where", "fields.machineName=MTEEyeOfHarmny", "--expect-count", 0, rc=3)
        self.scan("--all", "--where", "fields.mID=40", "--out", self.saved, "--strict")
        self.result("check", "--snapshot", self.saved, "--where", "mID=40", "--expect-count", 1)
