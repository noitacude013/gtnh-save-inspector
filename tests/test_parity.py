"""Offline/live parity and regression tests for the profile engine.

The inspector promises that a save file and a live probe produce the same
canonical field names for the same machine. These tests construct both shapes
by hand and compare them, and pin down the edge cases found in review.
"""

import json
import os
import tempfile
import unittest

from gtnh_save_inspector.core.snapshot import Snapshot, collect
from gtnh_save_inspector.core.world import open_world
from gtnh_save_inspector.extractors import find_extractor
from gtnh_save_inspector.live.convert import machine_to_entry
from gtnh_save_inspector.machines import (
    registry,
    resolve_machine,
    set_active_profile,
    set_global_profile,
)
from gtnh_save_inspector.services import machine_catalog

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "world")

#: Containers exist only offline: a live probe reports the number of queued
#: items/fl uids, not the stacks themselves.
OFFLINE_ONLY = {
    "itemOutput", "fluidOutput", "fixedOutputs", "stored", "inventory",
    "Inventory", "extra", "raw", "outputItems", "outputFluids",
}


def field_names(entry):
    return {
        key for key, value in (entry.get("fields") or {}).items()
        if value is not None and key not in OFFLINE_ONLY
    }


class ParityTest(unittest.TestCase):
    def tearDown(self):
        set_active_profile(None)
        set_global_profile(None)

    def compare(self, offline_te, live_sample):
        offline = find_extractor(offline_te).extract(offline_te)
        live = machine_to_entry(live_sample)["fields"]
        offline_names = field_names({"fields": offline})
        live_names = field_names({"fields": live})
        missing = offline_names - live_names
        extra = live_names - offline_names
        self.assertFalse(missing, "offline-only fields: %s" % sorted(missing))
        self.assertFalse(extra, "live-only fields: %s" % sorted(extra))
        for key in sorted(offline_names & live_names):
            self.assertEqual(offline[key], live[key], key)

    def test_eye_of_harmony_parity(self):
        offline = {
            "mID": 15410,
            "mProgresstime": 100,
            "mMaxProgresstime": 200,
            "mTotalRunTime": 5000,
            "mLastWorkingTick": 4900,
            "eyeOfHarmonyOutputrecipeRunning": 1,
            "eyeOfHarmonyOutputrecipeSuccessChance": 0.25,
            "eyeOfHarmonyOutputrocketTier": 3,
            "eyeOfHarmonyOutputusedEU": (123456789).to_bytes(8, "big", signed=True),
            "eyeOfHarmonyOutputitemOutput": {"eyeOfHarmonyOutputnumberOfItems": 2},
        }
        live = {
            "class": "MTEEyeOfHarmony",
            "mID": 15410,
            "dim": 180,
            "x": 1,
            "y": 2,
            "z": 3,
            "fields": {
                "mProgresstime": 100,
                "mMaxProgresstime": 200,
                "mTotalRunTime": 5000,
                "mLastWorkingTick": 4900,
                "recipeRunning": True,
                "successChance": 0.25,
                "currentRecipeRocketTier": 3,
                "usedEU": "123456789",
            },
        }
        self.compare(offline, live)

    def test_quantum_computer_parity(self):
        offline = {"mID": 15311, "computation": 107448.0}
        live = {
            "class": "MTEQuantumComputer",
            "mID": 15311,
            "fields": {"computation": 107448.0},
        }
        self.compare(offline, live)
        # The older probe exposed the value as eAvailableData; keep mapping it.
        legacy_live = {
            "class": "MTEQuantumComputer",
            "mID": 15311,
            "fields": {"eAvailableData": 107448.0},
        }
        entry = machine_to_entry(legacy_live)
        self.assertEqual(entry["fields"]["computation"], 107448.0)

    def test_research_station_parity(self):
        offline = {
            "mID": 15331,
            "eComputationRemaining": 20,
            "eComputationRequired": 100,
            "ePacketFailIn": 4,
        }
        live = {
            "class": "MTEResearchStation",
            "mID": 15331,
            "fields": {
                "computationRemaining": 20,
                "computationRequired": 100,
                "ticksUntilPacketLossFail": 4,
            },
        }
        self.compare(offline, live)

    def test_purification_parity(self):
        offline = {
            "mID": 9403,
            "mProgresstime": 5,
            "controller": {"x": 10, "y": 64, "z": 10},
        }
        live = {
            "class": "MTEPurificationUnitClarifier",
            "mID": 9403,
            "fields": {"mProgresstime": 5, "controllerX": 10, "controllerY": 64,
                       "controllerZ": 10, "controllerSet": True},
        }
        self.compare(offline, live)
        entry = machine_to_entry(live)
        self.assertEqual(entry["fields"]["controller"], [10, 64, 10])
        self.assertNotIn("controller.x", entry["fields"])

    def test_blast_furnace_parity(self):
        offline = {"mID": 140, "mProgresstime": 7, "mMaxProgresstime": 9}
        live = {
            "class": "MTEBrickedBlastFurnace",
            "mID": 140,
            "fields": {"mProgresstime": 7, "mMaxProgresstime": 9},
        }
        self.compare(offline, live)


