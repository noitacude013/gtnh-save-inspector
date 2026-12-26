"""Evidence must survive both native queries and replay by another process."""

import json
import struct
import zipfile

from gtnh_save_inspector import services
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest, WORLD


class AssertionIntegrityTest(CommandTest):
    def world(self, *tiles, name="world", filename="r.0.0.mca"):
        folder = self.root / name
        (folder / "region").mkdir(parents=True)
        (folder / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Proof"}}))
        (folder / "region" / filename).write_bytes(build_region({0: list(tiles)}))
        return folder

    def backup(self, world):
        path = world.with_suffix(".zip")
        with zipfile.ZipFile(path, "w") as archive:
            for f in world.rglob("*"):
                if f.is_file():
                    archive.write(f, "world/" + f.relative_to(world).as_posix())
        return path

    def test_misplaced_entity_cannot_prove_zero_inside_an_empty_slot(self):
        bad = self.world(dict(TILE_ENTITIES[0], x=17))
        for source in (bad, self.backup(bad)):
            for target in (("--pos", "17,49,1"), ("--box", "16,0,0,31,255,15")):
                flags = ("--world", source, "--profile", "2.8.4", "--machine", 15410, *target)
                for jobs in (1, 3):
                    result = self.result("check", *flags, "--jobs", jobs, "--expect-count", 0, rc=3)
                    self.assertEqual(result["reason"], "parse_errors")
                    self.assertEqual(result["scope"]["stats"]["chunks"], 1)
                saved = self.root / "point.json"
                self.result("scan", *flags, "--strict", "--out", saved, rc=3)
                self.result("check", "--snapshot", saved, "--expect-count", 0, rc=3)
        # A valid empty slot is still a useful assertion.
        self.check("--profile", "2.8.4", "--pos", "17,49,1", "--expect-count", 0)

    def test_mixed_case_region_names_match_directory_zip_and_point_queries(self):
        for i, extension in enumerate(("mca", "MCA", "McA")):
            w = self.world(TILE_ENTITIES[0], name=str(i), filename="r.0.0." + extension)
            for source in (w, self.backup(w)):
                args = ("--world", source, "--profile", "2.8.4")
                row = self.result("show", *args, "--pos", "1,49,1", "--strict")
                self.assertEqual(row["fields"]["mID"], 15410)
                self.result("check", *args, "--machine", 15410, "--expect-count", 0, rc=1)
                self.assertEqual(self.result("scan", *args, "--strict")["count"], 1)
        with zipfile.ZipFile(source, "a") as archive:
            archive.writestr("world/region/r.0.0.MCA", build_region({0: []}))
        for cmd in (("show", "--pos", "1,49,1"), ("scan",)):
            msg = self.error(*cmd, "--world", source, "--strict")
            self.assertIn("multiple region files", msg["error"])

    def test_marker_free_unreadable_nbt_does_not_pass_fast_assertions(self):
        world = self.world(TILE_ENTITIES[0])
        region = world / "region/r.0.0.mca"
        data = bytearray(region.read_bytes())
        # Uncompressed TAG_Compound with a valid header but no end tag.
        data[8192:8200] = struct.pack(">I", 4) + bytes([3, 10, 0, 0])
        region.write_bytes(data)
        for source in (world, self.backup(world)):
            args = ("--world", source, "--profile", "2.8.4", "--machine", 15410)
            for flags in ((), ("--fast",)):
                check = self.result("check", *args, *flags, "--expect-count", 0, rc=3)
                self.assertEqual(check["reason"], "parse_errors")
                self.assertEqual(check["scope"]["fast_requested"], bool(flags))
                self.assertFalse(check["scope"]["fast"])
            view = self.result("scan", *args, "--fast")
            self.assertEqual(view["reason"], "unverified_chunks")
            self.assertEqual(view["status"], "PARTIAL")
            saved = self.root / "from-stdout.json"
            saved.write_text(json.dumps(view), encoding="utf8")
            self.result("check", "--snapshot", saved, "--expect-count", 0, rc=3)

    def test_conflicts_do_not_cast_votes_or_hide_an_ambiguous_id(self):
        ambiguous = dict(id="BaseMetaTileEntity", mID=790, x=0, y=64, z=0)
        voter = dict(ambiguous, mID=15311, x=1, wirelessModeEnabled=1)
        for i, (locations, enough) in enumerate((
                ([1], False), ([1, 1], False), ([1, 1, 2], False),
                ([1, 17], False), ([1, 2], True))):
            w = self.world(ambiguous, *(dict(voter, x=x) for x in locations), name=str(i))
            args = ("--world", w, "--pos", "0,64,0")
            if enough:
                self.assertEqual(self.result("show", *args, "--strict")["machine"],
                                 "MTEIndustrialCentrifuge")
            else:
                self.assertEqual(self.error("show", *args, "--strict", rc=3)["reason"],
                                 "ambiguous_profile")
            self.result("check", *args, "--machine", "MTEIndustrialCentrifuge",
                        "--expect-count", 1, rc=0 if enough else 3)

    def test_id_type_errors_survive_selection_and_replay(self):
        for i, mid in enumerate(("15410", 15410.0)):
            w = self.world(dict(TILE_ENTITIES[0], mID=mid), name=str(i))
            saved = self.root / "bad-id.json"
            self.result("scan", "--world", w, "--all", "--strict", "--out", saved, rc=3)
            self.assertEqual(self.error("show", "--world", w, "--pos", "1,49,1", "--strict",
                                        rc=3)["reason"], "invalid_fields")
            for src in (("--world", w), ("--snapshot", saved)):
                issue = self.result("check", *src, "--machine", 15410, "--expect-count", 0, rc=3)
                self.assertIn("invalid_fields", issue["scope"]["reasons"])

    def test_external_rows_cannot_hide_a_registered_machine_by_changing_its_id(self):
        saved = self.root / "all.json"
        self.scan("--all", "--out", saved)
        for change in (lambda f: f.update(mID=140), lambda f: f.update(machineIds=[140]),
                       lambda f: f.clear(), lambda f: (f.pop("mID"), f.pop("machineIds"))):
            path = self.edited(saved, lambda doc: change(doc["entries"][-1]["fields"]))
            issue = self.result("check", "--snapshot", path, "--machine", 40, "--expect-count", 0, rc=3)
            self.assertIn("scope_conflict", issue["scope"]["reasons"])
            self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)

    def test_zero_match_guard_and_exact_replay(self):
        for term in ("mID=40", "machine=MTEHatchEnergy", "machineCategory=hatch"):
            self.assertEqual(self.check("--where", term, "--expect-count", 0, rc=3)["reason"],
                             "target_not_covered")
            self.check("--all", "--where", term, "--expect-count", 0, rc=1)
        for term in ("machine=MTEEyeOfHarmny", "dim=bogus"):
            self.check("--all", "--where", term, "--expect-count", 0, rc=3)
        range_query = ("--where", "mID>=40", "--where", "mID<=40", "--expect-count", 0)
        self.check(*range_query, rc=3)
        self.check("--all", *range_query, rc=1)
        self.check("--where", "mID>0", "--where", "progress>99999999", "--expect-count", 0)
        saved = self.root / "subset.json"
        for term in ("mID>0", "mID>=100", "machineCategory!=pipe"):
            self.scan("--where", term, "--strict", "--out", saved)
            self.result("check", "--snapshot", saved, "--where", term, "--expect-count", 3)
            self.result("check", "--snapshot", saved, "--where", "mID>-1", "--expect-count", 3, rc=3)

    def test_valid_id_cannot_mask_misspelled_machine_or_missing_selection(self):
        saved = self.root / "all.json"
        self.scan("--all", "--out", saved)
        for flags in (("--machine", "MTEEyeOfHarmny", "--where", "mID=15410"),
                      ("--where", "machine=MTEEyeOfHarmny", "--where", "mID=15410"),
                      ("--machine", 15410, "--where", "machine=MTEEyeOfHarmny"),
                      ("--where", "machine=MTEEyeofHarmony"), ("--where", "machine=MTE")):
            self.check("--all", *flags, "--expect-count", 0, rc=3)
            self.result("check", "--snapshot", saved, *flags, "--expect-count", 0, rc=3)
        self.check("--machine", "EyeOfHarm", "--expect-count", 1)
        for edit in (lambda s: s.pop("selection"), lambda s: s.update(profile="9.9.9")):
            invalid = self.edited(saved, lambda doc: edit(doc["snapshot"]["meta"]["scope"]))
            self.result("check", "--snapshot", invalid, "--expect-count", 4, rc=3)

    def test_raw_alias_is_replayable_but_cannot_override_another_registered_name(self):
        name = "CustomCore"
        w = self.world(dict(TILE_ENTITIES[0], machineName=name))
        saved = self.root / "aliases.json.gz"
        self.result("scan", "--world", w, "--machine", name, "--strict", "--out", saved, "--compact")
        self.result("check", "--snapshot", saved, "--expect-count", 1)
        self.result("check", "--snapshot", saved, "--machine", name, "--expect-count", 1)
        name = "MTEBrickedBlastFurnace"
        w = self.world(dict(TILE_ENTITIES[0], machineName=name), TILE_ENTITIES[3], name="conflict")
        self.result("scan", "--world", w, "--all", "--out", saved)
        for src in (("--world", w), ("--snapshot", saved)):
            self.result("check", *src, "--machine", name, "--expect-count", 1, "--expect", "mID=140")

    def test_plugin_cannot_gain_builtin_extractor_name_during_replay(self):
        plugin = self.root / "gauge.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Gauge(Extractor):
    name = "MyGauge"
    priority = 1
    def matches(self, te): return te.get("mID") in (15410, 40)
    def extract(self, te): return {"value": 7}
