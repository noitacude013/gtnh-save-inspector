"""Extraction tests for the profile-driven engine.

These exercise the real generated profiles (2.8.4 / 2.9.0), so they fail loudly
when the schema pipeline regresses, not just when a helper changes.
"""

import unittest

from gtnh_save_inspector.core.snapshot import diff
from gtnh_save_inspector.extractors import find_extractor, extractor_names
from gtnh_save_inspector.extractors.schema import is_multiblock
from gtnh_save_inspector.machines import registry

EOH_TE = {
    "x": 104,
    "y": 49,
    "z": 104,
    "mID": 15410,
    "mProgresstime": 29178,
    "mMaxProgresstime": 39850,
    "mTotalRunTime": 9256780,
    "mLastWorkingTick": 9222292,
    "eyeOfHarmonyOutputrecipeRunning": 1,
    "eyeOfHarmonyOutputrecipeSuccessChance": 0.2229,
    "eyeOfHarmonyOutputrocketTier": 5,
    "eyeOfHarmonyOutputyield": 0.7,
    "eyeOfHarmonyOutputparallelAmount": 1,
    "eyeOfHarmonyOutputitemOutput": {"eyeOfHarmonyOutputnumberOfItems": 3},
    "eyeOfHarmonyOutputfluidOutput": {"eyeOfHarmonyOutputnumberOfFluids": 2},
    "stored.fluid.hydrogen": 0,
    "shutDownReason": {"key": "structure_incomplete"},
    "checkRecipeResult": {"key": "success"},
}

#: A Bricked Blast Furnace: a real multiblock that extends MetaTileEntity
#: directly instead of MTEMultiBlockBase.
GENERIC_TE = {
    "x": 1,
    "y": 64,
    "z": 1,
    "mID": 140,
    "mProgresstime": 100,
    "mMaxProgresstime": 200,
    "mTotalRunTime": 5000,
    "mLastWorkingTick": 4900,
    "mEfficiency": 10000,
    "mEUt": -2048,
    "powerPanelMaxParallel": 4,
    "mInputDisabled": 1,
    "mOwnerName": "tester",
    "customScalar": 42,
    "makePowerfailEvents": True,
}

#: A bronze boiler: a single-block machine that also writes a progress pair.
BOILER_TE = {
    "x": 2,
    "y": 64,
    "z": 2,
    "mID": 100,
    "mProgresstime": 10,
    "mMaxProgresstime": 20,
    "mMainFacing": 0,
    "mItemTransfer": 1,
    "Inventory": [{"Count": 1}],
}


class ExtractorTest(unittest.TestCase):
    def test_registry(self):
        names = extractor_names()
        self.assertIn("GTMachineProfile", names)
        self.assertIn("GTMultiblock", names)

    def test_profiles_installed(self):
        packs = registry().packs
        self.assertIn("2.8.4", packs)
        self.assertIn("2.9.0", packs)

    def test_eoh_extraction(self):
        extractor = find_extractor(EOH_TE)
        self.assertEqual(extractor.name, "GTMachineProfile")
        fields = extractor.extract(EOH_TE)
        self.assertEqual(fields["machineName"], "MTEEyeOfHarmony")
        self.assertEqual(fields["progress"], 29178)
        self.assertEqual(fields["max"], 39850)
        self.assertEqual(fields["idleSinceStop"], 9256780 - 9222292)
        self.assertEqual(fields["recipeRunning"], 1)
        self.assertAlmostEqual(fields["recipeSuccessChance"], 0.2229)
        self.assertEqual(fields["rocketTier"], 5)
        self.assertEqual(fields["yield"], 0.7)
        self.assertEqual(fields["outputItems"], 3)
        self.assertEqual(fields["outputFluids"], 2)
        self.assertEqual(fields["shutdown"], "structure_incomplete")
        self.assertEqual(fields["checkRecipe"], "success")
        self.assertEqual(fields["stored"], {"fluid.hydrogen": 0})

    def test_generic_multiblock_extraction(self):
        extractor = find_extractor(GENERIC_TE)
        self.assertEqual(extractor.name, "GTMachineProfile")
        fields = extractor.extract(GENERIC_TE)
        self.assertEqual(fields["machineName"], "MTEBrickedBlastFurnace")
        self.assertEqual(fields["progress"], 100)
        # The Bricked Blast Furnace extends MetaTileEntity directly, so it has
        # no multi-block base fields (and therefore no mEUt).
        self.assertNotIn("mEUT", fields)
        self.assertEqual(fields["owner"], "tester")
        self.assertEqual(fields["extra"]["customScalar"], 42)
        self.assertTrue(fields["extra"]["makePowerfailEvents"])

    def test_basic_machine_is_not_a_multiblock(self):
        self.assertFalse(is_multiblock(BOILER_TE))
        self.assertTrue(is_multiblock(EOH_TE))
        self.assertTrue(is_multiblock(GENERIC_TE))

    def test_non_machine_is_ignored(self):
        self.assertIsNone(find_extractor({"x": 1, "y": 2, "z": 3, "id": "Chest"}))


QUANTUM_TE = {
    "x": 1,
    "y": 2,
    "z": 3,
    "mID": 15311,
    "computation": 107448.0,
    "mProgresstime": 7,
    "mMaxProgresstime": 20,
    "mTotalRunTime": 500,
}

DATA_BANK_TE = {
    "x": 1,
    "y": 2,
    "z": 3,
    "mID": 15313,
    "mProgresstime": 0,
    "mMaxProgresstime": 0,
}

