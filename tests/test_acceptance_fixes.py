"""Regression tests for the acceptance-review defects (B1-B5, M1-M4).

Each test maps to one reviewed issue so a future refactor cannot reintroduce it.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gtnh_save_inspector.core.snapshot import Snapshot
from gtnh_save_inspector.extractors import find_extractor
from gtnh_save_inspector.live.findgame import _GTNH, _candidate
from gtnh_save_inspector.machine_decoders import item_from_tag
from gtnh_save_inspector.machines import (
    registry,
    resolve_machine,
    set_active_profile,
)
from gtnh_save_inspector.live.convert import machine_to_entry

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT / "agents" / "java" / "LiveProbeAgent18.java"


class AgentSourceTest(unittest.TestCase):
    """B1: static guards that the JSON builder cannot regress."""

    def setUp(self):
        self.source = AGENT.read_text(encoding="utf-8")

    def test_fluid_value_returns_object_not_key(self):
        match = re.search(r"static String fluidValue\(Object stack\)\s*\{(.*?)\n    \}",
                          self.source, re.S)
        self.assertIsNotNone(match)
        body = match.group(1)
        self.assertIn('return "{\\"fluid\\":"', body)
        self.assertNotIn("quote(name)", body)

    def test_shutdown_reason_field_name(self):
        self.assertIn('name.equals("lastShutDownReason")', self.source)

    def test_append_fields_keeps_subclass_value(self):
        self.assertIn("fields.putIfAbsent(name, entry)", self.source)
        self.assertNotIn("fields.put(name, entry)", self.source)

    def test_te_json_has_full_class(self):
        self.assertIn('\\"fullClass\\"', self.source)

    def test_parameter_out_is_emitted(self):
        self.assertIn('endsWith("ParameterOut")', self.source)


@unittest.skipUnless(shutil.which("javac") and shutil.which("java"),
                     "no JDK available for the probe smoke test")
class AgentRuntimeTest(unittest.TestCase):
    """B1 / H3 / H4: run the compiled agent's own helpers and check the results."""

    HARNESS = """
public class ProbeLogicHarness {
    static class Fluid {
        public String getName() { return "water"; }
        public String getUnlocalizedName() { return "fluid.tile.water"; }
    }
    static class Stack {
        public long amount = 16000L;
        public Fluid getFluid() { return new Fluid(); }
    }
    static class MTEMultiBlockBase { }
    static class MTEConcreteMulti extends MTEMultiBlockBase { }
    static class MTERecipeMachine { }

    static String call(Class<?> agent, String name, Object argument) throws Exception {
        java.lang.reflect.Method m = agent.getDeclaredMethod(name, Object.class);
        m.setAccessible(true);
        return String.valueOf(m.invoke(null, argument));
    }

    public static void main(String[] args) throws Exception {
        Class<?> agent = Class.forName("LiveProbeAgent18");
        System.out.println("FLUID " + call(agent, "fluidValue", new Stack()));
        System.out.println("MB_MULTI " + call(agent, "isMultiblockClass", new MTEConcreteMulti()));
        System.out.println("MB_MACHINE " + call(agent, "isMultiblockClass", new MTERecipeMachine()));
        java.util.List<String> names = new java.util.ArrayList<String>();
        for (java.lang.reflect.Field f : agent.getDeclaredFields()) {
            if (java.lang.reflect.Modifier.isStatic(f.getModifiers())
                && !java.lang.reflect.Modifier.isFinal(f.getModifiers())) {
                names.add(f.getName());
            }
        }
        java.util.Collections.sort(names);
        StringBuilder builder = new StringBuilder();
        for (String name : names) {
            if (builder.length() > 0) {
                builder.append(',');
            }
            builder.append(name);
        }
        System.out.println("STATICS " + builder);
    }
}
"""

    def _run_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ProbeLogicHarness.java"
            src.write_text(self.HARNESS, encoding="utf-8")
            classes = Path(tmp) / "classes"
            classes.mkdir()
            compile_ = subprocess.run(
                ["javac", "--release", "8", "-d", str(classes), str(AGENT), str(src)],
                capture_output=True, text=True,
            )
            self.assertEqual(compile_.returncode, 0, compile_.stderr)
            result = subprocess.run(
                ["java", "-cp", str(classes), "ProbeLogicHarness"],
                capture_output=True, text=True, check=True,
            )
        lines = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(" ")
            lines[key] = value
        return lines

    def test_fluid_value_is_valid_json(self):
        payload = json.loads('{"mFluid":' + self._run_harness()["FLUID"] + "}")
        self.assertEqual(payload["mFluid"]["fluid"], "water")
        self.assertEqual(payload["mFluid"]["amount"], 16000)

    def test_bundled_agent_notifies_both_readers_when_replaced(self):
        # Exercise the actual dependency used by the GUI and the CLI. No
        # game is involved: null instrumentation gives a no-server sample.
        harness = """
import java.nio.file.*;
public class ProbeExitHarness {
    public static void main(String[] args) throws Exception {
        Path log = Paths.get("shared.jsonl");
        for (String tag : new String[]{"one", "two"}) {
            String flag = "probe.stop." + tag;
            LiveProbeAgent18.agentmain("out=" + log + ";stop=" + flag + ";interval=60000", null);
            long until = System.nanoTime() + 5000000000L;
            while (!Files.readAllLines(log).toString().contains(flag)) {
                if (System.nanoTime() > until) throw new AssertionError("no heartbeat " + tag);
                Thread.sleep(20);
            }
        }
        Path stop = Files.createFile(Paths.get("probe.stop.two"));
        long until = System.nanoTime() + 5000000000L;
        while (Files.exists(stop) || Files.readAllLines(log).size() < 4) {
            if (System.nanoTime() > until) throw new AssertionError("sampler did not stop");
            Thread.sleep(20);
        }
    }
}
"""
        jar = ROOT / "gtnh_save_inspector" / "live" / "agent" / "live-probe-18.jar"
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ProbeExitHarness.java"
            src.write_text(harness, encoding="utf-8")
            subprocess.run(["javac", "--release", "8", "-cp", str(jar), src.name],
                           cwd=tmp, check=True, timeout=30)
            subprocess.run(["java", "-cp", os.pathsep.join((tmp, str(jar))), src.stem],
                           cwd=tmp, check=True, timeout=20)
            lines = (Path(tmp) / "shared.jsonl").read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        self.assertEqual(len(records), 4)
        for name in ("probe.stop.one", "probe.stop.two"):
            self.assertEqual([s["status"] for s in records if s["_session"] == name],
                             ["no-server", "stopped"])

    def test_multiblock_prefilter_classification(self):
        lines = self._run_harness()
        self.assertEqual(lines["MB_MULTI"], "true")
        self.assertEqual(lines["MB_MACHINE"], "false")

    def test_per_attach_state_is_not_static(self):
        # Everything an attach owns lives in Agent18.Session; the only mutable
        # statics left are the session pointer and the JVM-wide caches.
        statics = set(self._run_harness()["STATICS"].split(","))
        self.assertEqual(
            statics,
            {"current", "generationCounter", "running", "inst", "mcClass"},
        )


