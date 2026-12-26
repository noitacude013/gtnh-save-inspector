"""Reproduce cross-command failures in the v1.3 review using anonymous NBT."""

import json
import os
from unittest import mock

from gtnh_save_inspector import services
from gtnh_save_inspector.filters import matches, parse_filters
from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES, build_region
from tests.test_v13_cli import CommandTest, WORLD


class AutomationTest(CommandTest):
    def fixture(self, rows, *, name="sample", seed=123):
        w = self.root / name
        (w / "region").mkdir(parents=True, exist_ok=True)
        (w / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Sample", "RandomSeed": Raw(4, seed)}}))
        self.put(w, rows)
        return w

    def put(self, folder, rows):
        reg = folder / "region"
        reg.mkdir(parents=True, exist_ok=True)
        (reg / "r.0.0.mca").write_bytes(build_region(
            {"Level": {"xPos": 0, "zPos": 0, "TileEntities": (10, rows)}}))

    def capture(self, name, *args, world=WORLD):
        path = self.root / name
        self.result("scan", "--world", world, "--profile", "2.8.4", "--out", path, *args)
        return path

    def test_full_paging_visits_every_id_once_early_stop_cannot_skip_rows(self):
        start = self.scan("--all", "--limit", 2)
        self.assertIsNone(start["page"]["next_offset"])
        self.assertEqual(start["page"]["restart_offset"], 0)
        for limit in (1, 2, 3, 4, 5):
            offset, seen = 0, []
            while offset is not None:
                page = self.scan("--all", "--limit", limit, "--offset", offset, "--strict")
                seen.extend(row["fields"]["mID"] for row in page["entries"])
                self.assertEqual(page["page"]["total"], 4)
                new = page["page"]["next_offset"]
                self.assertTrue(new is None or new > offset)
                offset = new
            self.assertEqual(seen, [15410, 9403, 140, 40])

    def test_cannot_expand_a_saved_machine_selection_or_change_id_syntax(self):
        narrow = self.capture("eye.json", "--machine", 15410)
        for selection in (["--machine", 140], ["--where", "mID=140"],
                          ["--where", "machine=MTEBrickedBlastFurnace"], ["--where", "mID=140.0"]):
            q = self.result("check", "--snapshot", narrow, "--expect-count", 0, *selection, rc=3)
            self.assertIn("target_not_covered", q["scope"]["reasons"])
        self.result("check", "--snapshot", narrow, "--where", "mID=15410", "--expect-count", 1)
        self.result("check", "--snapshot", narrow, "--machine", "all", "--expect-count", 1, rc=3)
        default = self.capture("default.json")
        self.result("check", "--snapshot", default, "--machine", "all", "--expect-count", 3, rc=3)
        full = self.capture("full.json", "--all")
        self.result("check", "--snapshot", full, "--machine", "all", "--expect-count", 4)
        self.result("check", "--snapshot", full, "--where", "mID=140", "--expect-count", 0, rc=1)

    def test_widening_and_narrowing_bounds_including_zero_rows(self):
        baseline = self.capture("saved.json", "--where", "progress>100")
        for test, code, count in (("progress>0", 3, 1), ("progress>=100", 3, 1),
                                  ("progress>100", 0, 1), ("progress>101", 0, 1),
                                  ("progress=29178", 0, 1), ("progress>500000", 0, 0)):
            result = self.result("check", "--snapshot", baseline, "--expect-count", count,
                                 "--where", test, rc=code)
            self.assertEqual(result["reason"], "target_not_covered" if code else "expectations_met")
        self.result("check", "--snapshot", baseline, "--expect-count", 1)

    def test_large_decimals_exact_and_boolean_types_do_not_leak(self):
        w = self.fixture([dict(TILE_ENTITIES[0], mTotalRunTime=Raw(4, 2**53))])
        base = self.capture("huge.json", world=w)
        args = ["check", "--snapshot", base, "--safe-integers", "--expect-count", 1]
        for val in ("9007199254740993", "9007199254740993.0", "9.007199254740993e15"):
            self.result(*args, "--expect", "totalRun=" + val, rc=1)
            self.result(*args, "--expect", "totalRun<" + val)
        self.result(*args, "--expect", "astralArrayAmount=1e-400", rc=1)
        self.result(*args, "--expect", "parallelAmount=true", rc=1)
        self.result(*args, "--expect", "recipeRunning=true")
        self.error(*args, "--expect", "recipeRunning>0")
        self.assertTrue(matches({"fields": {"v": 0.3}}, parse_filters(["v=0.3"])))
        for one, two in (("machine>1", "mID=10"), ("mID=10", "machine>1")):
            self.error("check", "--world", w, "--where", one, "--where", two, "--expect-count", 0)

    def test_safe_stdout_round_trips_without_changing_numeric_strings(self):
        number = 2**60 + 1
        row = dict(TILE_ENTITIES[0], mTotalRunTime=Raw(4, number),
                   customTag={"identifier": str(number), "quantity": Raw(4, -number)})
        w = self.fixture([row])
        path = self.root / "native.json"
        result = self.result("scan", "--world", w, "--out", path, "--safe-integers")
        self.assertEqual(result["entries"][0]["fields"]["totalRun"], str(number))
        self.assertIn("integer_paths", result)
        wire = self.root / "wire.json"
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            wire.write_text(json.dumps(result), encoding=encoding)
            restored = services.load_snapshot(wire)["entries"][0]["fields"]
            self.assertEqual(restored["extra"]["customTag"], {"identifier": str(number), "quantity": -number})
            self.result("check", "--snapshot", wire, "--expect", "totalRun=%d" % number)
            self.result("diff", "--a", path, "--b", wire, "--max-changes", 0)
        for paths in (1, [[]], [["entries", -1]], [["entries", 0, "machine"]]):
            wire.write_text(json.dumps(dict(result, integer_paths=paths)), encoding="utf8")
            self.error("check", "--snapshot", wire)

    def test_nonfinite_is_unavailable_in_all_formats(self):
        for v in (float("nan"), float("inf"), float("-inf")):
            w = self.fixture([dict(TILE_ENTITIES[0], eyeOfHarmonyOutputpityChance=v)])
            args = ["--world", w, "--machine", 15410]
            check = self.result("check", *args, "--expect", "pityChance!=0", rc=3)
            self.assertIn("invalid_fields", check["scope"]["reasons"])
            self.result("check", *args, "--where", "pityChance>0", "--expect-count", 0, rc=3)
            path = self.root / "bad.json.gz"
            data = self.result("scan", *args, "--strict", "--out", path, rc=3)
            self.assertIsNone(data["entries"][0]["fields"]["pityChance"])
            self.assertIn("pityChance", data["entries"][0]["invalid_fields"])
            self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
            self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)

    def test_field_projection_and_sort_coverage(self):
        row = self.result("show", "--world", WORLD, "--pos", "1,49,1", "--fields", "fields", "--strict")
        self.assertEqual(row["fields"]["progress"], 29178)
        self.assertEqual(self.scan("--all", "--sort", "totalRun", "--strict", rc=3)["reason"], "missing_fields")

    def test_source_fingerprint_and_absent_headers(self):
        for name, seed in (("one", 111), ("two", 222), ("copy", 111)):
            self.capture(name + ".json", world=self.fixture(TILE_ENTITIES, seed=seed, name=name))
        common = ["diff", "--a", self.root / "one.json", "--max-changes", 0]
        self.result(*common, "--b", self.root / "copy.json")
        changed = self.result(*common, "--b", self.root / "two.json", rc=3)
        self.assertIn("source_mismatch", changed["comparison"]["reasons"])
        invalid = self.root / "missing"
        (invalid / "region").mkdir(parents=True)
        for blob in (None, b"invalid header"):
            if blob:
                (invalid / "level.dat").write_bytes(blob)
            q = self.result("check", "--world", invalid, "--machine", 15410, "--expect-count", 0, rc=3)
            self.assertIn("unverified_world", q["scope"]["reasons"])

    def test_same_numeric_dimension_id_does_not_merge_physical_folders(self):
        w = self.fixture([])
        self.put(w / "DIM180", TILE_ENTITIES[:1])
        self.put(w / "PERSONAL_DIM_180", TILE_ENTITIES[1:2])
        snapshot = self.capture("dims.json", "--all", world=w)
        for src in (["--world", w], ["--snapshot", snapshot]):
            for dim, count in (("DIM180", 0), ("PERSONAL_DIM_180", 1)):
                self.result("check", *src, "--dim", dim, "--machine", 40, "--expect-count", count)
            q = self.result("check", *src, "--dim", 180, "--machine", 40, "--expect-count", 1, rc=3)
            self.assertIn("ambiguous_dims", q["scope"]["reasons"])
        self.assertEqual(self.error("show", "--world", w, "--dim", 180,
                                    "--pos", "1,49,1", rc=3)["reason"], "ambiguous_dims")

    def test_inconsistent_scope_is_not_evidence(self):
        original = self.capture("original.json", "--all")
        for change in ({"dims": ["DIM1"]}, {"where": ["progress>99999"]},
                       {"bounds": [0, 0, 0, 1, 1, 1]}, {"machine": "140"},
                       {"selection": {"candidates": 0, "available": {}, "missing": {}}}):
            path = self.edited(original, lambda d, change=change: d["snapshot"]["meta"]["scope"].update(change))
            q = self.result("check", "--snapshot", path, "--expect-count", 4, rc=3)
            self.assertIn("scope_conflict", q["scope"]["reasons"])
            self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)

    def test_explicit_scopes_do_not_expand_filters_or_machines(self):
        one = TILE_ENTITIES[0]
        w = self.fixture([one, dict(one, x=6, mProgresstime=10)])
        by_progress = self.capture("progress.json", "--where", "progress>100", world=w)
        for options in (["--machine", 15410], ["--box", "0,0,0,15,255,15"], ["--dim", 0]):
            self.result("check", "--snapshot", by_progress, *options, "--expect-count", 1, rc=3)
        self.result("check", "--snapshot", by_progress, "--machine", 15410,
                    "--where", "progress>100", "--expect-count", 1)
        for selected in (self.capture("default.json"), self.capture("eye.json", "--machine", 15410)):
            for name in ("MTE", "GTMachineProfile", "GT"):
                self.result("check", "--snapshot", selected, "--machine", name, rc=3)
                self.result("diff", "--a", selected, "--b", selected, "--machine", name,
                            "--max-changes", 0, rc=3)
            for rule in ("mID!=15410", "mID<150", "mID>=100", "machineCategory!=multiblock",
                         "machineDisplay=ULV Energy Hatch"):
                self.result("check", "--snapshot", selected, "--where", rule, "--expect-count", 0, rc=3)

    def test_consistent_dimension_identity_in_diff_and_check(self):
        w = self.fixture(TILE_ENTITIES[:1])
        for name in ("DIM180", "PERSONAL_DIM_180"):
            self.put(w / name, TILE_ENTITIES[:1])
        both = self.capture("both.json", "--all", world=w)
        self.result("check", "--snapshot", both, "--expect-count", 3)
        self.result("diff", "--a", both, "--b", both, "--max-changes", 0)
        saved = services.load_snapshot(both)
        for name in ("DIM180", "PERSONAL_DIM_180"):
            row = services.snapshot_entry(saved, name, [1, 49, 1])
            self.assertEqual(row["dim"], name)
        with self.assertRaisesRegex(ValueError, "ambiguous dimension"):
            services.snapshot_entry(saved, 180, [1, 49, 1])
        first, second = (self.capture(name + ".json", "--all", "--dim", name, world=w)
                         for name in ("DIM180", "PERSONAL_DIM_180"))
        diff = self.result("diff", "--a", first, "--b", second, "--max-changes", 0, rc=3)
        self.assertIn("dims_mismatch", diff["comparison"]["reasons"])
        corrupted = self.edited(first, lambda d: d["entries"][0].update(dim="DIM_180"))
        self.result("check", "--snapshot", corrupted, "--dim", "DIM180", "--machine", 15410,
                    "--expect-count", 0, rc=3)
        main = self.capture("main.json", "--all", "--dim", 0, world=w)
        self.result("check", "--snapshot", main, "--where", "dim=DIM180", "--expect-count", 0, rc=3)

    def test_world_with_empty_or_unrelated_nbt_is_not_enough(self):
        w = self.fixture([])
        for data in ({"Data": {}}, {"test": 123}):
            (w / "level.dat").write_bytes(gzipped(data))
            result = self.result("check", "--world", w, "--machine", 15410, "--expect-count", 0, rc=3)
            self.assertIn("unverified_world", result["scope"]["reasons"])

    def test_missing_candidate_or_identity_is_not_absence(self):
        original = self.capture("count.json", "--all")
        def remove_one(doc):
            doc["entries"].pop()
            doc["snapshot"]["meta"]["scope"]["count"] -= 1
        for edit in (remove_one, lambda doc: doc["entries"][-1].pop("fields"),
                     lambda doc: doc["entries"][-1]["fields"].pop("mID")):
            damaged = self.edited(original, edit)
            self.result("check", "--snapshot", damaged, "--machine", 40, "--expect-count", 0, rc=3)

    def test_decimal_comparisons_consistent_with_integral_literal_and_import(self):
        world = self.fixture([dict(TILE_ENTITIES[0], customValue=1e23)])
        for term in ("1e23", "100000000000000000000000"):
            self.result("check", "--world", world, "--expect", "extra.customValue=" + term)
        raw = self.capture("native.json", world=world).read_text(encoding="utf8")
        target = self.root / "modified.json"
        self.assertIn('"totalRun": 9256780', raw)
        target.write_text(raw.replace('"totalRun": 9256780', '"totalRun": 1e-400'), encoding="utf8")
        self.error("check", "--snapshot", target, "--expect", "totalRun=0")
        target.write_text(raw.replace('"totalRun": 9256780', '"totalRun": 9007199254740993.0'), encoding="utf8")
        self.result("check", "--snapshot", target, "--expect", "totalRun=9007199254740993")

    def test_plugin_logging_and_invalid_data_are_machine_readable(self):
        p = self.root / "noisy.py"
        code = """from gtnh_save_inspector.extractors.base import Extractor
print("registering plugin")
class Recorder(Extractor):
    name = "Recorder"
    priority = 1
    def matches(self, te):
        print("testing")
        return True
    def extract(self, te):
        RESULT
"""
        args = ["--plugin", p, "scan", "--all", "--world", WORLD, "--json"]
        p.write_text(code.replace("RESULT", "return {'ok': True}"), encoding="utf8")
        out, err = self.invoke(*args)
        self.assertEqual(json.loads(out)["count"], 4)
        self.assertIn("registering plugin", json.loads(err)["text"])
        for invalid in ("return {'tanks': {0: 5, 'total': 5}}", "d = {}; d['loop'] = d; return d"):
            p.write_text(code.replace("RESULT", invalid), encoding="utf8")
            csv = self.root / "invalid.csv"
            error = self.error(*args[:-1], "--csv", csv)
            self.assertEqual(error["reason"], "plugin_error")
            self.assertFalse(csv.exists())

    def test_an_empty_point_does_not_validate_a_misspelled_field(self):
        target = ["--machine", 15410, "--pos", "111,70,110"]
        self.check(*target, "--where", "progress>0", "--expect-count", 0)
        bad = self.check(*target, "--where", "progess>0", "--expect-count", 0, rc=3)
        self.assertIn("progess", bad["scope"]["missing_fields"])
        for mode in ("--fields", "--group-by"):
            self.scan(*target, mode, "progress", "--strict")
            q = self.scan(*target, mode, "progess", "--strict", rc=3)
            self.assertEqual(q["reason"], "missing_fields")
        empty = self.capture("empty.json", *target)
        self.result("check", "--snapshot", empty, "--where", "progess>0", "--expect-count", 0, rc=3)

    def test_plugin_failures_and_source_coverage(self):
        w = self.fixture([{"id": "thermometer", "x": 1, "y": 50, "z": 1, "temperature": 125}])
        p = self.root / "meter.py"
        code = """from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "Meter"
    priority = 1
    def matches(self, te):
        return "temperature" in te
    def extract(self, te):
        return {"reading": te["temperature"]}
"""
        p.write_text(code, encoding="utf8")
        a, b = self.root / "a.json", self.root / "b.json"
        args = ["--plugin", p, "scan", "--world", w, "--all", "--strict"]
        self.result(*args, "--out", a)
        fast = self.result(*args, "--fast", "--out", b)
        self.assertEqual(fast["count"], 1)
        self.assertFalse(fast["snapshot"]["meta"]["scope"]["fast"])
        self.result("diff", "--a", a, "--b", b, "--max-changes", 0)
        disabled = self.result("scan", "--world", w, "--all", "--strict", "--out", b)
        self.assertEqual(disabled["count"], 0)
        diff = self.result("diff", "--a", a, "--b", b, "--max-changes", 0, rc=3)
        self.assertIn("plugins_mismatch", diff["comparison"]["reasons"])
        self.assertFalse(diff["changes"])
        p.write_text(code.replace('te["temperature"]', 'te["undefined"]'), encoding="utf8")
        report = self.root / "error.json"
        with mock.patch.dict(os.environ, GTNH_INSPECTOR_PLUGINS=str(p)):
            result = self.error("check", "--world", w, "--all", "--report", report)
            self.assertEqual(result["reason"], "plugin_error")
            self.assertIn("KeyError", result["error"])
        self.assertEqual(json.loads(report.read_text(encoding="utf8"))["status"], "ERROR")
        self.assertNotIn("Meter", [e["name"] for e in self.result("extractors")["extractors"]])
