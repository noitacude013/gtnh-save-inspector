"""Regression coverage for literal and generated GregTech registrations."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from gtnh_save_inspector.extractors.schema import extract_machine
from gtnh_save_inspector.machines import registry
from scripts.gtnh_schema import build, classfile, registrations


def compile_classes(sources):
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for name, source in sources.items():
            path = Path(tmp) / (name + ".java")
            path.write_text(source, encoding="utf-8")
            files.append(str(path))
        subprocess.run(["javac", "-source", "8", "-target", "8", "-d", tmp, *files],
                       check=True, capture_output=True)
        parsed = [classfile.parse_class(p.read_bytes()) for p in Path(tmp).rglob("*.class")]
    return {cls.name: cls for cls in parsed}


class RegisteredMachinesTest(unittest.TestCase):
    def test_horizon_ids_have_a_direct_class_and_host_schema(self):
        # The 33 distinct IDs previously unresolved in a 39-dimension scan.
        cases = {
            "MTECable": (1210, 1230, 1250, 1270, 1290, 1310, 1330, 1350, 1370, 1390,
                         1410, 1430, 1450, 1470, 1487, 1490, 1510, 1530, 1570, 1590,
                         1649, 1708, 11430, 11477, 11479, 11601, 11616, 11618),
            "MTEFluidPipe": (5123, 5133),
            "MTEFrame": (4115, 4401),
            "MTEDissolutionTank": (10501,),
        }
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            for label, ids in cases.items():
                for mid in ids:
                    with self.subTest(pack=pack, mid=mid):
                        machine = profile.machine_for_id(mid)
                        self.assertIsNotNone(machine)
                        self.assertEqual(machine.label, label)
                        pipe = label != "MTEDissolutionTank"
                        self.assertEqual(machine.category, "pipe" if pipe else "multiblock")
                        keys = {item.key for item in profile.schema(machine)}
                        self.assertIn("mConnections" if pipe else "mProgresstime", keys)
                        if label == "MTEFluidPipe":
                            self.assertIn("mLastReceivedFrom", keys)

    def test_sparse_variants_and_version_specific_insulation(self):
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            with self.subTest(pack=pack):
                self.assertEqual(profile.machine_for_id(11395).label, "MTECable")
                self.assertEqual(profile.machine_for_id(11396) is not None, pack == "2.9.0")
                self.assertEqual(profile.machine_for_id(5290).label, "MTEFluidPipe")
                self.assertEqual(profile.machine_for_id(5715).label, "MTEItemPipe")
                self.assertEqual(profile.machine_for_id(10503).label, "MTEHatchInputBeamline")
                self.assertEqual(profile.machine_for_id(10504).label, "MTEHatchOutputBeamline")
                # Frame base, disabled material, explicit multi-fluid IDs,
                # omitted item pipe sizes and a bare-only wire family.
                for mid in (4096, 4418, 5285, 5608, 5718, 11436):
                    self.assertIsNone(profile.machine_for_id(mid), mid)

    def test_addons_keep_concrete_classes_and_unregistered_gaps(self):
        cases = {
            "GTPPMTECable": (30585, 30590, 30645, 30656),
            "MTECable": (32737, 32748, 32749, 32760),
            "GTPPMTEFluidPipe": (30500, 30715, 30719, 30754),
            "MTEFluidPipe": (30720, 30760, 30774, 30995, 30999),
        }
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            with self.subTest(pack=pack):
                for label, ids in cases.items():
                    for mid in ids:
                        machine = profile.machine_for_id(mid)
                        self.assertIsNotNone(machine, mid)
                        self.assertEqual(machine.label, label, mid)
                        schema = {spec.key for spec in profile.schema(machine)}
                        self.assertIn("mConnections", schema)
                        self.assertEqual("mDisableInput" in schema, label.endswith("FluidPipe"))
                for mid in (30591, 30657, 30775, 30994, 32736):
                    self.assertIsNone(profile.machine_for_id(mid), mid)

    def test_tiered_ids_have_class_schemas_and_individual_names(self):
        cases = {
            12607: ("MTEEnergyDistributor", "EnergyDistributor_LuV"),
            12608: ("MTEEnergyDistributor", "EnergyDistributor_ZPM"),
            12641: ("MTEDiode", "Diode4A_UV"),
            12685: ("MTEDiode", "Diode16A_EV"),
            30029: ("MTEHatchSuperBusInput", "Hatch_SuperBus_Input_UV"),
            30039: ("MTESuperBusOutput", "Hatch_SuperBus_Output_UV"),
            32008: ("MTENeutronAccelerator", "NeutronAcceleratorIV"),
            32761: ("MTENeutronAccelerator", "NeutronAcceleratorUHV"),
        }
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            for mid, (name, label) in cases.items():
                with self.subTest(pack=pack, mid=mid):
                    machine = profile.machine_for_id(mid)
                    self.assertIsNotNone(machine)
                    self.assertEqual(machine.class_name.split(".")[-1], name)
                    self.assertEqual(machine.label, label)
                    self.assertEqual(machine.ids, (mid,))
                    self.assertTrue(machine.factory)
                    if name == "MTEDiode":
                        fields = {item.key: item.kind for item in profile.schema(machine)}
                        self.assertEqual(fields.get("Amps"), "long")
                        self.assertEqual(fields.get("maxAmp"), "long")
                        te = {"mID": mid, "Amps": 3, "maxAmp": 4}
                        extracted = extract_machine(te, machine, profile)
                        self.assertEqual((extracted["aAmps"], extracted["maxAmps"]), (3, 4))
                        fallback = profile.resolve_signature({"Amps": 3, "maxAmp": 4})
                        self.assertEqual(fallback.class_name, machine.class_name)
            for gap in (12616, 12632, 12696, 30031):
                self.assertIsNone(profile.machine_for_id(gap), gap)

    def test_hydroenergy_offsets_do_not_mask_hulls(self):
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            with self.subTest(pack=pack):
                self.assertEqual(profile.payload["stats"]["conflicting_ids"], 0)
                self.assertEqual(profile.machine_for_id(1).label, "MTEBasicHullBronze")
                self.assertEqual(profile.machine_for_id(17).label, "HULL_ZPM")
                hull = profile.machine_for_class("MTEBasicHull")
                self.assertEqual(len(hull.ids), 15)
                for mid in hull.ids:
                    self.assertEqual(profile.machine_for_id(mid).class_name, hull.class_name)
                    self.assertEqual(profile.machine_for_id(mid).label, profile.payload["id_names"][str(mid)])

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK to generate bytecode")
    def test_tier_loops_use_verified_enum_arrays_not_computed_ids(self):
        classes = compile_classes({
            "MetaTileEntityIDs": """
