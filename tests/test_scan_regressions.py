"""Acceptance regressions for capped scans, identity, profile selection and snapshots."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from gtnh_save_inspector import services
from gtnh_save_inspector.cli.main import main
from gtnh_save_inspector.core.region import RegionError
from gtnh_save_inspector.core.snapshot import collect, load
from gtnh_save_inspector.core.world import open_world
from gtnh_save_inspector.extractors import find_extractor
from gtnh_save_inspector.extractors.schema import is_multiblock
from gtnh_save_inspector.gui.server import ApiError, GuiServer
from gtnh_save_inspector.live.convert import agent_filter, machine_to_entry
from gtnh_save_inspector.machines import profile_for_pack, set_active_profile, set_global_profile
from tests._build import Raw, gzipped
from tests.test_region import build_region


def gt(mid, **kwargs):
    return dict(id="BaseMetaTileEntity", mID=mid, **kwargs)


class ScanRegressionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.world = self.root / "world"
        self.world.mkdir()
        self.path = str(self.world)
        self.level()
        config = mock.patch.dict(os.environ, {"GTNH_INSPECTOR_CONFIG": str(self.root / "cfg.json")})
        config.start()
        self.addCleanup(config.stop)
        set_active_profile(None)
        set_global_profile(None)
        self.addCleanup(set_active_profile, None)
        self.addCleanup(set_global_profile, None)

    def level(self, *versions):
        level = {"Data": {"LevelName": "Example"}}
        if versions:
            level["FML"] = {"ModList": (10, [
                {"ModId": name, "ModVersion": version}
                for name, version in zip(("gregtech_nh", "gregtech"), versions)
            ])}
        (self.world / "level.dat").write_bytes(gzipped(level))

    def region(self, tiles, dim="", rx=0):
        path = self.world / dim / "region"
        path.mkdir(parents=True, exist_ok=True)
        entries = [dict(x=rx * 512 + i, y=64, z=0, **tile) for i, tile in enumerate(tiles)]
        file = path / ("r.%d.0.mca" % rx)
        file.write_bytes(build_region({0: entries}))
        return file

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = main(list(args) + ["--world", self.path, "--json"])
        self.assertEqual(code, 0, stderr.getvalue())
        return json.loads(stdout.getvalue()), stderr.getvalue()

    def test_explicit_foreign_host_never_wins_by_suffix_prefix_or_progress(self):
        progress = {"mProgresstime": 4, "mMaxProgresstime": 8}
        foreign = [
            {"id": "other:BaseMetaTileEntity", "fluid": {}},
            {"id": "other:BaseMetaPipeEntity", "mID": 15410},
            {"id": "gt_othermod", "mID": 15410},
            {"id": "gt.blockmachines.foreign", "mID": 15410},
            {"id": "notgregtech:machine", **progress},
            {"id": "other:chest", "mID": 15410, **progress},
            {"id": "BaseMetaTileEntity", "fluid": {}},
            {"mProgresstime": "invalid", "mMaxProgresstime": 8},
            {"mMainFacing": 1, **progress},
        ]
        for te in foreign:
            self.assertIsNone(find_extractor(te), te)
            self.assertFalse(is_multiblock(te), te)
        self.region(foreign)
        self.region([progress], rx=1)
        for fast in (True, False):
            entries = services.scan(self.path, include_fallback=True, fast=fast)["entries"]
            self.assertEqual([e["machine"] for e in entries], ["GTMultiblock"])
            self.assertEqual(entries[0]["fields"]["progress"], 4)

    def test_limit_does_not_read_subsequent_corrupt_region(self):
        self.region([gt(790)])
        self.region([], rx=1).write_bytes(b"bad")
        for jobs in (1, 4):
            for option in ("top", "limit"):
                progress = []
                data = services.scan(self.path, jobs=jobs, with_stats=True, fast=True,
                                     progress=lambda ratio, *_: progress.append(ratio),
                                     **{option: 1})
                self.assertEqual(len(data["entries"]), 1)
                self.assertEqual(data["stats"]["regions"], 1)
                self.assertEqual(progress[-1], 1.0)
            for top, limit in ((1, 2), (2, 1)):
                data = services.scan(self.path, jobs=jobs, top=top, limit=limit)
                self.assertEqual(len(data["entries"]), 1)
            with self.assertRaises(RegionError):
                services.scan(self.path, jobs=jobs, limit=1, mte="MTEEyeOfHarmony")
            with self.assertRaises(RegionError):
                services.scan(self.path, jobs=jobs, top=1, sort="mID")
        self.assertEqual(len(collect(open_world(self.path), ["overworld"], find_extractor,
                                     limit=1).entries), 1)
        self.assertEqual(self.cli("scan", "--limit", "1")[0]["entries"][0]["fields"]["mID"], 790)

    def test_capped_scan_does_not_list_an_unneeded_dimension(self):
        self.region([gt(790)])
        self.region([gt(15410)], dim="DIM-1")
        world = open_world(self.path)
        with mock.patch.object(world, "region_entries", wraps=world.region_entries) as opened:
            entries = collect(world, ["overworld", "DIM-1"], find_extractor, limit=1).entries
        self.assertEqual(len(entries), 1)
        opened.assert_called_once_with("overworld")

    def test_non_gt_detail_does_not_search_the_world_for_profile_evidence(self):
        self.region([{"id": "other:Chest", "mID": 15410}])
        with mock.patch.object(services, "infer_scan_profile", side_effect=AssertionError):
            detail = services.entry_detail(self.path, "0", [0, 64, 0])
        self.assertEqual(detail["machine"], "unknown")

    def test_scan_uses_header_in_directory_and_zip_and_respects_pinning(self):
        self.level("5.09.51.482", "MC1710")
        self.region([gt(790)])
        backup = self.root / "world.zip"
        with zipfile.ZipFile(backup, "w") as archive:
            for path in self.world.rglob("*"):
                if path.is_file():
                    archive.write(path, "example/" + path.relative_to(self.world).as_posix())
        for path in (self.path, str(backup)):
            data = services.scan(path, limit=1, fast=True)
            self.assertEqual((data["profile"], data["profile_source"]), ("2.8.4", "detected"))
            self.assertEqual(data["profile_votes"], {})
            self.assertEqual(data["entries"][0]["machine"], "MTEIndustrialCentrifuge")
            detail = services.entry_detail(path, "0", (0, 64, 0))
            self.assertEqual(detail["fields"], data["entries"][0]["fields"])
        set_active_profile(profile_for_pack("2.9.0"))
        data = services.scan(self.path)
        self.assertEqual(data["profile_source"], "pinned")
        self.assertEqual(data["entries"][0]["machine"], "MTEIndustrialCentrifugeLegacy")

    def test_conflicting_mod_versions_do_not_make_a_silent_choice(self):
        self.level("5.09.51.482", "5.09.54.265")
        self.region([gt(790)])
        self.assertEqual(services.scan(self.path)["profile_source"], "auto")
        self.level("5.09.54.265")
        self.assertEqual(services.scan(self.path)["profile"], "2.9.0")

    def test_zip_member_order_does_not_change_votes_limits_or_explicit_dimensions(self):
        top = self.region([gt(790)])
        old = self.region([gt(15311, wirelessModeEnabled=1)] * 2, dim="DIM-1")
        new = self.region([gt(15311, pendingPacket=1)] * 2, dim="DIM1")
        archive = self.root / "reverse.zip"
        with zipfile.ZipFile(archive, "w") as backup:
            for f in (new, old, top, self.world / "level.dat"):
                backup.write(f, "save/" + f.relative_to(self.world).as_posix())
        for opts in ({}, {"limit": 2}, {"dims": ["1", "-1", "0"]}):
            with self.subTest(opts=opts):
                folder = services.scan(self.path, fast=True, **opts)
                zipped = services.scan(str(archive), fast=True, **opts)
                for field in ("dims", "profile", "profile_votes", "ambiguous", "entries"):
                    self.assertEqual(zipped[field], folder[field], field)
                if not opts:
                    self.assertEqual(folder["profile"], "2.8.4")
                if "dims" in opts:
                    self.assertEqual(folder["profile"], "2.9.0")

    def test_updated_zip_member_counts_once_and_folder_discovery_matches_disk(self):
        archive = self.root / "updated.zip"
        target = "Example/region/r.0.0.mca"
        with zipfile.ZipFile(archive, "w") as backup:
            backup.write(self.world / "level.dat", "Example/level.dat")
            backup.write(self.region([gt(790)]), target)
            with self.assertWarnsRegex(UserWarning, "Duplicate name"):
                backup.write(self.region([gt(15410)]), target)
            backup.write(self.region([gt(15311)], dim="old/backup"),
                         "Example/old/backup/region/r.0.0.mca")
            (self.world / "DIM1" / "region").mkdir(parents=True)
            backup.writestr("Example/DIM1/region/", b"")

        for src in (self.path, str(archive)):
            with self.subTest(src=src):
                result = services.scan(src, with_stats=True)
                self.assertEqual(result["dims"], ["overworld", "DIM1"])
                self.assertEqual(result["stats"]["regions"], 1)
                self.assertEqual([e["fields"]["mID"] for e in result["entries"]], [15410])
                detail = services.entry_detail(src, "overworld", (0, 64, 0))
                self.assertEqual(detail["fields"], result["entries"][0]["fields"])
                explicit = services.scan(src, dims=["old/backup"], include_fallback=True)
                self.assertEqual([e["fields"]["mID"] for e in explicit["entries"]], [15311])

    def test_child_saves_are_excluded_from_scans_and_details(self):
        self.region([gt(790)], dim="DIM-1")
        self.region([gt(15410)], dim="unrelated")
        self.region([gt(15311)], dim="unrelated/DIM-1")
        (self.world / "unrelated" / "level.dat").write_bytes(gzipped({"Data": {}}))
        for prefix in ("", "saves/Example/"):
            archive = self.root / ("wrapped.zip" if prefix else "flat.zip")
            with zipfile.ZipFile(archive, "w") as backup:
                for f in self.world.rglob("*"):
                    if f.is_file():
                        backup.write(f, prefix + f.relative_to(self.world).as_posix())
            for src in (self.path, str(archive)):
                with self.subTest(src=src):
                    result = services.scan(src)
                    self.assertEqual(result["dims"], ["DIM-1"])
                    self.assertEqual([e["fields"]["mID"] for e in result["entries"]], [790])
                    for dim in ("unrelated", "unrelated/DIM-1"):
                        self.assertEqual(services.scan(src, dims=[dim])["entries"], [])
                        self.assertIsNone(services.entry_detail(src, dim, (0, 64, 0)))

    def test_cross_dimension_evidence_rechecks_earlier_filter_misses(self):
        self.region([gt(790), {"mProgresstime": 1, "mMaxProgresstime": 2}])
        self.region([gt(15311, wirelessModeEnabled=1)] * 2, dim="DIM-1")
        for jobs in (1, 4):
            result = services.scan(self.path, jobs=jobs, with_stats=True)
            self.assertEqual(result["profile"], "2.8.4")
            self.assertEqual(result["profile_votes"], {"2.8.4": 2})
            self.assertEqual(result["ambiguous"], 1)
            self.assertEqual(result["stats"]["regions"], 2)
            self.assertEqual([entry["machine"] for entry in result["entries"]],
                             ["MTEIndustrialCentrifuge", "GTMultiblock",
                              "MTEQuantumComputer", "MTEQuantumComputer"])
            matches = services.scan(self.path, mte="MTEIndustrialCentrifuge", jobs=jobs, limit=1)
            self.assertEqual(matches["entries"], result["entries"][:1])
        detail = services.entry_detail(self.path, "overworld", [0, 64, 0])
        self.assertEqual(detail["machine"], "MTEIndustrialCentrifuge")
        self.assertEqual(self.cli("show", "--pos", "0,64,0")[0]["machine"], detail["machine"])

    def test_spilled_profile_evidence_replays_without_reopening_regions(self):
        self.region([gt(790, data=Raw(7, b"a" * 8192)), {"mProgresstime": 1, "mMaxProgresstime": 2}])
        self.region([gt(15311, wirelessModeEnabled=1)] * 2, dim="DIM-1")
        with mock.patch("gtnh_save_inspector.core.snapshot._PROFILE_BUFFER_BYTES", 1):
            result = services.scan(self.path, with_stats=True)
        self.assertEqual(result["stats"]["regions"], 2)
        self.assertEqual(result["profile"], "2.8.4")
        self.assertEqual(result["entries"][1]["machine"], "GTMultiblock")
        set_active_profile(profile_for_pack("2.8.4"))
        self.assertEqual(result["entries"], services.scan(self.path)["entries"])

    def test_live_pipe_instantiating_its_gt_parent_keeps_registered_identity(self):
        profile = profile_for_pack("2.9.0")
        set_active_profile(profile)
        ids = set(agent_filter("GTPPMTECable", profile).split(","))
        for mid in range(30645, 30657):
            definition = profile.machine_for_id(mid)
            sample = {"fullClass": "gregtech.api.metatileentity.implementations.MTECable",
                      "mID": mid, "fields": {}}
            entry = machine_to_entry(sample)
            self.assertEqual(entry["machine"], definition.label)
            self.assertEqual(entry["fields"]["machineIds"], [mid])
            self.assertIn("#%d" % mid, ids)

    def test_factory_filters_distinguish_class_and_tier(self):
        for pack in ("2.8.4", "2.9.0"):
            profile = profile_for_pack(pack)
            hull = profile.machine_for_id(17)
            self.assertEqual(agent_filter("MTEBasicHull", profile), "=" + hull.class_name)
            self.assertEqual(agent_filter("HULL_ZPM", profile), "#17")
            self.assertEqual(agent_filter(hull.display, profile), "#17")

    def test_cli_show_negative_x(self):
        self.level("5.09.51.482")
        self.region([gt(790)], rx=-1)
        result, _ = self.cli("show", "--pos", "-512,64,0")
        self.assertEqual(result["machine"], "MTEIndustrialCentrifuge")

    def test_gui_detail_explicit_profile_and_unknown_profile(self):
        self.region([gt(790)])
        server = GuiServer(workspace=str(self.root / "workspace"))
        self.addCleanup(server.stop)
        query = {"world": [self.path], "pos": ["0,64,0"], "profile": ["2.8.4"]}
        code, result = server.handle_api("GET", "/api/entry", query, None)
        self.assertEqual(code, 200)
        self.assertEqual(result["machine"], "MTEIndustrialCentrifuge")
        query["profile"] = ["unknown"]
        with self.assertRaises(ApiError):
            server.handle_api("GET", "/api/entry", query, None)

    def test_gui_detail_keeps_unresolved_limited_scan_choice(self):
        self.region([gt(790)] + [gt(15311, wirelessModeEnabled=1)] * 2)
        limited = services.scan(self.path, limit=1)
        self.assertIsNone(limited["profile"])
        self.assertEqual(services.scan(self.path)["profile"], "2.8.4")
        server = GuiServer(workspace=str(self.root / "workspace"))
        self.addCleanup(server.stop)
        set_global_profile(profile_for_pack("2.8.4"))
        query = {"world": [self.path], "pos": ["0,64,0"], "profile": ["unresolved"]}
        with mock.patch.object(services, "infer_scan_profile", side_effect=AssertionError):
            code, detail = server.handle_api("GET", "/api/entry", query, None)
        self.assertEqual(code, 200)
        self.assertEqual(detail["machine"], limited["entries"][0]["machine"])
        self.assertEqual(detail["fields"], limited["entries"][0]["fields"])

    def test_user_metadata_collisions_survive_cli_and_api(self):
        self.region([gt(790)])
        target = str(self.root / "scan.json")
        tags = {"profile": "custom", "dims": "mydims", "user": "myname", "pack": "example"}
        args = [value for k, v in tags.items() for value in ("--meta", k + "=" + v)]
        data, warnings = self.cli("scan", "--profile", "2.8.4", "--out", target, *args)
        meta = load(target)["snapshot"]["meta"]
        self.assertEqual(data["snapshot"]["meta"], meta)
        self.assertIn("snapshot.meta.user", warnings)
        self.assertEqual(meta["profile"], "2.8.4")
        self.assertEqual(meta["dims"], ["overworld"])
        self.assertEqual(meta["pack"], "example")
        self.assertEqual(meta["user"], {"profile": "custom", "dims": "mydims", "user": "myname"})
        self.assertEqual(services.capture_snapshot(self.path, meta=tags).meta, meta)
        self.assertEqual(tags["profile"], "custom")

    def test_invalid_or_conflicting_metadata_fails_before_scanning(self):
        for tags in (["missing"], [" =x"], ["pack=old", "pack=new"]):
            args = [v for tag in tags for v in ("--meta", tag)]
            with self.subTest(tags=tags), mock.patch.object(services, "scan") as scan, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                code = main(["scan", "--world", self.path, *args])
                self.assertEqual(code, 2)
                self.assertIn("--meta", errors.getvalue())
                scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