class ProfilePinningTest(unittest.TestCase):
    """B2/B5: live extraction and id fallback honour the selected profile."""

    def tearDown(self):
        set_active_profile(None)

    def test_live_extraction_respects_pinned_profile(self):
        set_active_profile(registry().profile_named("2.8.4"))
        entry = machine_to_entry({
            "class": "MTEQuantumComputer",
            "mID": 15311,
            "dim": 0, "x": 1, "y": 2, "z": 3,
            "fields": {"wirelessModeEnabled": True, "eAvailableData": 100.0},
        })
        self.assertIn("wirelessModeEnabled", entry["fields"])

    def test_unknown_new_id_uses_profile_names(self):
        machine, _profile = resolve_machine({"mID": 15561})
        self.assertIsNotNone(machine)
        self.assertEqual(machine.label, "SteamGrinder")

    def test_invalid_meta_id_is_not_mapped(self):
        for profile in registry().profiles:
            self.assertNotIn(0, profile._machines)


class ValueNormalisationTest(unittest.TestCase):
    """B3/M1/M2."""

    def tearDown(self):
        set_active_profile(None)

    def test_direction_words_in_strings_are_preserved(self):
        te = {"mID": 15410, "mProgresstime": 1, "mMaxProgresstime": 2,
              "mOwnerName": "North"}
        fields = find_extractor(te).extract(te)
        self.assertEqual(fields["owner"], "North")
        self.assertEqual(fields["mOwnerName"], "North")

    def test_nested_extra_bytes_are_serialisable(self):
        te = {"mID": 15410, "mProgresstime": 1, "mMaxProgresstime": 2,
              "nestedUnknown": {"rawBytes": b"\xde\xad"}}
        fields = find_extractor(te).extract(te)
        json.dumps(fields)  # must not raise TypeError
        snapshot = Snapshot(source="test", world_name="test")
        snapshot.entries.append({"dim": "overworld", "chunk": [0, 0], "pos": [1, 2, 3],
                                 "machine": "MTEEyeOfHarmony", "fields": fields})
        with tempfile.TemporaryDirectory() as tmp:
            snapshot.save(os.path.join(tmp, "snap.json"))

    def test_numeric_item_ids_are_normalised(self):
        self.assertEqual(
            item_from_tag({"id": 7437, "Damage": 2084, "Count": 1}),
            {"id": 7437, "damage": 2084, "count": 1},
        )