package gregtech.api.enums;
public enum MetaTileEntityIDs { A, B, C, D; public int ID; }
""",
            "GTValues": """
package gregtech.api.enums;
public class GTValues { public static String[] VN = {"low", "high", "extra"}; }
""",
            "MTEDiode": """
package bartworks.common.tileentities.tiered;
public class MTEDiode { public MTEDiode(int id, String name) {} }
""",
            "ItemRegistry": """
package bartworks.common.loaders;
import gregtech.api.enums.GTValues;
import static gregtech.api.enums.MetaTileEntityIDs.*;
import bartworks.common.tileentities.tiered.MTEDiode;
class ItemRegistry {
    void run() {
        int[] explicit = {A.ID, B.ID};
        int[] computed = {C.ID, D.ID};
        for (int i = 0; i < GTValues.VN.length - 1; i++) {
            new MTEDiode(explicit[i], GTValues.VN[i]);
            new MTEDiode(computed[i] + 1, GTValues.VN[i]);
        }
        for (int i = 0; i < 1; i++) new MTEDiode(computed[i], GTValues.VN[i]);
    }
}
""",
        })
        enum = {"A": 601, "B": 662, "C": 702, "D": 799}
        target = "bartworks/common/tileentities/tiered/MTEDiode"
        self.assertEqual(registrations.tiered_ids(classes, enum), {target: {601, 662}})
        del classes[registrations.GT_VALUES]
        self.assertEqual(registrations.tiered_ids(classes, enum), {})

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK to generate bytecode")
    def test_addon_requires_mod_entry_class_and_only_uses_constructor_offsets(self):
        classes = compile_classes({
            "Mods": """