""", encoding="utf8")
        path = self.root / "plugin.json"
        self.result("--plugin", plugin, "scan", "--world", WORLD, "--all", "--out", path)
        for selector, expected in (("GTMachineProfile", 2), ("GTMachine", 2), ("MyGauge", 2),
                                   (15410, 1), ("MTEEyeOfHarmony", 1), ("hatch", 1)):
            for src in (("--world", WORLD), ("--snapshot", path)):
                self.result("--plugin", plugin, "check", *src, "--machine", selector,
                            "--expect-count", expected)
        self.result("check", "--snapshot", path, "--machine", "GTMachineProfile",
                    "--expect-count", 4, rc=1)
        self.result("check", "--snapshot", path, "--machine", "MyGauge", "--where",
                    "value>100", "--expect-count", 0)
        for selector in ("GTMachine", "GTMachineProfile"):
            self.result("--plugin", plugin, "scan", "--world", WORLD, "--machine", selector,
                        "--out", path)
            for flags in (("--machine", 15410), ("--where", "mID=15410")):
                self.result("check", "--snapshot", path, *flags, "--expect-count", 0, rc=3)

    def test_plugin_name_and_payload_are_not_registration_credentials(self):
        plugin = self.root / "custom.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Gauge(Extractor):
    name = "MTEEyeOfHarmony"
    priority = -10
    def matches(self, te): return te.get('mID') == 40 or te.get("id") == "custom"
    def extract(self, te):
        return {"machineName": "AuxiliarySensor", "reading": 7, "raw": {"mID": 15410}}
""", encoding="utf8")
        path = self.root / "custom.json"
        for flags in ((), ("--all",)):
            self.result("--plugin", plugin, "scan", "--world", WORLD, *flags, "--out", path)
            for src in (("--world", WORLD), ("--snapshot", path)):
                self.result("--plugin", plugin, "check", *src, "--machine", "MTEEyeOfHarmony",
                            "--expect-count", 1, "--expect", "mID=15410")
                self.result("--plugin", plugin, "check", *src, "--machine", "AuxiliarySensor",
                            "--expect-count", 1, rc=3)
        w = self.world(dict(id="custom", x=1, y=1, z=1))
        self.result("--plugin", plugin, "scan", "--world", w, "--all", "--out", path)
        for src in (("--world", w), ("--snapshot", path)):
            for selector in ("multiblock", 15410, "MTEEyeOfHarmony"):
                self.result("--plugin", plugin, "check", *src, "--machine", selector, "--expect-count", 0)

    def test_exact_long_and_double_have_same_check_and_diff_semantics(self):
        native = 2 ** 60
        for sign in (1, -1):
            value = sign * native
            paths = []
            for i, number in enumerate((Raw(4, value), float(value))):
                w = self.world(dict(TILE_ENTITIES[0], large=number), name="%s-%d" % (sign, i))
                path = self.root / (w.name + ".json")
                paths.append(path)
                out = self.result("scan", "--world", w, "--safe-integers", "--out", path)
                self.assertEqual(out["entries"][0]["fields"]["extra"]["large"], str(value))
                self.assertEqual(services.load_snapshot(str(path))["entries"][0]["fields"]["extra"]["large"],
                                 value)
                for src in (("--world", w), ("--snapshot", path)):
                    self.result("check", *src, "--expect", "extra.large=%d" % value)
                    self.result("check", *src, "--expect", "extra.large=%d" % (value + sign * 24), rc=1)
            self.result("diff", "--a", paths[0], "--b", paths[1], "--max-changes", 0)
