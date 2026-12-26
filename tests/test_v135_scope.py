"""Synthetic worlds and captures for the v1.3.5 scope audit."""

import json
import zipfile

from gtnh_save_inspector import __version__, services
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


def scope(data):
    return data["snapshot"]["meta"]["scope"]


def legacy(data, version="1.3.3"):
    scope(data)["tool_version"] = data["tool_version"] = version
    scope(data)["dimension_aliases"] = []
    return data


class ScopeAuditTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "world"
        self.world.mkdir()
        self.header = gzipped({"Data": {"LevelName": "Test", "RandomSeed": 321}})
        (self.world / "level.dat").write_bytes(self.header)
        self.tile = dict(TILE_ENTITIES[0], mProgresstime=17)
        self.region("", self.tile)

    def region(self, folder, *tiles):
        path = self.world / folder / "region" / "r.0.0.mca"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(build_region({0: list(tiles)}))

    def archive(self, name, dims):
        path = self.root / (name + ".zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("World/level.dat", self.header)
            for dim, tiles in dims.items():
                prefix = dim + "/" if dim else ""
                archive.writestr("World/" + prefix + "region/r.0.0.mca", build_region({0: tiles}))
        return path

    def capture(self, source, *flags):
        return self.result("scan", "--world", source, "--profile", "2.8.4", "--strict", *flags)

    def save(self, name, data):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(data), encoding="utf8")
        return path

    def compare(self, left, right, rc=0):
        return self.result("diff", "--a", left, "--b", right, "--strict", "--max-changes", 0,
                           rc=rc)["comparison"]

    def test_r02_old_aliases_do_not_join_unrelated_positions(self):
        for first, second in (("Straße", "STRASSE"), ("Mods/Straße", "Mods/STRASSE"),
                              ("Mods/Alpha", "Mods/ALPHA")):
            source = self.archive("names", {"": [], first: [self.tile], second: [self.tile]})
            a = legacy(self.capture(source, "--dim", first))
            left = self.save("first", a)
            right = self.save("second", legacy(self.capture(source, "--dim", second)))
            self.assertEqual(self.compare(left, left)["compared"], 1)
            for pair in ((left, right), (right, left)):
                result = self.compare(*pair, rc=3)
                self.assertIn("dims_mismatch", result["reasons"])
                self.assertEqual(result["compared"], 0)
            self.result("check", "--snapshot", left, "--dim", first, "--expect-count", 1)
            self.result("check", "--snapshot", left, "--dim", second, "--expect-count", 1, rc=3)
            self.assertIsNone(services.snapshot_entry(a, second, [1, 49, 1]))
            self.assertIsNotNone(services.snapshot_entry(a, first, [1, 49, 1]))
            empty = self.archive("empty", {"": [], first: [], second: [self.tile]})
            path = self.save("empty", legacy(self.capture(empty, "--dim", first)))
            self.result("check", "--snapshot", path, "--dim", first, "--expect-count", 0)
            self.result("check", "--snapshot", path, "--dim", second, "--expect-count", 0, rc=3)
            single = self.archive("single", {"": [], first: [self.tile]})
            same = self.save("new", self.capture(single, "--dim", first))
            self.assertEqual(self.compare(left, same)["compared"], 1)
            self.assertEqual(self.compare(right, same, rc=3)["compared"], 0)

    def test_r02_empty_selection_cannot_prove_a_folded_sibling_absent(self):
        self.region("Straße")
        self.region("STRASSE", self.tile)
        archive = self.archive("siblings", {"": [self.tile], "Straße": [], "STRASSE": [self.tile]})
        for source in (self.world, archive):
            data = self.capture(source, "--dim", "Straße")
            current = self.save("new", data)
            for path in (current, self.save("old", legacy(data))):
                self.result("check", "--snapshot", path, "--dim", "Straße", "--expect-count", 0)
                self.result("check", "--snapshot", path, "--dim", "STRASSE", "--expect-count", 0, rc=3)
            self.result("check", "--world", source, "--dim", "STRASSE", "--expect-count", 0, rc=1)
            self.result("check", "--world", source, "--dim", "STRASSE", "--expect-count", 1)

    def test_f14_plugins_loaded_only_for_replay_cannot_prove_absence(self):
        self.region("", {"x": 1, "y": 49, "z": 1, "id": "meter", "reading": 15})
        plugins = []
        for priority, name in enumerate(("TestExtractor", "TempReader"), 1):
            path = self.root / (name + ".py")
            path.write_text(f"""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = {name!r}
    priority = {priority}
    def matches(self, te): return 'reading' in te
    def extract(self, te): return {{'sensor': te['reading']}}
""", encoding="utf8")
            plugins.extend(("--plugin", path))
        path = self.root / "meter.json"
        self.result(*plugins[2:], "scan", "--world", self.world, "--all", "--out", path, "--strict")
        self.result("check", "--snapshot", path, "--where", "machine=TempReader", "--expect-count", 1)
        for selector in (("--where", "machine=TestExtractor"), ("--machine", "TestExtractor")):
            for loaded in ([], plugins):
                result = self.result(*loaded, "check", "--snapshot", path, *selector, "--expect-count", 0, rc=3)
                self.assertIn("target_not_covered", result["scope"]["reasons"])
            self.result(*plugins, "check", "--world", self.world, "--all", *selector, "--expect-count", 1)

    def test_o02_generic_fallback_cannot_claim_registered_ids(self):
        for extra in ({}, {"mProgresstime": 1, "mMaxProgresstime": 2}):
            self.region("", dict(id="gregtech:gt.blockmachines", x=1, y=49, z=1, mID=999999, **extra))
            for profile in ((), ("--profile", "2.8.4")):
                data = self.result("scan", "--world", self.world, "--all", *profile, "--strict")
                path = self.save("original", data)
                self.result("check", "--snapshot", path, "--machine", 999999, "--expect-count", 1)
                for mid in (15410, 2741):
                    data["entries"][0]["fields"]["mID"] = mid
                    edited = self.save("edited", data)
                    for machine, count in ((mid, 1), ("MTEEyeOfHarmony", 0), ("GTMachineProfile", 0)):
                        result = self.result("check", "--snapshot", edited, "--machine", machine,
                                             "--expect-count", count, rc=3)
                        self.assertIn("scope_conflict", result["scope"]["reasons"])
                    self.compare(edited, edited, rc=3)

    def test_o03_unrecognized_writer_cannot_certify_a_legacy_zero(self):
        data = self.capture(self.world)
        data["entries"][0]["fields"]["outputEU"] = 0
        for top, inner in (("v1.3.3", None), (" 1.3.3 ", " 1.3.3 "), ("foo", "foo"),
                           ("9.0.0", __version__), (__version__, "foo"), (None, None)):
            for target, value in ((data, top), (scope(data), inner)):
                if value is None:
                    target.pop("tool_version", None)
                else:
                    target["tool_version"] = value
            path = self.save("unknown", data)
            result = self.result("check", "--snapshot", path, "--expect", "outputEU=0", rc=3)
            self.assertIn("scope_conflict", result["scope"]["reasons"])
            self.compare(path, path, rc=3)
        for outer in (True, False):
            legacy(data)
            (data if outer else scope(data)).pop("tool_version")
            path = self.save("old", data)
            self.result("check", "--snapshot", path, "--expect", "outputEU=0", rc=3)
            self.result("check", "--snapshot", path, "--expect", "progress=17")

    def test_o06_zero_is_root_and_escaped_zero_is_a_physical_child(self):
        child = dict(self.tile, mProgresstime=43)
        self.region("0", child)
        self.region("overworld", self.tile)
        archive = self.archive("zero", {"": [self.tile], "0": [child], "overworld": [self.tile]})
        paths = []
        for source in (self.world, archive):
            data = self.capture(source)
            self.assertEqual(scope(data)["dims"], ["overworld", "./0", "./overworld"])
            path = self.save(source.name, data)
            paths.append(path)
            for dim, progress in (("0", 17), ("overworld", 17), ("./0", 43), ("./overworld", 17)):
                for origin in (("--world", source), ("--snapshot", path)):
                    self.result("check", *origin, "--dim", dim, "--expect-count", 1,
                                "--expect", f"progress={progress}")
                row = services.snapshot_entry(data, dim, [1, 49, 1])
                self.assertEqual(row["fields"]["progress"], progress)
                detail = self.result("show", "--world", source, "--dim", dim, "--pos", "1,49,1", "--strict")
                self.assertEqual(detail["dim"], row["dim"])
        self.assertEqual(self.compare(*paths)["compared"], 3)

    def test_o06_old_child_only_capture_cannot_answer_root_query(self):
        self.region("0", dict(self.tile, mProgresstime=43))
        for args in ((), ("--dim", "./0")):
            old = legacy(self.capture(self.world, *args), "1.3.4")
            new = self.save("new", self.capture(self.world, *args))
            meta = old["snapshot"]["meta"]
            for container in (meta, scope(old)):
                container["dims"] = ["0" if dim == "./0" else dim for dim in container["dims"]]
            scope(old)["dimension_aliases"] = ["overworld", "0"]
            for row in old["entries"]:
                if row["dim"] == "./0":
                    row["dim"] = "0"
            path = self.save("old", old)
            self.assertEqual(self.compare(path, new)["compared"], len(old["entries"]))
            self.result("check", "--snapshot", path, "--dim", "./0", "--expect", "progress=43")
            self.result("check", "--snapshot", path, "--dim", "0", "--expect", "progress=17",
                        rc=3 if args else 0)
            self.assertEqual(services.snapshot_entry(old, "./0", [1, 49, 1])["dim"], "0")
            root = services.snapshot_entry(old, "0", [1, 49, 1])
            self.assertEqual(root and root["dim"], None if args else "overworld")

    def test_o07_label_filter_compares_actual_dimension_coverage(self):
        left = self.archive("left", {"": [self.tile], "DIM1": [self.tile]})
        right = self.archive("right", {"": [self.tile], "DIM_1": []})
        for where, rc in (((), 1), (("--where", "dim!=DIM1"), 3),
                          (("--where", "dim!=DIM1", "--where", "dim!=DIM_1"), 0),
                          (("--where", "dim=overworld"), 0)):
            a = self.save("a", self.capture(left, "--all", *where))
            b = self.save("b", self.capture(right, "--all", *where))
            for pair in ((a, b), (b, a)):
                result = self.compare(*pair, rc=rc)
                self.assertEqual("dims_mismatch" in result["reasons"], rc == 3)

    def test_o07_nonempty_legacy_census_reports_its_recorded_boundary(self):
        data = legacy(self.capture(self.world, "--all"))
        path = self.save("legacy", data)
        result = self.result("check", "--snapshot", path, "--machine", 15410, "--expect-count", 1)
        self.assertTrue(result["scope"]["recorded_dims_only"])
        self.assertEqual(self.compare(path, path)["recorded_dims_only"], {"a": ["overworld"], "b": ["overworld"]})
        self.result("check", "--snapshot", path, "--machine", 999999, "--expect-count", 0, rc=3)
        self.result("check", "--snapshot", path, "--dim", 0, "--machine", 999999, "--expect-count", 0)
