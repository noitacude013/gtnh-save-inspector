"""Machine identity across GT hosts, cached IDs and damaged world headers."""

from pathlib import Path
import tempfile
import unittest
import zipfile

from gtnh_save_inspector import services
from gtnh_save_inspector.extractors import find_extractor
from gtnh_save_inspector.extractors.schema import is_multiblock
from gtnh_save_inspector.machines import (
    PIPE_HOSTS, Profile, Registry, get_active_profile, registry, set_active_profile,
)
from tests._build import gzipped
from tests.test_region import build_region


class MachineIdentityTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_active_profile, get_active_profile())
        set_active_profile(None)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.world = Path(temp.name)
        self.path = str(self.world)
        (self.world / "region").mkdir()

    def write_tiles(self, tiles):
        rows = [dict(tile, x=i, y=64, z=0) for i, tile in enumerate(tiles)]
        (self.world / "region" / "r.0.0.mca").write_bytes(build_region({0: rows}))

    def test_corrupt_gzip_header_falls_back_to_tile_evidence(self):
        # Valid gzip magic with an invalid DEFLATE block raises zlib.error.
        broken = bytes.fromhex("1f8b0800000000000000ff") + bytes(12)
        (self.world / "level.dat").write_bytes(broken)
        self.write_tiles([{"mID": 790}, {"mID": 15311, "wirelessModeEnabled": 1},
                          {"mID": 15311, "wirelessModeEnabled": 1}])
        backup = self.world / "save.zip"
        with zipfile.ZipFile(backup, "w") as archive:
            for name in ("level.dat", "region/r.0.0.mca"):
                archive.write(self.world / name, "world/" + name)
        for path in (self.path, str(backup)):
            result = services.scan(path, fast=True)
            self.assertEqual(result["profile_votes"], {"2.8.4": 2})
            self.assertEqual(result["entries"][0]["machine"], "MTEIndustrialCentrifuge")
            detail = services.entry_detail(path, "overworld", (0, 64, 0))
            self.assertEqual(detail["fields"], result["entries"][0]["fields"])

    def test_bad_zip_crc_only_blocks_detail_in_the_damaged_region(self):
        self.write_tiles([{"mID": 790}])
        second = build_region({0: [{"mID": 790, "x": 512, "y": 64, "z": 0}]})
        backup = self.world / "save.zip"
        with zipfile.ZipFile(backup, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("level.dat", gzipped({"Data": {}}))
            archive.write(self.world / "region/r.0.0.mca", "region/r.0.0.mca")
            archive.writestr("region/r.1.0.mca", second)
        # Corrupt one byte of the stored payload without changing its CRC.
        raw = backup.read_bytes()
        self.assertEqual(raw.count(second), 1)
        backup.write_bytes(raw.replace(second, second[:-1] + bytes([second[-1] ^ 1])))
        path = str(backup)
        first = services.scan(path, limit=1)["entries"][0]
        detail = services.entry_detail(path, "overworld", (0, 64, 0))
        self.assertEqual(detail["fields"], first["fields"])
        with self.assertRaises(zipfile.BadZipFile):
            services.entry_detail(path, "overworld", (512, 64, 0))

    def test_pipe_host_cannot_reuse_machine_id_or_signature(self):
        for profile in registry().profiles:
            local = Registry([profile])
            for tile in (
                {"mID": 15410},
                {"mID": 351},  # WIREMILL_LV is a machine despite its WIRE prefix.
                {"mID": 999999, "eyeOfHarmonyOutputparallelAmount": 4,
                 "eyeOfHarmonyOutputpityChance": 1},
            ):
                direct, _ = local.resolve(tile, profile)
                self.assertNotEqual(direct.category, "pipe")
                for host in PIPE_HOSTS:
                    pipe = dict(tile, id=host, mConnections=3)
                    machine, _ = local.resolve(pipe, profile)
                    self.assertEqual((machine.label, machine.category), ("GTMetaPipe", "pipe"))
                    self.assertFalse(is_multiblock(pipe))
                self.assertEqual(local.resolve(tile, profile)[0], direct)

    def test_pipe_host_does_not_vote_as_a_machine(self):
        pipe = {"id": "BaseMetaPipeEntity", "mID": 15311, "wirelessModeEnabled": 1,
                "mConnections": 3, "mProgresstime": 1, "mMaxProgresstime": 2}
        self.write_tiles([pipe, pipe, dict(pipe, mID=790)])
        result = services.scan(self.path)
        self.assertEqual(result["entries"], [])
        self.assertEqual(result["profile_votes"], {})
        self.assertIsNone(result["profile"])
        self.assertEqual(result["ambiguous"], 0)
        (self.world / "level.dat").write_bytes(gzipped({"FML": {"ModList": (10, [
            {"ModId": "gregtech_nh", "ModVersion": "5.09.51.482"},
        ])}}))
        result = services.scan(self.path, include_fallback=True, fast=True)
        self.assertEqual(result["profile"], "2.8.4")
        self.assertEqual(result["ambiguous"], 0)
        self.assertEqual(len(result["entries"]), 3)
        for entry in result["entries"]:
            self.assertEqual(entry["machine"], "GTMetaPipe")
            self.assertEqual(entry["fields"]["mConnections"], 3)
            detail = services.entry_detail(self.path, "overworld", entry["pos"])
            self.assertEqual(detail["fields"], entry["fields"])

    def test_registered_pipes_keep_their_names_on_shared_hosts(self):
        for host in (*PIPE_HOSTS, "BaseMetaTileEntity", "gregtech:gt.blockmachines", None):
            for mid, name in ((11430, "MTECable"), (30995, "MTEFluidPipe")):
                tile = {"id": host, "mID": mid, "mConnections": 3}
                fields = find_extractor(tile).extract(tile)
                self.assertEqual(fields["machineName"], name)
                self.assertEqual(fields["machineCategory"], "pipe")
                self.assertEqual(fields["mConnections"], 3)
        for host in ("other:BaseMetaPipeEntity", "other.gregtech.api.metatileentity.BaseMetaPipeEntity"):
            self.assertIsNone(find_extractor({"id": host, "mID": 11430, "mConnections": 3}))

    def test_pipe_host_rejects_registered_input_bus(self):
        for profile in registry().profiles:
            bus, _ = registry().resolve({"mID": 30022}, profile)
            self.assertIs(bus, profile.machine_for_id(30022))
            self.assertFalse(bus.legacy)
            self.assertEqual((bus.label, bus.category), ("Hatch_SuperBus_Input_LV", "hatch"))
            pipe, _ = registry().resolve({"id": "BaseMetaPipeEntity", "mID": 30022}, profile)
            self.assertEqual(pipe.label, "GTMetaPipe")

    def test_pipe_host_checks_name_only_registrations(self):
        for profile in registry().profiles:
            # Reproduce a profile that predates the GT++ class mappings,
            # keeping both real registration names and no cached direct hits.
            partial = Profile({"pack": profile.pack, "id_names": profile.payload["id_names"]})
            local = Registry([partial])
            bus, _ = local.resolve({"mID": 30022}, partial)
            self.assertTrue(bus.legacy)
            self.assertEqual((bus.label, bus.category), ("Hatch_SuperBus_Input_LV", "hatch"))
            invalid, _ = local.resolve({"id": "BaseMetaPipeEntity", "mID": 30022}, partial)
            self.assertEqual(invalid.label, "GTMetaPipe")
            pipe, _ = local.resolve({"id": "BaseMetaPipeEntity", "mID": 30995}, partial)
            self.assertEqual((pipe.label, pipe.category), ("PipeIncoloy903", "pipe"))

    def test_fallback_names_respect_manual_and_detected_profile(self):
        # These IDs are registered only in the newer pack. Test both generic
        # extractors and the replay of a tile read before the auto lock.
        tiles = [{"mID": 15561}, {"mID": 15527, "mProgresstime": 1, "mMaxProgresstime": 2},
                 {"mID": 9503}, {"mID": 29993}]
        self.write_tiles(tiles)
        auto = services.scan(self.path, include_fallback=True)
        self.assertIsNone(auto["profile"])
        self.assertEqual(auto["entries"][0]["fields"]["machineName"], "SteamGrinder")
        self.write_tiles(tiles + [{"mID": 15311, "wirelessModeEnabled": 1}] * 2)
        for pinned in (False, True):
            if pinned:
                set_active_profile(registry().profile_named("2.8.4"))
            result = services.scan(self.path, include_fallback=True)
            self.assertEqual(result["profile"], "2.8.4")
            self.assertEqual(result["profile_source"], "pinned" if pinned else "detected")
            entries = result["entries"][:len(tiles)]
            self.assertEqual([e["machine"] for e in entries],
                             ["GTMachine", "GTMultiblock", "GTMachine", "GTMachine"])
            for entry in entries:
                self.assertIsNone(entry["fields"]["machineName"])
                detail = services.entry_detail(self.path, "overworld", entry["pos"])
                self.assertEqual(detail["fields"], entry["fields"])

    def test_bad_runtime_counters_only_suppress_the_derived_duration(self):
        self.write_tiles([
            {"mID": 15410, "mTotalRunTime": "bad", "mLastWorkingTick": 1},
            {"mProgresstime": 1, "mMaxProgresstime": 2, "mTotalRunTime": 5,
             "mLastWorkingTick": {}},
            {"mID": 999999, "mTotalRunTime": "bad", "mLastWorkingTick": 1},
            {"mID": 15410, "mTotalRunTime": 8, "mLastWorkingTick": 3},
        ])
        entries = services.scan(self.path, include_fallback=True)["entries"]
        self.assertEqual([entry["fields"].get("idleSinceStop") for entry in entries],
                         [None, None, None, 5])
        self.assertEqual(entries[0]["fields"]["totalRun"], "bad")
        for entry in entries:
            detail = services.entry_detail(self.path, "overworld", entry["pos"])
            self.assertEqual(detail["fields"], entry["fields"])


if __name__ == "__main__":
    unittest.main()
