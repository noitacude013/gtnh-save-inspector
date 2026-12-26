"""World and position evidence used by unattended CLI checks."""

import json
import os
import struct
import zipfile
from unittest import mock

from gtnh_save_inspector import services
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class WorldEvidenceTest(CommandTest):
    def world(self, name="sample"):
        root = self.root / name
        (root / "region").mkdir(parents=True)
        (root / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Test"}}))
        return root

    def region(self, folder, chunks, *, positions=None, name="region"):
        target = folder / name / "r.0.0.mca"
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(build_region(chunks, positions=positions))
        return target

    def backup(self, world):
        path = self.root / "world.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for file in world.rglob("*"):
                if file.is_file():
                    archive.write(file, "Test/" + file.relative_to(world).as_posix())
        return path

    def test_partial_positive_view_cannot_certify_count_or_zero_changes(self):
        world = self.world()
        first = TILE_ENTITIES[0]
        self.region(world, {0: [first], 1: [dict(first, mProgresstime=1)]})
        for source in (world, self.backup(world)):
            args = ("--world", source, "--profile", "2.8.4", "--pos", "1,49,1", "--machine", 15410)
            view = self.result("scan", *args)
            self.assertEqual((view["status"], view["count"]), ("PARTIAL", 1))
            scope = view["snapshot"]["meta"]["scope"]
            self.assertIn("unverified_chunks", scope["reasons"])
            # A v1.3.1 caller could obtain the same view marked complete.
            scope.update(status="complete", reasons=[])
            path = self.root / "positive.json"
            path.write_text(json.dumps(view), encoding="utf8")
            for flags in [("--expect-count", "1"), ("--expect", "progress>1000")]:
                result = self.result("check", "--snapshot", path, *flags, rc=3)
                self.assertEqual(result["reason"], "unverified_chunks")
            comparison = self.result("diff", "--a", path, "--b", path, "--max-changes", 0, rc=3)
            self.assertIn("unverified_chunks", comparison["comparison"]["reasons"])
            self.result("check", *args, "--expect-count", 1, rc=3)

    def test_fast_match_does_not_hide_unreadable_chunk(self):
        world = self.world()
        region = self.region(world, {0: [TILE_ENTITIES[0]], 1: []})
        payload = bytearray(region.read_bytes())
        start = int.from_bytes(payload[4:7], "big") * 4096
        payload[start:start+8] = struct.pack(">I", 4) + bytes([3, 10, 0, 0])
        region.write_bytes(payload)
        for source in (world, self.backup(world)):
            args = ("--world", source, "--fast", "--machine", "15410")
            view = self.result("scan", *args)
            self.assertEqual((view["count"], view["status"], view["reason"]),
                             (1, "PARTIAL", "unverified_chunks"))
            scope = view["snapshot"]["meta"]["scope"]
            self.assertEqual(scope["stats"]["chunks_skipped"], 1)
            scope.update(status="complete", reasons=[])
            path = self.root / "scan.json"
            path.write_text(json.dumps(view), encoding="utf8")
            self.result("check", "--snapshot", path, "--expect-count", 1, rc=3)
            self.assertEqual(self.result("check", *args, "--expect-count", 1, rc=3)["reason"],
                             "parse_errors")
        # A fast scan which did not skip any data can still be complete.
        self.region(world, {0: [TILE_ENTITIES[0]]})
        self.assertEqual(self.result("scan", "--world", world, "--fast")["status"], "PASS")

    def test_strict_point_checks_other_slots_and_physical_headers(self):
        for label, other, positions, reason in (
                ("dup", {1: [TILE_ENTITIES[0]]}, None, "duplicate_positions"),
                ("slot", {}, {0: (1, 0)}, "parse_errors")):
            world = self.world(label)
            self.region(world, {0: [TILE_ENTITIES[0]], **other}, positions=positions)
            for source in (world, self.backup(world)):
                for cmd in ("dump", "show"):
                    args = (cmd, "--world", source, "--pos", "1,49,1", "--profile", "2.8.4")
                    self.result(*args)
                    self.assertEqual(self.error(*args, "--strict", rc=3)["reason"], reason)
                with self.assertRaises(ValueError):
                    services.entry_detail(str(source), "0", (1, 49, 1), strict=True)
            if label == "dup":
                local = services.entry_detail(str(world), "0", (1, 49, 1), strict=True, local_preview=True)
                self.assertEqual(local["position_scope"], "chunk")
            else:
                with self.assertRaises(ValueError):
                    services.entry_detail(str(world), "0", (1, 49, 1), strict=True, local_preview=True)

    def test_dimension_spellings_cannot_inflate_count_or_votes(self):
        world = self.world()
        self.region(world / "DIM1", {0: [TILE_ENTITIES[0]]})
        aliases = ("--dim", "DIM1", "--dim", "dim1", "--dim", 1)
        result = self.result("check", "--world", world, *aliases, "--expect-count", 2, rc=1)
        self.assertEqual(result["observations"]["count"], 1)
        self.assertEqual(result["scope"]["dims"], ["DIM1"])
        target = dict(id="BaseMetaTileEntity", mID=790, x=0, y=64, z=0)
        self.region(world, {0: [target]})
        self.region(world / "DIM1", {0: [dict(target, mID=15311, x=1, wirelessModeEnabled=1)]})
        args = ("--world", world, "--dim", 0, *aliases)
        self.assertEqual(self.error("show", *args, "--pos", "0,64,0", "--strict", rc=3)["reason"],
                         "ambiguous_profile")
        self.result("check", *args, "--machine", 790, "--expect-count", 1, rc=3)

    def test_strict_show_collects_profile_votes_in_the_same_pass(self):
        world = self.world()
        target = dict(id="BaseMetaTileEntity", mID=790, x=0, y=64, z=0)
        voter = dict(target, mID=15311, wirelessModeEnabled=1)
        self.region(world, {0: [target], 1: [dict(voter, x=x) for x in (16, 17)]})
        original = services.WorldSource.open_region
        reads = []

        def count_read(source, path):
            reads.append(path)
            return original(source, path)

        for source in (world, self.backup(world)):
            reads.clear()
            with mock.patch.object(services.WorldSource, "open_region", count_read):
                result = self.result("show", "--world", source, "--strict", "--pos", "0,64,0")
            self.assertEqual(result["machine"], "MTEIndustrialCentrifuge")
            self.assertEqual(len(reads), 1)

    def test_vote_deduplication_uses_snapshot_coordinate_equivalence(self):
        world = self.world()
        target = dict(id="BaseMetaTileEntity", mID=790, x=0, y=64, z=0)
        voter = dict(target, mID=15311, wirelessModeEnabled=1)
        self.region(world, {0: [target] + [dict(voter, x=x) for x in (1, 1.0, 2)]})
        args = ("--world", world, "--pos", "0,64,0")
        self.assertEqual(self.error("show", *args, "--strict", rc=3)["reason"], "ambiguous_profile")
        self.result("check", *args, "--machine", 790, "--expect-count", 1, rc=3)
        self.region(world, {0: [target, dict(voter, x=1), dict(voter, x=2)]})
        self.result("check", *args, "--machine", 790, "--expect-count", 1)

    def test_physical_alias_replays_without_access_to_the_original_filesystem(self):
        world = self.world()
        dim = "PERSONAL_DIM_180"
        self.region(world / dim, {0: [TILE_ENTITIES[0]]})
        saved = self.root / "captured.json"
        # Simulate an NTFS short name on hosts without 8.3 aliases.
        with mock.patch("gtnh_save_inspector.core.world.DirectoryWorld.physical_dimension",
                        side_effect=lambda name: dim if name == "PERSON~1" else name):
            scan = self.result("scan", "--world", world, "--dim", "PERSON~1", "--dim", dim,
                               "--out", saved, "--strict")
        self.assertEqual(scan["count"], 1)
        for name in ("PERSON~1", "person~1", dim, "180"):
            self.result("check", "--snapshot", saved, "--dim", name, "--expect-count", 1)
        self.result("check", "--snapshot", saved, "--dim", "PERSON~2", "--expect-count", 0, rc=3)
        data = json.loads(saved.read_text(encoding="utf8"))
        for invalid in ({"0": dim}, {"PERSON~1": "overworld"}, {dim: dim}, []):
            data["snapshot"]["meta"]["scope"]["dimension_inputs"] = invalid
            saved.write_text(json.dumps(data), encoding="utf8")
            self.result("check", "--snapshot", saved, "--expect-count", 1, rc=3)

    def test_region_directories_are_case_insensitive_but_duplicates_are_ambiguous(self):
        world = self.world()
        self.region(world, {0: []})
        self.region(world / "DIM1", {0: [TILE_ENTITIES[0]]}, name="ReGion")
        archive = self.backup(world)
        for source in (world, archive):
            args = ("--world", source, "--machine", 15410)
            self.result("check", *args, "--expect-count", 0, rc=1)
            self.result("check", *args, "--dim", 1, "--expect-count", 1)
            self.result("dump", "--world", source, "--dim", 1, "--pos", "1,49,1", "--strict")
        with zipfile.ZipFile(archive, "a") as file:
            file.writestr("Test/DIM1/region/r.0.0.mca", build_region({0: []}))
        self.assertIn("multiple region directories", self.error(
            "check", "--world", archive, "--expect-count", 0)["error"])

    def test_tilde_refers_to_same_world_for_direct_and_configured_use(self):
        home, literal = self.world("home/x"), self.world("~/x")
        self.region(home, {0: [TILE_ENTITIES[0]]})
        self.region(literal, {0: []})
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        with mock.patch.dict(os.environ, USERPROFILE=str(home.parent), HOME=str(home.parent)):
            self.result("config", "set", "world", "~/x")
            for flags in ((), ("--world", "~/x")):
                result = self.result("check", *flags, "--machine", 15410, "--expect-count", 1)
                self.assertEqual(result["source"], str(home))
            self.result("dump", "--world", "~/x", "--pos", "1,49,1", "--strict")
            self.result("check", "--world", str(literal), "--machine", 15410, "--expect-count", 0)