RESEARCH_TE = {
    "x": 1,
    "y": 2,
    "z": 3,
    "mID": 15331,
    "eComputationRemaining": 50,
    "eComputationRequired": 100,
    "ePacketFailIn": 3,
    "mProgresstime": 0,
    "mMaxProgresstime": 0,
}


class TecTechExtractorTest(unittest.TestCase):
    def test_quantum_computer(self):
        extractor = find_extractor(QUANTUM_TE)
        self.assertEqual(extractor.name, "GTMachineProfile")
        fields = extractor.extract(QUANTUM_TE)
        self.assertEqual(fields["machineName"], "MTEQuantumComputer")
        self.assertEqual(fields["computation"], 107448.0)

    def test_data_bank(self):
        fields = find_extractor(DATA_BANK_TE).extract(DATA_BANK_TE)
        self.assertEqual(fields["machineName"], "MTEDataBank")

    def test_research_station(self):
        fields = find_extractor(RESEARCH_TE).extract(RESEARCH_TE)
        self.assertEqual(fields["machineName"], "MTEResearchStation")
        self.assertEqual(fields["computationRemaining"], 50)
        self.assertEqual(fields["computationRequired"], 100)
        self.assertEqual(fields["ticksUntilPacketLossFail"], 3)


class PurificationExtractorTest(unittest.TestCase):
    TE = {
        "x": 2,
        "y": 64,
        "z": 2,
        "mID": 9403,
        "mProgresstime": 100,
        "mMaxProgresstime": 200,
        "controller": {"x": 10, "y": 64, "z": 10},
    }

    def test_controller_coordinates(self):
        fields = find_extractor(self.TE).extract(self.TE)
        self.assertEqual(fields["machineName"], "MTEPurificationUnitClarifier")
        self.assertEqual(fields["controller"], [10, 64, 10])
        self.assertEqual(fields["progress"], 100)


class ProfileSelectionTest(unittest.TestCase):
    def test_pack_specific_ids(self):
        # The same class has different ids in 2.8.4 and 2.9.0.
        old = registry().profile_named("2.8.4")
        new = registry().profile_named("2.9.0")
        self.assertIsNotNone(old.machine_for_id(1151))
        self.assertEqual(old.machine_for_id(1151).label, "MTELargeTurbineGas")
        self.assertIsNotNone(new.machine_for_id(15527))
        self.assertEqual(new.machine_for_id(15527).label, "MTELargeTurbineGas")

    def test_signature_fallback_for_unknown_id(self):
        te = dict(EOH_TE)
        te["mID"] = 999999
        fields = find_extractor(te).extract(te)
        self.assertEqual(fields["machineName"], "MTEEyeOfHarmony")

    def test_unknown_progress_machine_uses_generic_extractor(self):
        te = {"x": 1, "y": 2, "z": 3, "mProgresstime": 5, "mMaxProgresstime": 10}
        extractor = find_extractor(te)
        self.assertEqual(extractor.name, "GTMultiblock")
        self.assertEqual(extractor.extract(te)["progress"], 5)

    def test_resolve_returns_machine_then_profile(self):
        from gtnh_save_inspector.machines import Machine, Profile, resolve_machine

        machine, profile = resolve_machine({"mID": 15527})
        self.assertIsInstance(machine, Machine)
        self.assertIsInstance(profile, Profile)
        self.assertEqual(machine.label, "MTELargeTurbineGas")
        self.assertEqual(profile.pack, "2.9.0")

    def test_machine_filter_accepts_short_names(self):
        from gtnh_save_inspector.core.snapshot import _matches_machine_filter
        from gtnh_save_inspector.machines import resolve_machine

        te = {"mID": 15311}
        machine, _profile = resolve_machine(te)
        for wanted in ("QuantumComputer", "quantum computer", "MTEQuantumComputer", "15311"):
            self.assertTrue(
                _matches_machine_filter(wanted, machine, "GTMachineProfile", te),
                wanted,
            )
        self.assertFalse(
            _matches_machine_filter("MTEEyeOfHarmony", machine, "GTMachineProfile", te)
        )


class BigIntegerTest(unittest.TestCase):
    def test_eoh_bigint_is_big_endian_signed(self):
        te = dict(EOH_TE)
        # byte array captured from a real save: GT stores BigInteger.toByteArray() (big-endian)
        te["eyeOfHarmonyOutputusedEU"] = bytes.fromhex("fc38bf875975b500")
        extractor = find_extractor(te)
        self.assertEqual(extractor.extract(te)["usedEU"], -272257189413538560)


class DiffTest(unittest.TestCase):
    def snapshot(self, progress):
        return {
            "snapshot": {"source": "test", "captured": "2026-10-25T00:00:00+08:00"},
            "entries": [
                {
                    "dim": "PERSONAL_DIM_180",
                    "chunk": [6, 6],
                    "pos": [104, 49, 104],
                    "machine": "MTEEyeOfHarmony",
                    "fields": {"progress": progress, "totalRun": progress * 10},
                }
            ],
        }

    def test_reports_numeric_delta(self):
        result = diff(self.snapshot(29178), self.snapshot(32696))
        self.assertEqual(len(result["changes"]), 1)
        change = result["changes"][0]
        self.assertEqual(change["status"], "changed")
        self.assertEqual(change["fields"]["progress"]["delta"], 3518)

    def test_identical_snapshots_have_no_changes(self):
        self.assertEqual(diff(self.snapshot(100), self.snapshot(100))["changes"], [])


if __name__ == "__main__":
    unittest.main()
