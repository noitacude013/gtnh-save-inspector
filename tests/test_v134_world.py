"""Proof of dimensional coverage and point uniqueness in saves and backups."""

import json
import zipfile

from gtnh_save_inspector import services
from gtnh_save_inspector.core.world import WorldError, open_world
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class DimensionEvidenceTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "sample"
        self.target = TILE_ENTITIES[0]
        self.header = gzipped({"Data": {"LevelName": "Dimensions", "RandomSeed": 25}})
        self.region("", [])
        (self.world / "level.dat").write_bytes(self.header)

    def region(self, dim, entities):
        path = self.world / dim / "region" / "r.0.0.mca"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(build_region({0: entities}))

    def sources(self):
        path = self.root / "backup.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for file in self.world.rglob("*"):
                if file.is_file():
                    archive.write(file, "World/" + file.relative_to(self.world).as_posix())
        return self.world, path

    def test_h11_child_overworld_does_not_hide_behind_the_root_label(self):
        empty = self.root / "empty.json"
        self.result("scan", "--world", self.world, "--strict", "--out", empty)
        self.region("overworld", [self.target])
        files = []
        for source in self.sources():
            args = ("--world", source)
            self.result("check", *args, "--expect-count", 0, rc=1)
            self.result("check", *args, "--expect-count", 1)
            self.result("check", *args, "--dim", 0, "--expect-count", 0)
            self.result("check", *args, "--dim", "./overworld", "--expect-count", 1)
            row = self.result("show", *args, "--pos", "1,49,1", "--strict")
            self.assertEqual(row["dim"], "./overworld")
            path = self.root / (source.name + ".json")
            files.append(path)
            snapshot = self.result("scan", *args, "--strict", "--out", path)
            self.assertEqual(snapshot["entries"][0]["dim"], "./overworld")
            self.result("check", "--snapshot", path, "--dim", "./overworld", "--expect-count", 1)
            self.result("diff", "--a", empty, "--b", path, "--strict", "--max-changes", 0, rc=3)
        self.result("diff", "--a", files[0], "--b", files[1], "--strict", "--max-changes", 0)

    def test_h11_same_position_in_root_and_child_is_not_a_duplicate(self):
        self.region("", [self.target])
        self.region("overworld", [self.target])
        for source in self.sources():
            self.result("check", "--world", source, "--expect-count", 2)
            verdict = self.error("dump", "--world", source, "--pos", "1,49,1", "--strict", rc=3)
            self.assertEqual(verdict["reason"], "ambiguous_position")
        (self.world / "overworld" / "level.dat").write_bytes(self.header)
        for source in self.sources():
            self.result("check", "--world", source, "--expect-count", 1)
            self.result("check", "--world", source, "--dim", "./overworld", "--expect-count", 0, rc=3)

    def test_h11_old_empty_all_dimension_census_cannot_certify_coverage(self):
        for dims in ((), ("--dim", "0")):
            data = self.result("scan", "--world", self.world, *dims, "--strict")
            self.assertEqual(data["count"], 0)
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.3"
            path = self.root / "old.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            code = 0 if dims else 3
            check = self.result("check", "--snapshot", path, "--expect-count", 0, rc=code)
            if not dims:
                self.assertIn("legacy_dimensions_unverified", check["scope"]["reasons"])
            self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0, rc=code)

    def test_h11_unrelated_tiles_cannot_prove_an_empty_legacy_machine_scan(self):
        self.region("", [dict(self.target, mID=91)])
        data = self.result("scan", "--world", self.world, "--strict")
        scope = data["snapshot"]["meta"]["scope"]
        self.assertEqual((data["count"], scope["stats"]["tile_entities"]), (0, 1))
        data["tool_version"] = scope["tool_version"] = "1.3.3"
        path = self.root / "old-unrelated.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        check = self.result("check", "--snapshot", path, "--expect-count", 0, rc=3)
        self.assertIn("legacy_dimensions_unverified", check["scope"]["reasons"])
        self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0, rc=3)

    def test_h12_incomplete_coordinates_are_not_proof_of_a_unique_match(self):
        for missing in "xyz":
            partial = {k: v for k, v in self.target.items() if k != missing}
            self.region("", [self.target, partial])
            for source in self.sources():
                with self.subTest(source=source, missing=missing):
                    args = ("--world", source, "--dim", 0, "--pos", "1,49,1")
                    self.result("show", *args)
                    for cmd in ("show", "dump"):
                        self.assertEqual(self.error(cmd, *args, "--strict", rc=3)["reason"],
                                         "invalid_positions")
                    for preview in (False, True):
                        with self.assertRaisesRegex(WorldError, "incomplete coordinates"):
                            services.entry_detail(str(source), "0", [1, 49, 1],
                                                  strict=True, local_preview=preview)
                    result = self.result("check", "--world", source, "--dim", 0, "--box",
                                         "0,0,0,15,255,15", "--expect-count", 1, rc=3)
                    self.assertIn("invalid_positions", result["scope"]["reasons"])

    def test_h12_only_candidates_that_could_match_block_a_strict_lookup(self):
        partial = dict(self.target, x="unknown")
        self.region("", [partial])
        self.assertEqual(self.error("show", "--world", self.world, "--pos", "1,49,1",
                                    "--strict", rc=3)["reason"], "invalid_positions")
        self.region("", [dict(partial, y=50), self.target, dict(partial, z=2)])
        for source in self.sources():
            for cmd in ("show", "dump"):
                self.result(cmd, "--world", source, "--pos", "1,49,1", "--strict")

    def test_h12_chunk_preview_rejects_misplacement_and_non_integer_headers(self):
        path = self.world / "region" / "r.0.0.mca"
        for data in (build_region({0: [self.target, dict(self.target, x=17)]}),
                     build_region({0: [self.target]}, positions={0: (0.0, 0)})):
            path.write_bytes(data)
            for source in self.sources():
                error = self.error("show", "--world", source, "--pos", "1,49,1", "--strict", rc=3)
                self.assertEqual(error["reason"], "parse_errors")
                for preview in (True, False):
                    with self.assertRaises(WorldError):
                        services.entry_detail(str(source), "0", [1, 49, 1],
                                              strict=True, local_preview=preview)

    def test_x04_nested_dimensions_resolve_to_the_same_case_in_both_sources(self):
        self.region("Mods/DIM1", [self.target])
        paths = []
        for source in self.sources():
            self.result("check", "--world", source, "--expect-count", 0)
            args = ("--world", source, "--dim", "mods/dim1")
            path = self.root / (source.name + ".json")
            paths.append(path)
            scan = self.result("scan", *args, "--dim", "Mods/DIM1", "--strict", "--out", path)
            self.assertEqual([e["dim"] for e in scan["entries"]], ["Mods/DIM1"])
            for label in ("mods/dim1", "Mods/DIM1", "MODS/Dim1"):
                for origin in (("--world", source), ("--snapshot", path)):
                    self.result("check", *origin, "--dim", label, "--expect-count", 1)
            self.result("dump", *args, "--pos", "1,49,1", "--strict")
        self.result("diff", "--a", paths[0], "--b", paths[1], "--strict", "--max-changes", 0)
        (self.world / "Mods" / "level.dat").write_bytes(self.header)
        for source in self.sources():
            self.result("check", "--world", source, "--dim", "mods/dim1", "--expect-count", 1, rc=3)

    def test_x04_nested_case_collisions_require_exact_spelling(self):
        self.region("Mods/DIM1", [self.target])
        archive = self.sources()[1]
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("World/Mods/dim1/region/r.0.0.mca", build_region({0: []}))
        world = open_world(str(archive))
        with self.assertRaisesRegex(WorldError, "ambiguous dimension"):
            world.physical_dimension("mods/Dim1")
        with self.assertRaisesRegex(ValueError, "ambiguous dimension"):
            services.entry_detail(str(archive), "mods/Dim1", [1, 49, 1], strict=True, local_preview=True)
        result = self.result("check", "--world", archive, "--dim", "mods/Dim1", "--expect-count", 1, rc=3)
        self.assertIn("ambiguous_dims", result["scope"]["reasons"])
        self.assertEqual(self.error("show", "--world", archive, "--dim", "mods/Dim1",
                                    "--pos", "1,49,1", "--strict", rc=3)["reason"], "ambiguous_dims")
        snapshots = []
        for label, count in (("Mods/DIM1", 1), ("Mods/dim1", 0)):
            self.result("check", "--world", archive, "--dim", label, "--expect-count", count)
            path = self.root / f"capture-{count}.json"
            snapshots.append(path)
            self.result("scan", "--world", archive, "--dim", label, "--strict", "--out", path)
            self.result("check", "--snapshot", path, "--dim", label, "--expect-count", count)
            other = "Mods/dim1" if count else "Mods/DIM1"
            for name in (other, "mods/Dim1"):
                self.result("check", "--snapshot", path, "--dim", name, "--expect-count", count, rc=3)
        self.result("diff", "--a", snapshots[0], "--b", snapshots[1], "--strict", "--max-changes", 0, rc=3)
        both = self.root / "both.json"
        self.result("scan", "--world", archive, "--dim", "Mods/DIM1", "--dim", "Mods/dim1",
                    "--strict", "--out", both)
        self.result("check", "--snapshot", both, "--dim", "Mods/dim1", "--expect-count", 0)
        self.result("check", "--snapshot", both, "--dim", "Mods/dim1", "--expect-count", 1, rc=1)

    def test_x04_legacy_nested_capture_can_only_prove_the_original_spelling(self):
        self.region("Mods/DIM1", [self.target])
        path = self.root / "old-nested.json"
        for source in self.sources():
            data = self.result("scan", "--world", source, "--dim", "Mods/DIM1", "--strict")
            scope = data["snapshot"]["meta"]["scope"]
            data["tool_version"] = scope["tool_version"] = "1.3.3"
            scope["dimension_aliases"] = []
            path.write_text(json.dumps(data), encoding="utf-8")
            self.result("check", "--snapshot", path, "--dim", "Mods/DIM1", "--expect-count", 1)
            result = self.result("check", "--snapshot", path, "--dim", "Mods/dim1", "--expect-count", 1, rc=3)
            self.assertIn("legacy_dimensions_unverified", result["scope"]["reasons"])

    def test_x04_unicode_casefold_preserves_both_physical_names(self):
        archive = self.sources()[1]
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("World/Mods/Straße/region/r.0.0.mca", build_region({0: []}))
            file.writestr("World/Mods/STRASSE/region/r.0.0.mca", build_region({0: [self.target]}))
        path = self.root / "unicode.json"
        self.result("scan", "--world", archive, "--dim", "Mods/Straße", "--out", path, "--strict")
        self.result("check", "--snapshot", path, "--dim", "Mods/Straße", "--expect-count", 0)
        self.result("check", "--snapshot", path, "--dim", "Mods/STRASSE", "--expect-count", 0, rc=3)
        self.result("check", "--world", archive, "--dim", "Mods/STRASSE", "--expect-count", 1)
        self.result("check", "--world", archive, "--dim", "Mods/strasse", "--expect-count", 1, rc=3)

    def test_x04_child_save_with_internal_region_collisions_does_not_pollute_parent(self):
        self.region("Mods/DIM1", [self.target])
        (self.world / "Mods" / "LEVEL.DAT").write_bytes(self.header)
        archive = self.sources()[1]
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("World/Mods/DIM1/REGION/r.0.0.mca", build_region({0: [self.target]}))
        for source in (self.world, archive):
            self.result("check", "--world", source, "--expect-count", 0)
            self.result("check", "--world", source, "--dim", "mods/dim1", "--expect-count", 0, rc=3)
            self.error("show", "--world", source, "--dim", "Mods/DIM1", "--strict",
                       "--pos", "1,49,1", rc=3)
            self.assertIsNone(services.entry_detail(
                str(source), "mods/dim1", [1, 49, 1], strict=True, local_preview=True))

    def test_h11_zip_conflicting_world_root_case_cannot_hide_a_region(self):
        archive = self.sources()[1]
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("world/overworld/region/r.0.0.mca", build_region({0: [self.target]}))
        self.assertIn("ambiguous spelling", self.error(
            "check", "--world", archive, "--expect-count", 0)["error"])

    def test_x04_noncanonical_child_headers_cannot_expose_child_regions(self):
        self.region("Mods/DIM1", [self.target])
        for header in ("World/Mods/./level.dat", "World/Mods//LEVEL.DAT"):
            archive = self.sources()[1]
            with zipfile.ZipFile(archive, "a") as file:
                file.writestr(header, self.header)
            self.assertIn("ambiguous level.dat", self.error(
                "check", "--world", archive, "--dim", "Mods/DIM1", "--expect-count", 1)["error"])

    def test_h11_zip_literal_dot_path_cannot_hide_behind_physical_child_label(self):
        archive = self.sources()[1]
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("World/./overworld/region/r.0.0.mca", build_region({0: [self.target]}))
        self.assertIn("ambiguous region path", self.error(
            "check", "--world", archive, "--expect-count", 0)["error"])
