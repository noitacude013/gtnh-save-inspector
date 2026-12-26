"""Field discovery must describe the names that reach scans and live samples."""

import contextlib
import io
import json
from pathlib import Path
import unittest

from gtnh_save_inspector import services
from gtnh_save_inspector.cli.main import main
from gtnh_save_inspector.extractors.schema import extract_machine
from gtnh_save_inspector.field_catalog import describe_fields
from gtnh_save_inspector.live import machine_to_entry
from gtnh_save_inspector.machines import (
    profile_for_pack, set_active_profile, set_global_profile,
)
from tests.test_live import EOH_MACHINE


WORLD = Path(__file__).parent / "fixtures" / "world"
PACKS = ("2.8.4", "2.9.0")


def catalog(profile, machine, wanted=None):
    rows = describe_fields(profile, machine, wanted)
    return {item["name"]: item for item in rows}


class FieldDiscoveryTest(unittest.TestCase):
    def tearDown(self):
        set_active_profile(None)
        set_global_profile(None)

    def test_actual_fixture_and_live_sample_are_covered_in_each_pack(self):
        for pack in PACKS:
            profile = profile_for_pack(pack)
            set_active_profile(profile)
            scan = services.scan(str(WORLD), include_fallback=True)
            self.assertEqual(scan["profile"], pack)
            self.assertEqual(len(scan["entries"]), 4)
            for row in [*scan["entries"], machine_to_entry(EOH_MACHINE)]:
                with self.subTest(pack=pack, machine=row["machine"]):
                    fields = row["fields"]
                    machine = profile.machine_for_id(fields["mID"])
                    records = catalog(profile, machine)
                    self.assertFalse(set(fields) - records.keys())
                    self.assertEqual(set(catalog(profile, machine, set(fields))), set(fields))
                    for key in fields:
                        self.assertTrue(records[key]["kind"])
                        self.assertTrue(records[key]["source"])
                        self.assertIsInstance(records[key]["live"], bool)

    def test_cli_fields_are_decoded_names_with_source_keys_and_units(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["--no-config", "machines", "--query", "15410", "--schema", "--json",
                       "--field", "rocketTier,recipeSuccessChance,usedEU,stored,mEUT,progress",
                       "--field", "currentRecipeRocketTier,successChance,neverWritten"])
        self.assertEqual(rc, 0, err.getvalue())
        results = json.loads(out.getvalue())
        self.assertEqual({row["pack"] for row in results}, set(PACKS))
        for row in results:
            specs = {item["name"]: item for item in row["fields"]}
            self.assertEqual(row["missing_fields"],
                             ["currentRecipeRocketTier", "neverWritten", "successChance"])
            tier = specs["rocketTier"]
            self.assertEqual(tier["key"], "eyeOfHarmonyOutputrocketTier")
            self.assertEqual(tier["java_field"], "currentRecipeRocketTier")
            self.assertEqual((tier["source"], tier["kind"], tier["live"]),
                             ("decoder", "long", True))
            chance = specs["recipeSuccessChance"]
            self.assertEqual(chance["from"], ["successChance"])
            self.assertEqual(chance["kind"], "double")
            self.assertNotIn("unit", chance)
            self.assertEqual(specs["usedEU"]["kind"], "bigint")
            self.assertEqual(specs["usedEU"]["unit"], "EU")
            self.assertEqual(specs["progress"]["unit"], "tick")
            self.assertEqual(specs["mEUT"]["unit"], "EU/t")
            self.assertEqual(specs["mEUT"]["kind"], "long")
            self.assertEqual(specs["mEUT"]["java_field"], "lEUt")
            self.assertEqual(specs["stored"]["from"], ["stored.*"])

    def test_nested_and_prefixed_eye_fields_preserve_their_actual_names(self):
        tag = {
            "eyeOfHarmonyOutputitemOutput": {"eyeOfHarmonyOutputnumberOfItems": 9},
            "eyeOfHarmonyOutputfluidOutput": {"eyeOfHarmonyOutputnumberOfFluids": 2},
            "eyeOfHarmonyOutputrecipeStarMatter": {"FluidName": "test", "Amount": 50},
            "eyeOfHarmonyOutputoutputEU_BigInt": b"\x01\x02",
        }
        for pack in PACKS:
            profile = profile_for_pack(pack)
            machine = profile.machine_for_id(15410)
            actual = extract_machine(tag, machine, profile)
            specs = catalog(profile, machine)
            self.assertFalse(set(actual) - specs.keys())
            self.assertEqual(actual["outputItems"], 9)
            self.assertEqual(actual["outputFluids"], 2)
            self.assertEqual(actual["recipeStarMatter.Amount"], 50)
            self.assertEqual(specs["outputItems"]["container"], "eyeOfHarmonyOutputitemOutput")
            self.assertEqual(specs["outputEU"]["java_field"], "outputEU_BigInt")
            self.assertNotIn("outputEU_BigInt", specs)
            self.assertNotIn("eyeOfHarmonyOutputitemOutput", specs)

    def test_machine_family_and_registry_information_survive_discovery(self):
        for pack in PACKS:
            profile = profile_for_pack(pack)
            purifier = catalog(profile, profile.machine_for_id(9403))
            self.assertEqual(purifier["controller"]["decoder"], "MTEPurificationUnitBase")
            self.assertEqual(purifier["controller"]["kind"], "list")
            self.assertEqual(purifier["controller"]["java_fields"],
                             ["controllerX", "controllerY", "controllerZ"])
            self.assertEqual(purifier["machineIds"]["source"], "registry")
            machine = catalog(profile, profile.machine_for_id(201))
            self.assertEqual(machine["fluid"]["from"], ["mFluid"])
            self.assertEqual(machine["outputFluid"]["from"], ["mOutputFluid"])
            self.assertEqual(machine["mEUT"]["kind"], "int")
            capacitor = catalog(profile, profile.machine_for_class("MTELapotronicSuperCapacitor"))
            self.assertEqual(capacitor["stored"]["kind"], "bigint")
            self.assertEqual(capacitor["stored"]["source"], "profile")

    def test_profile_specific_renames_do_not_leak_across_versions(self):
        old, new = map(profile_for_pack, PACKS)
        pcb_old = catalog(old, old.machine_for_class("MTEPCBFactory"))
        pcb_new = catalog(new, new.machine_for_class("MTEPCBFactory"))
        self.assertIn("mSetTier", pcb_old)
        self.assertNotIn("tier", pcb_old)
        self.assertNotIn("bioChamber", pcb_old)
        self.assertNotIn("mTier", pcb_new)
        self.assertEqual(pcb_new["tier"]["key"], "mTier")
        self.assertEqual(pcb_new["bioChamber"]["kind"], "list")
        for profile in (old, new):
            research = catalog(profile, profile.machine_for_class("MTEResearchStation"))
            self.assertEqual("researchOutput" in research, profile is new)
            self.assertEqual(research["computationProgress"]["kind"], "double")
            self.assertEqual(research["heldItem"]["key"], "eHold")
            self.assertNotIn("eHold", research)
            computer = catalog(profile, profile.machine_for_class("MTEQuantumComputer"))
            self.assertIn("eAvailableData", computer["computation"]["fallback"])
            self.assertTrue(computer["availableComputation"]["live"])

    def test_special_compounds_and_lists_have_public_names(self):
        profile = profile_for_pack("2.9.0")
        for label, published, removed in (
            ("MTEForgeOfGods", {"stellarFuel", "upgrades", "batteryCapacity"},
             {"starFuelStored", "*storedUpgradeItem", "*stacksizeOfStoredUpgradeItems"}),
            ("MTEAdvAssLine", {"currentRecipe", "recipeHash", "progressTimes"},
             {"mCurrentRecipe", "mRecipeHash", "mProgressTimeArray*"}),
            ("MTEPowerSubStation", {"averageEuUsage", "batteryCapacity"}, {"mBatteryCapacity"}),
            ("MTEBECIONode", {"nanites", "naniteCount"}, {"nanite*"}),
            ("MTEBECStorage", {"condensateStacks"}, set()),
            ("MTENanochipAssemblyComplex", {"matrixPowerPortion", "historySize"}, {"matrixPortion"}),
            ("MTEExoFoundry", {"tier", "activeModules", "renderEnabled"}, {"multiTier"}),
            ("MTEDroneCentre", {"droneGroups", "productionRecords", "productionSize"}, {"Group"}),
        ):
            with self.subTest(label=label):
                items = catalog(profile, profile.machine_for_class(label))
                self.assertFalse(published - items.keys())
                self.assertFalse(removed & items.keys())

    def test_indexed_members_are_described_without_inventing_a_list_size(self):
        profile = profile_for_pack("2.8.4")
        hatch = profile.machine_for_class("MTEHatchDataConnector")
        default = catalog(profile, hatch)
        self.assertIn("qX{index}", default["eDATA"]["child_patterns"])
        self.assertNotIn("eDATA.qX0", default)
        fields = catalog(profile, hatch, {"eDATA.qX9", "eDATA.qX", "eDATA.qQ12"})
        self.assertEqual(set(fields), {"eDATA.qX9"})
        self.assertEqual(fields["eDATA.qX9"]["container"], "eDATA")
        module = profile.machine_for_class("MTEExoticModule")
        wanted = {"inputPlasmas.5fluidAmount", "inputPlasmas.numberOfPlasmas"}
        self.assertEqual(set(catalog(profile, module, wanted)), wanted)