class ProcessDiscoveryTest(unittest.TestCase):
    """B4: 2.9.0 launchers no longer contain the pack name."""

    COMMAND = ('"C:\\Java\\bin\\javaw.exe" -Djava.system.class.loader='
               'com.gtnewhorizons.retrofuturabootstrap.RfbSystemClassLoader '
               '-Dminecraft.client.jar=C:\\inst\\.minecraft\\versions\\myworld\\client.jar '
               '--gameDir C:\\inst\\minecraft')

    def test_retrofutura_process_is_detected(self):
        self.assertIsNotNone(_GTNH.search(self.COMMAND))

    def test_instance_name_is_parsed(self):
        command = ('"C:\\Java\\bin\\javaw.exe" '
                   '-Djava.system.class.loader=com.gtnewhorizons.retrofuturabootstrap.RfbSystemClassLoader '
                   '--version "GT New Horizons 2.9.0" '
                   '-Dminecraft.client.jar="C:\\inst\\.minecraft\\versions\\x\\2.9.0.jar" '
                   '--gameDir C:\\inst\\minecraft')
        candidate = _candidate(1, 8 * 1024 * 1024, command)
        self.assertEqual(candidate["instance"], "GT New Horizons 2.9.0")


class ContainerSchemaTest(unittest.TestCase):
    """M3: nested compounds must not become top-level keys."""

    def test_pcb_factory_coordinates_are_nested(self):
        profile = registry().profile_named("2.9.0")
        record = profile._classes["gregtech/common/tileentities/machines/multi/pcb/MTEPCBFactory"]
        writes = {write["key"]: write for write in record["nbt"]["writes"]}
        for key in ("x", "y", "z"):
            self.assertEqual(writes[key].get("container"), "mBioChamber", key)
        self.assertNotIn("s", writes)

    def test_te_schema_has_no_item_list_internals(self):
        profile = registry().profile_named("2.9.0")
        common = profile._te_schema["gregtech/api/metatileentity/CommonBaseMetaTileEntity"]
        keys = {write["key"]: write.get("container") for write in common["writes"]}
        # Either form means "inside a container", never a top-level key.
        self.assertIn(keys.get("IntSlot"), ("<nested>", "<list>"))
        self.assertIn(keys.get("Count"), ("<nested>", "<list>"))


