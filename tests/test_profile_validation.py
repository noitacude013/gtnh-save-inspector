"""Regression checks for NBT tag discovery and the profile validation gate."""

import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from gtnh_save_inspector.extractors.schema import extract_machine
from gtnh_save_inspector.machines import registry
from scripts import validate_profile
from scripts.gtnh_schema import classfile, nbt_scan
from tests._build import gzipped
from tests.test_region import build_region


class MiningModuleSchemaTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("javac"), "requires a JDK to generate bytecode")
    def test_static_keys_are_distinct_from_values_and_mutable_fields(self):
        # Non-final tags are emitted as getstatic instead of inline ldc.
        source = """
package net.minecraft.nbt;
class NBTTagCompound {
    void setBoolean(String key, boolean value) {}
    void setString(String key, String value) {}
    boolean getBoolean(String key) { return false; }
}
class Miner {
    static String TAG = "isWhitelisted";
    static String TITLE = "title";
    static String VALUE = "not-a-key";
    static String MUTABLE = "old-key";
    static String CONDITIONAL = System.nanoTime() > 0 ? "first" : "second";
    boolean enabled;
    void setKey(String value) { MUTABLE = value; }
    void saveNBTData(NBTTagCompound tag) {
        tag.setBoolean(TAG, enabled);
        tag.setString("description", VALUE);
        tag.setString(TITLE, "not-a-key-either");
        tag.setBoolean(MUTABLE, enabled);
        tag.setBoolean(CONDITIONAL, enabled);
    }
    void loadNBTData(NBTTagCompound tag) { enabled = tag.getBoolean(TAG); }
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Miner.java"
            path.write_text(source, encoding="utf-8")
            subprocess.run(["javac", "-d", tmp, str(path)], check=True, capture_output=True)
            parsed = classfile.parse_class((Path(tmp) / "net/minecraft/nbt/Miner.class").read_bytes())
        contract = nbt_scan.scan_class(parsed)
        writes = {item.key: item for item in contract.writes}
        self.assertEqual(set(writes), {"isWhitelisted", "description", "title"})
        self.assertEqual(writes["isWhitelisted"].java_field, "enabled")
        self.assertEqual([item.key for item in contract.reads], ["isWhitelisted"])

    def test_profile_mining_modules_inherit_the_filter_tags(self):
        for pack in ("2.8.4", "2.9.0"):
            profile = registry().profile_named(pack)
            for mid in (14007, 14008, 14009):
                with self.subTest(pack=pack, mid=mid):
                    machine = profile.machine_for_id(mid)
                    schema = {spec.key: spec.kind for spec in profile.schema(machine)}
                    self.assertEqual(schema.get("isWhitelisted"), "bool")
                    self.assertEqual(schema.get("whitelist"), "tag")
                    self.assertEqual(schema.get("filter"), "tag" if pack == "2.9.0" else None)
                    te = {"mID": mid, "isWhitelisted": 1, "whitelist": {"Size": 5}}
                    fields = extract_machine(te, machine, profile)
                    self.assertIs(fields["isWhitelisted"], True)
                    self.assertEqual(fields["whitelist"], {"Size": 5})


class ProfileValidationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = Path(tmp.name)
        self.region = self.world / "PERSONAL_DIM_180" / "region"
        self.region.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({
            "Data": {"LevelName": "test"},
            "FML": {"ModList": (10, [{"ModId": "gregtech_nh", "ModVersion": "5.09.51.482"}])},
        }))

    def validate(self, slots, *options):
        (self.region / "r.0.0.mca").write_bytes(build_region(slots))
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = validate_profile.main(["--world", str(self.world), "--dim", "180", *options])
        return result, output.getvalue()

    def test_empty_sample_is_not_success(self):
        for options in ((), ("--strict-ids", "--allow-uncovered")):
            with self.subTest(options=options):
                rc, text = self.validate({0: [{"id": "other:BaseMetaTileEntity", "mID": 15410}]},
                                         *options)
                self.assertEqual(rc, 1)
                self.assertIn("no GregTech tile entities", text)
                self.assertIn("0/0 (n/a)", text)
                self.assertNotIn("100.00%", text)

    def test_limit_counts_only_gt_chunks_and_stops_before_next_region(self):
        (self.region / "r.1.0.mca").write_bytes(b"bad")
        slots = {
            0: [{"id": "other:tank", "mID": 29876}],
            1: [{"mID": 15410, "mProgresstime": 1}, {"mID": 15410, "mProgresstime": 2}],
            2: [{"mID": 29876}],
        }
        rc, text = self.validate(slots, "--strict-ids", "--max-chunks", "1")
        self.assertEqual(rc, 0, text)
        self.assertIn("GTNH 2.8.4", text)
        self.assertIn("tile entities scanned : 2", text)
        self.assertIn("2/2 (100.00%)", text)

    def test_unknown_ids_and_uncovered_keys_have_independent_gates(self):
        rc, text = self.validate({0: [{"mID": 29876, "debugMode": 1}]},
                                 "--strict-ids", "--allow-uncovered")
        self.assertEqual(rc, 1)
        self.assertIn("mID=29876", text)
        slots = {0: [{"mID": 15410, "unknown_test_key": 1}]}
        self.assertEqual(self.validate(slots, "--strict-ids")[0], 1)
        self.assertEqual(self.validate(slots, "--strict-ids", "--allow-uncovered")[0], 0)
        self.assertNotIn("100", validate_profile.coverage_text(172306, 172310))

    def test_unknown_pipe_is_not_counted_as_identified(self):
        slots = {0: [{"id": "BaseMetaPipeEntity", "mID": 29876}]}
        rc, text = self.validate(slots)
        self.assertEqual(rc, 0)
        self.assertIn("identified            : 0 (0.00%)", text)
        self.assertIn("mID=29876", text)
        self.assertEqual(self.validate(slots, "--strict-ids")[0], 1)

    def test_bad_input_does_not_report_coverage(self):
        (self.region / "r.1.0.mca").write_bytes(b"bad")
        rc, text = self.validate({0: [{"mID": 15410, "mProgresstime": 1}]})
        self.assertEqual(rc, 2)
        self.assertIn("r.1.0.mca", text)
        self.assertNotIn("100.00%", text)
        self.assertEqual(self.validate({0: []}, "--max-chunks", "0")[0], 2)

    def test_explicit_profile_wins_over_world_metadata(self):
        rc, text = self.validate({0: [{"mID": 15410}]}, "--pack", "2.9.0")
        self.assertEqual(rc, 0)
        self.assertIn("GTNH 2.9.0", text)
        self.assertIn("0/0 (n/a)", text)


if __name__ == "__main__":
    unittest.main()