class ValueNormalisationTest(unittest.TestCase):
    def tearDown(self):
        set_active_profile(None)

    def test_offline_boolean_becomes_bool(self):
        te = {"mID": 140, "mProgresstime": 1, "mMaxProgresstime": 2, "mActive": 1}
        fields = find_extractor(te).extract(te)
        self.assertIs(fields["mActive"], True)
        self.assertIs(fields["active"], True)

    def test_forge_direction_names_match_save_ordinals(self):
        offline = {"mID": 140, "mProgresstime": 1, "mMaxProgresstime": 2, "mFacing": 2}
        live = {
            "class": "MTEBrickedBlastFurnace",
            "mID": 140,
            "fields": {"mProgresstime": 1, "mMaxProgresstime": 2, "mFacing": "NORTH"},
        }
        offline_fields = find_extractor(offline).extract(offline)
        live_fields = machine_to_entry(live)["fields"]
        self.assertEqual(offline_fields["mFacing"], 2)
        self.assertEqual(live_fields["mFacing"], 2)

    def test_basic_tank_fluid_alias(self):
        te = {"mID": 100, "mFluid": {"FluidName": "steam", "Amount": 16000}}
        fields = find_extractor(te).extract(te)
        self.assertEqual(fields["fluid"], {"name": "steam", "amount": 16000})
        self.assertNotIn("mFluid.FluidName", fields)

    def test_nested_payloads_are_bounded(self):
        big = {"mStorage.%d" % index: {"id": "x", "count": index} for index in range(200)}
        te = {"mID": 12792, "mProgresstime": 1, "mMaxProgresstime": 2}
        te.update(big)
        fields = find_extractor(te).extract(te)
        payload = json.dumps(fields, default=str)
        self.assertLess(len(payload), 8000, "dynamic payload was not bounded")

    def test_bytes_do_not_break_snapshot_save(self):
        snapshot = Snapshot(source="test", world_name="test")
        snapshot.entries.append(
            {"dim": "overworld", "chunk": [0, 0], "pos": [1, 2, 3],
             "machine": "MTEBrickedBlastFurnace",
             "fields": {"blob": b"\x01\x02", "progress": 1}}
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snap.json")
            snapshot.save(path)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(payload["entries"][0]["fields"]["blob"]["hex"], "0102")


class CatalogTest(unittest.TestCase):
    def tearDown(self):
        set_active_profile(None)

    def test_catalog_merges_meta_ids_across_profiles(self):
        catalog = machine_catalog()
        # Several mods ship a class with this simple name; the GT one must merge
        # its 2.8.4 and 2.9.0 ids under its fully qualified name.
        current = [
            item for item in catalog
            if item["class"] == "gregtech.common.tileentities.machines.multi.turbines.MTELargeTurbineGas"
        ]
        self.assertEqual(len(current), 1)
        self.assertIn(15527, current[0]["ids"])    # 2.9.0 renamed the package
        self.assertEqual(current[0]["pack"], "2.9.0")
        # A class that keeps the same FQCN merges both packs' ids.
        merged = [
            item for item in catalog
            if item["class"] == "gregtech.common.tileentities.machines.multi.MTEBrickedBlastFurnace"
        ]
        self.assertEqual(len(merged), 1)
        self.assertIn(140, merged[0]["ids"])

    def test_unknown_profile_is_rejected(self):
        with self.assertRaises(ValueError):
            machine_catalog("9.9.9")

    def test_pinned_profile_controls_resolution(self):
        old = registry().profile_named("2.8.4")
        set_active_profile(old)
        machine, profile = resolve_machine({"mID": 15527})
        self.assertIsNone(machine)
        set_active_profile(registry().profile_named("2.9.0"))
        machine, profile = resolve_machine({"mID": 15527})
        self.assertEqual(machine.label, "MTELargeTurbineGas")
        self.assertEqual(profile.pack, "2.9.0")


class FilterTest(unittest.TestCase):
    def test_explicit_machine_filter_does_not_need_all(self):
        world = open_world(FIXTURE)
        snapshot = collect(world, ["overworld"], find_extractor,
                           machine_filter="MTEHatchEnergy")
        self.assertEqual(len(snapshot.entries), 1)
        self.assertEqual(snapshot.entries[0]["machine"], "MTEHatchEnergy")

    def test_default_scan_is_multiblocks_only(self):
        world = open_world(FIXTURE)
        snapshot = collect(world, ["overworld"], find_extractor)
        self.assertEqual(len(snapshot.entries), 3)


if __name__ == "__main__":
    unittest.main()