package gregtech.api.enums;
public enum Mods { Thaumcraft, Other; public boolean isModLoaded() { return true; } }
""",
            "GTPPMTEFluidPipe": """
package gtPlusPlus.xmod.gregtech.api.metatileentity.implementations;
public class GTPPMTEFluidPipe { public GTPPMTEFluidPipe(int id, String name) {} }
""",
            "GregtechConduits": """
package gtPlusPlus.xmod.gregtech.registration.gregtech;
import gregtech.api.enums.Mods;
import gtPlusPlus.xmod.gregtech.api.metatileentity.implementations.GTPPMTEFluidPipe;
class GregtechConduits {
    static String material;
    static void run2() {
        if (Mods.Thaumcraft.isModLoaded()) generateNonGTFluidPipes(material, 300, 1, 2);
        if (Mods.Other.isModLoaded()) generateNonGTFluidPipes(material, 400, 1, 2);
        generateNonGTFluidPipes(material, 500, 1, 2);
    }
    static void generateNonGTFluidPipes(String name, int id, int capacity, int heat) {
        new GTPPMTEFluidPipe(id, name);
        new GTPPMTEFluidPipe(id + 3, name);
        new GTPPMTEFluidPipe(capacity, name);
    }
}
""",
        })
        missing = registrations.pipe_ids(classes)
        self.assertEqual(missing[registrations.GTPP_FLUID], {500, 503})
        present = registrations.pipe_ids(classes, installed={"thaumcraft/common/Thaumcraft"})
        self.assertEqual(present[registrations.GTPP_FLUID], {300, 303, 500, 503})

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK to generate bytecode")
    def test_builder_forwarding_and_literal_tiers(self):
        # Generate javac access$... bridges without shipping mod jars.
        sources = {
            "MTECable": """
package gregtech.api.metatileentity.implementations;
public class MTECable { public MTECable(int id) {} }
""",
            "OrePrefixes": """
package gregtech.api.enums;
public enum OrePrefixes { wireGt01, cableGt01 }
""",
            "LoaderMetaPipeEntities": """
package gregtech.loaders.preload;
import gregtech.api.enums.OrePrefixes;
import gregtech.api.metatileentity.implementations.MTECable;
class LoaderMetaPipeEntities {
    static class WireCableBuilder {
        Integer startId;
        Object material;
        boolean disabled;
        private static WireCableBuilder builder() { return new WireCableBuilder(); }
        private WireCableBuilder startId(int id) { startId = id; return this; }
        private WireCableBuilder disableCable() { disabled = true; return this; }
        private void add(OrePrefixes prefix, Object mat, MTECable cable) {}
        private void build() {
            add(OrePrefixes.wireGt01, material, new MTECable(startId + 0));
            if (!disabled) add(OrePrefixes.cableGt01, material, new MTECable(startId + 7));
        }
    }
    void registerWiresAndCables(int variable) {
        WireCableBuilder.builder().startId(810).disableCable().build();
        WireCableBuilder.builder().startId(850).build();
        WireCableBuilder.builder().startId(890 + variable).build();
        WireCableBuilder.builder().startId(920);
    }
    static class Hatch { Hatch(int id, String key, String display, int tier) {} }
    static class Pump { Pump(int id) {} }
    static int blockIdOffset;
    void hatches(int i) {
        new Hatch(610, "key", "name", 6);
        new Hatch(620 + i, "key", "computed", 6);
        new Hatch(630 + i, "key", "computed", i);
        new Pump(blockIdOffset + 1);
        new Pump(blockIdOffset + 17);
        new Pump(777);
    }
}
""",
        }
        classes = compile_classes(sources)
        self.assertEqual(registrations.pipe_ids(classes)[registrations.CABLE], {810, 850, 857})
        hatch = registrations.GT + "$Hatch"
        pump = registrations.GT + "$Pump"
        found, _ = build.scan_registrations(classes.values(), {hatch, pump}, {}, {})
        self.assertEqual([record.ids for record in found[hatch]], [[610]])
        self.assertEqual([record.ids for record in found[pump]], [[777]])


if __name__ == "__main__":
    unittest.main()