class FlagshipDecoderTest(unittest.TestCase):
    """M4: 2.9.0 flagship multiblocks expose readable aliases end-to-end."""

    def _extract(self, label, te):
        profile = registry().profile_named("2.9.0")
        machine = profile.machine_for_class(label)
        self.assertIsNotNone(machine, label)
        self.assertTrue(machine.ids, label)
        te = dict(te)
        te.setdefault("mID", machine.ids[0])
        te.setdefault("x", 0)
        te.setdefault("y", 64)
        te.setdefault("z", 0)
        te.setdefault("mProgresstime", 1)
        te.setdefault("mMaxProgresstime", 2)
        return find_extractor(te).extract(te)

    def test_pcb_factory_coordinates(self):
        fields = self._extract("MTEPCBFactory", {
            "mBioChamber": {"x": 3, "y": 70, "z": 9},
            "mCoolingTower": {"x": 5, "y": 71, "z": 9},
        })
        self.assertEqual(fields["bioChamber"], [3, 70, 9])
        self.assertEqual(fields["coolingTower"], [5, 71, 9])
        self.assertNotIn("mBioChamber.x", fields)

    def test_forge_of_gods_upgrades(self):
        fields = self._extract("MTEForgeOfGods", {
            "starFuelStored": 1000,
            "batterySize": 500000,
            "1storedUpgradeItem": {"id": 7437, "Damage": 1, "Count": 4},
            "1stacksizeOfStoredUpgradeItems": 4,
        })
        self.assertEqual(fields["stellarFuel"], 1000)
        self.assertEqual(fields["batteryCapacity"], 500000)
        self.assertEqual(fields["upgrades"]["1"]["count"], 4)
        self.assertEqual(fields["upgrades"]["1"]["item"]["id"], 7437)
        self.assertNotIn("*", fields["upgrades"])

    def test_exo_foundry_modules(self):
        fields = self._extract("MTEExoFoundry", {
            "multiTier": 3, "module1OR": 1, "module2OR": 0, "module3OR": 1,
        })
        self.assertEqual(fields["tier"], 3)
        self.assertEqual(sorted(fields["activeModules"]), ["module1OR", "module3OR"])

    def test_adv_ass_line_progress_array(self):
        fields = self._extract("MTEAdvAssLine", {
            "mProgressTimeArray0": 5, "mProgressTimeArray1": 6,
            "mCurrentRecipe": {"id": "x"},
        })
        self.assertEqual(fields["progressTimes"]["mProgressTimeArray0"], 5)
        self.assertNotIn("mProgressTimeArray*", fields["progressTimes"])
        self.assertIn("currentRecipe", fields)

    def test_bec_node_and_storage(self):
        fields = self._extract("MTEBECIONode", {
            "naniteCount": 5, "nanite0": {"x": 1}, "required": 10, "consumed": 3,
        })
        self.assertEqual(fields["nanites"]["nanite0"], {"x": 1})
        self.assertNotIn("nanite*", fields["nanites"])
        storage = self._extract("MTEBECStorage", {"condensate": [{"id": 1}]})
        self.assertIn("condensateStacks", storage)

    def test_nanochip_and_drone_centre(self):
        fields = self._extract("MTENanochipAssemblyComplex", {
            "matrixPortion": 50, "euBuffer": 10, "history": [1, 2, 3],
        })
        self.assertEqual(fields["matrixPowerPortion"], 50)
        self.assertEqual(fields["historySize"], 3)
        drone = self._extract("MTEDroneCentre", {
            "Group": [1], "size": 2, "productionData": {"a": 1},
        })
        self.assertEqual(drone["droneGroups"], [1])
        self.assertEqual(drone["productionSize"], 2)
        self.assertEqual(drone["productionRecords"], {"a": 1})

    def test_power_substation_aliases(self):
        fields = self._extract("MTEPowerSubStation", {
            "mAverageEuUsage": 100, "mBatteryCapacity": 200, "mIsOutputtingPower": 1,
        })
        self.assertEqual(fields["averageEuUsage"], 100)
        self.assertTrue(fields["outputtingPower"])


if __name__ == "__main__":
    unittest.main()
