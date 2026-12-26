"""v1.3.5. Validate readings at the NBT, saved snapshot and CLI boundaries."""

import json
import math
from unittest.mock import patch

from gtnh_save_inspector.field_catalog import describe_fields
from gtnh_save_inspector.machines import registry
from tests._build import Raw, gzipped, nbt_root
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


BIGINTS = (
    ("eyeOfHarmonyOutputoutputEU_BigInt", 15410, "outputEU", "2.8.4"),
    ("eyeOfHarmonyOutputusedEU", 15410, "usedEU", "2.8.4"),
    ("stored", 13106, "stored", "2.8.4"),
    ("capacity", 13106, "capacity", "2.8.4"),
    ("powerTally", 15415, "powerTally", "2.8.4"),
    ("totalPowerConsumed", 15411, "totalPowerConsumed", "2.8.4"),
    ("bufferSize", 9504, "euBufferSize", "2.9.0"),
    ("currentEU", 9504, "currentEU", "2.9.0"),
)


def old_capture(path, data, version="1.3.4"):
    data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = version
    if version == "1.3.3":
        for row in data["entries"]:
            for key in ("preview_kinds", "byte_count", "byte_paths"):
                row.pop(key, None)
    path.write_text(json.dumps(data), encoding="utf8")


class ReadingTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "readings"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Test"}}))
        self.a, self.b = self.root / "a.json", self.root / "b.json"
        self.old = self.root / "old.json"

    def place(self, mid, pack="2.8.4", **values):
        tile = dict(id="gregtech:gt.blockmachines", x=1, y=49, z=1, mID=mid, **values)
        self.region.write_bytes(build_region({0: [tile]}))
        self.source = ("--world", self.world, "--profile", pack, "--all")

    def capture(self, path, *args, rc=0):
        return self.result("scan", *self.source, "--strict", "--out", path, *args, rc=rc)

    def diff(self, left, right, *args, rc=0):
        return self.result("diff", "--strict", "--max-changes", 0, "--a", left, "--b", right, *args, rc=rc)

    def test_f08_legacy_byte_fields_vs_untyped_compounds(self):
        for mid, name in ((15410, "mRedstoneSided"), (9320, "mItemsPerSide")):
            with self.subTest(name=name):
                self.place(mid, **{name: Raw(7, b"\xaaE")})
                raw = self.capture(self.a)
                self.assertIn([name], raw["entries"][0]["byte_paths"])
                self.place(mid, **{name: {"hex": "aa45"}})
                obj = self.capture(self.b)
                self.diff(self.a, self.b, rc=1)
                self.diff(self.b, self.a, rc=1)
                self.diff(self.b, self.b)
                self.diff(self.a, self.a)
                old_capture(self.old, raw, "1.3.3")
                self.result("check", "--snapshot", self.old, "--expect", name + '.hex="aa45"', rc=3)
                self.result("check", "--snapshot", self.old, "--expect", f"mID={mid}")
                self.diff(self.old, self.b, rc=3)
                self.diff(self.b, self.old, rc=3)
                old_capture(self.b, obj, "1.3.3")
                self.diff(self.old, self.b, rc=3)
                self.diff(self.a, self.b, rc=3)
        self.place(15410, custom={"hex": "aa45"})
        old_capture(self.old, self.capture(self.a), "1.3.3")
        self.diff(self.old, self.old)

    def test_f08_extra_bytes_with_length_keep_their_type_boundary(self):
        self.place(15410, other=Raw(7, b"\xaa\xbb"))
        raw = self.capture(self.a)
        self.place(15410, other={"length": 2, "hex": "aabb"})
        obj = self.capture(self.b)
        self.assertEqual(raw["entries"][0]["fields"]["extra"], obj["entries"][0]["fields"]["extra"])
        self.diff(self.a, self.b, rc=1)
        old_object = self.root / "old-object.json"
        old_capture(self.old, raw, "1.3.3")
        old_capture(old_object, obj, "1.3.3")
        self.diff(self.old, self.b, rc=3)
        self.diff(self.a, old_object, rc=3)
        self.diff(self.old, old_object, rc=3)

    def test_f09_all_declared_bigint_aliases_reject_invented_zero(self):
        declared = {field["name"] for profile in registry().profiles
                    for machine in profile._by_class.values() if not machine.abstract
                    for field in describe_fields(profile, machine) if field["kind"] == "bigint"}
        self.assertEqual(declared, {name for _, _, name, _ in BIGINTS})
        for key, mid, name, pack in BIGINTS:
            with self.subTest(name=name):
                target = ("--expect", name + "=0")
                self.place(mid, pack, **{key: Raw(7, b"")})
                self.result("check", *self.source, *target, rc=3)
                bad = self.capture(self.b, rc=3)
                self.assertIn(name, bad["entries"][0]["invalid_fields"])
                self.result("check", "--snapshot", self.b, *target, rc=3)
                self.place(mid, pack, **{key: Raw(7, b"\0")})
                self.result("check", *self.source, *target)
                good = self.capture(self.a)
                self.result("check", "--snapshot", self.a, *target)
                self.diff(self.a, self.b, rc=3)
                # Before 1.3.4 the empty byte string and b"\0" emitted
                # identical numeric payloads. Both now require a recapture.
                old_capture(self.old, good, "1.3.3")
                verdict = self.result("check", "--snapshot", self.old, *target, rc=3)
                self.assertIn("legacy_number_unverified", verdict["scope"]["reasons"])
                self.result("check", "--snapshot", self.old, "--where", f"fields.{name}>0",
                            "--expect-count", 0, rc=3)
                self.result("check", "--snapshot", self.old, "--expect", f"mID={mid}")
                self.diff(self.old, self.old, rc=3)
                self.diff(self.old, self.a, rc=3)
                self.diff(self.a, self.old, rc=3)
                self.place(mid, pack, **{key: Raw(7, b"\x01")})
                old_capture(self.old, self.capture(self.a), "1.3.3")
                self.result("check", "--snapshot", self.old, "--expect", name + "=1")

    def test_f10_history_size_comes_from_full_list_including_old_captures(self):
        for n in (0, 8, 9, 10, 19):
            with self.subTest(size=n):
                self.place(9500, "2.9.0", history=(10, [{"id": i, "val": i} for i in range(n)]))
                data = self.capture(self.a)
                fields = data["entries"][0]["fields"]
                self.assertEqual((len(fields["history"]), fields["historySize"]), (min(n, 9), n))
                raw = self.result("dump", "--world", self.world, "--pos", "1,49,1", "--strict")
                self.assertEqual(len(raw["nbt"]["history"]), n)
                fields["historySize"] = min(n, 9)
                old_capture(self.old, data)
                for source in (self.source, ("--snapshot", self.a), ("--snapshot", self.old)):
                    self.result("check", *source, "--expect", "historySize=9", rc=int(n != 9))
                    self.result("check", *source, "--expect", f"historySize={n}")
                    self.result("check", *source, "--where", "historySize>9", "--expect-count", 0, rc=int(n > 9))
                self.diff(self.a, self.old)
                self.assertEqual(json.loads(self.old.read_bytes())["entries"][0]["fields"]["historySize"], min(n, 9))
        data["entries"][0].pop("preview_hashes")
        data["entries"][0].pop("preview_kinds")
        data["entries"][0].pop("preview_count")
        old_capture(self.old, data)
        self.result("check", "--snapshot", self.old, "--expect", "historySize=9", rc=3)

    def test_f10_old_empty_selection_cannot_hide_a_long_history(self):
        self.place(9500, "2.9.0", history=(10, [{"id": i} for i in range(9)]))
        data = self.capture(self.a, "--where", "historySize>9")
        self.result("check", "--snapshot", self.a, "--expect-count", 0)
        old_capture(self.old, data)
        result = self.result("check", "--snapshot", self.old, "--expect-count", 0, rc=3)
        self.assertIn("legacy_filter_unverified", result["scope"]["reasons"])

    def test_f10_numeric_history_arrays_are_sequences_not_stack_lists(self):
        for tag in (11, 12):
            for length in (3, 10):
                self.place(9500, "2.9.0", history=Raw(tag, list(range(length))))
                self.result("check", *self.source, "--expect", f"historySize={length}")
                data = self.capture(self.a)
                data["entries"][0]["fields"]["historySize"] = min(length, 9)
                old_capture(self.old, data)
                self.diff(self.a, self.old)

    def test_f11_native_storage_and_dynamic_keys_have_distinct_paths(self):
        for extra in ({}, {"stored.fluid.a": 73}):
            for i, path in enumerate((self.a, self.b)):
                self.place(13106, stored=Raw(7, bytes([i])), **extra)
                data = self.capture(path)
                fields = data["entries"][0]["fields"]
                self.assertEqual(fields["stored"], i)
                for source in (self.source, ("--snapshot", path)):
                    self.result("check", *source, "--expect", "stored!=0", rc=int(i == 0))
                    if extra:
                        self.result("check", *source, "--expect", "storedEntries.fluid.a=73")
                if extra:
                    fields["stored"] = fields.pop("storedEntries")
                    old_capture(self.old, data)
                    self.result("check", "--snapshot", self.old, "--expect", "stored!=0", rc=3)
                    self.diff(self.old, self.old, rc=3)
            self.diff(self.a, self.b, rc=1)
            self.place(13106, stored=Raw(7, b""), **extra)
            self.result("check", *self.source, "--expect", "stored!=0", rc=3)
            self.capture(self.b, rc=3)
            self.diff(self.a, self.b, rc=3)
        self.place(13106, **{"stored.fluid.a": 73})
        row = self.capture(self.b)["entries"][0]
        self.assertNotIn("stored", row["fields"])
        self.assertEqual(row["fields"]["storedEntries"]["fluid.a"], 73)
        self.place(15410, **{"stored.fluid.a": 73})
        self.result("check", *self.source, "--expect", "stored.fluid.a=73")

    def test_f12_final_tick_never_rounds_to_completion(self):
        for required in (2**53, 2**54, 2**60, 2**63 - 1):
            with self.subTest(required=required):
                self.place(15331, eComputationRequired=Raw(4, required), eComputationRemaining=Raw(4, 1))
                data = self.capture(self.a)
                fields = data["entries"][0]["fields"]
                self.assertEqual(fields["computationProgress"], math.nextafter(1.0, 0.0))
                fields["computationProgress"] = (required - 1) / required
                old_capture(self.old, data)
                for source in (self.source, ("--snapshot", self.a), ("--snapshot", self.old)):
                    self.result("check", *source, "--expect", "computationProgress=1",
                                "--expect", "computationRemaining>0", "--safe-integers", rc=1)
                    self.result("check", *source, "--where", "computationProgress<1", "--expect-count", 0, rc=1)
                    self.result("check", *source, "--expect", "computationRemaining=0", rc=1)
                self.place(15331, eComputationRequired=Raw(4, required), eComputationRemaining=Raw(4, 0))
                self.capture(self.b)
                self.result("check", "--snapshot", self.b, "--expect", "computationProgress=1",
                            "--expect", "computationRemaining=0")
                self.diff(self.a, self.b, "--ignore", "computationRemaining", rc=1)
                self.diff(self.old, self.b, "--ignore", "computationRemaining", rc=1)
        self.place(15331, eComputationRequired=4, eComputationRemaining=3)
        self.result("check", *self.source, "--expect", "computationProgress=0.25")

    def test_f12_first_tick_survives_mixed_float_and_long_input(self):
        for remaining in (Raw(6, 2**53), Raw(4, 2**53)):
            self.place(15331, eComputationRequired=Raw(4, 2**53 + 1), eComputationRemaining=remaining)
            data = self.capture(self.a)
            data["entries"][0]["fields"]["computationProgress"] = 0.0
            old_capture(self.old, data)
            for source in (self.source, ("--snapshot", self.a), ("--snapshot", self.old)):
                self.result("check", *source, "--expect", "computationProgress=0", rc=1)
                self.result("check", *source, "--expect", "computationProgress>0")
        self.place(15331, eComputationRequired=Raw(4, 2**53), eComputationRemaining=Raw(6, 2**53))
        self.result("check", *self.source, "--expect", "computationProgress=0")

    def test_o04_duplicate_count_including_positive_overwrites(self):
        for last, normal in ((1, []), (0, [{"Count": 4}]), (0, [])):
            def repeated_count(chunk):
                data = nbt_root(chunk)
                return data.replace(b"Copy0", b"Count", 1)

            with self.subTest(last=last, normal=normal):
                count = last + (4 if normal else 0)
                with patch("tests.test_region.nbt_root", repeated_count):
                    self.place(40, Inventory=(10, [{"Count": 8, "Copy0": last}, *normal]))
                self.result("check", *self.source, "--expect", f"inventory.itemCount={count}", rc=3)
                self.place(40, Inventory=(10, [{"Count": last}, *normal]))
                data = self.capture(self.a)
                self.result("check", "--snapshot", self.a, "--expect", f"inventory.itemCount={count}")
                old_capture(self.old, data, "1.3.3")
                for rule in (f"inventory.itemCount={count}", "inventory.slotsUsed>=0"):
                    result = self.result("check", "--snapshot", self.old, "--expect", rule, rc=3)
                    self.assertEqual(result["reason"], "legacy_inventory_unverified")
                self.result("check", "--snapshot", self.old, "--expect", "inventory.slots>0")
                self.result("check", "--snapshot", self.old, "--expect", "mID=40")
                self.diff(self.old, self.old, rc=3)
        self.place(40, Inventory=(10, []))
        old_capture(self.old, self.capture(self.a), "1.3.3")
        self.result("check", "--snapshot", self.old, "--expect", "inventory.itemCount=0")

    def test_o05_numeric_arrays_are_not_compound_lists_even_if_empty(self):
        for tag in (9, 11, 12, 7, 3):
            payload = {9: (10, []), 11: [], 12: [], 7: b"", 3: 0}[tag]
            value = Raw(tag, payload)
            with self.subTest(tag=tag):
                self.place(40, Inventory=value)
                for source in (self.source, ("--world", self.world, "--all")):
                    self.result("check", *source, "--machine", 40, "--expect", "inventory.itemCount=0",
                                rc=0 if tag == 9 else 3)

                def replace_list(chunk):
                    chunk["Level"]["TileEntities"] = value
                    return nbt_root(chunk)

                with patch("tests.test_region.nbt_root", replace_list):
                    self.place(40)
                self.result("check", *self.source, "--machine", 40, "--expect-count", 0, rc=0 if tag == 9 else 3)
        self.place(15410, samples=Raw(11, [1, 2]), data=Raw(12, [1, 2**60]))
        doc = self.result("scan", "--world", self.world, "--strict", "--out", self.a)
        self.assertEqual(doc["entries"][0]["fields"]["extra"]["data"], [1, 2**60])
        self.diff(self.a, self.a)

    def test_o05_malformed_scalar_values_do_not_pass_inequality_or_zero_count(self):
        for key, value, target in (
            ("mProgresstime", "0", "progress"), ("mActive", "false", "active"),
            ("mProgresstime", 0.5, "progress"), ("mActive", 0.5, "active"),
            ("mStoredEnergy", "100", "mStoredEnergy"),
            ("mTotalRunTime", 0.5, "totalRun"), ("mLastWorkingTick", 0.5, "lastWorkingTick"),
            ("eyeOfHarmonyOutputusedEU", Raw(6, 1.0), "usedEU"),
            *(("eyeOfHarmonyOutputoutputEU_BigInt", val, "outputEU")
              for val in ("-", "--2", "0.0", "²", (3, [0]), {"value": 0})),
        ):
            with self.subTest(key=key, value=value):
                self.place(15410, **{key: value})
                data = self.capture(self.a, rc=3)
                self.assertIn(target, data["entries"][0]["invalid_fields"])
                expected = "false" if target == "active" else "100" if target == "mStoredEnergy" else "0"
                for source in (self.source, ("--snapshot", self.a)):
                    self.result("check", *source, "--expect", f"{target}!={expected}", rc=3)
                    self.result("check", *source, "--where", f"{target}={expected}", "--expect-count", 0, rc=3)
        for val in ("0", "+0", "-0", Raw(7, b"\0"), 0):
            self.place(15410, mProgresstime=0, mActive=False, eyeOfHarmonyOutputoutputEU_BigInt=val)
            self.result("check", *self.source, "--expect", "progress=0", "--expect", "active=false",
                        "--expect", "outputEU=0")
        self.place(15410, mTotalRunTime="bad", mLastWorkingTick=5)
        result = self.capture(self.a, rc=3)
        self.assertEqual(result["entries"][0]["fields"]["totalRun"], "bad")
        self.assertIn("totalRun", result["entries"][0]["invalid_fields"])

    def test_o05_counter_types_have_the_same_meaning_in_both_writers(self):
        self.place(15410, mTotalRunTime=Raw(6, 3.0), mLastWorkingTick=Raw(6, 2.0), eyeOfHarmonyOutputusedEU=1)
        data = self.capture(self.a)
        old_capture(self.old, data)
        for path in (self.a, self.old):
            self.result("check", "--snapshot", path, "--expect", "usedEU=1",
                        "--expect", "idleSinceStop=1")
        for field, value in (("usedEU", 1.0), ("lastWorkingTick", 1.5), ("totalRun", 2.5)):
            data = json.loads(self.a.read_bytes())
            data["entries"][0]["fields"][field] = value
            old_capture(self.old, data)
            self.result("check", "--snapshot", self.old, "--expect", f"{field}={value}", rc=3)
            self.diff(self.old, self.old, rc=3)

    def test_o05_legacy_static_scalars_and_missing_payload(self):
        for mid, key, public, value in ((15410, "mStoredEnergy", "mStoredEnergy", 100),
                                        (15331, "eComputationRemaining", "computationRemaining", 0)):
            self.place(mid, **{key: value})
            data = self.capture(self.a)
            old_capture(self.old, data)
            target = ("check", "--snapshot", self.old, "--expect", f"{public}!={value}")
            self.result(*target, rc=1)
            data["entries"][0]["fields"][public] = str(value)
            old_capture(self.old, data)
            self.result(*target, rc=3)
            self.diff(self.old, self.old, rc=3)
        data["entries"][0].pop("fields")
        old_capture(self.old, data)
        self.result("check", "--snapshot", self.old, "--expect-count", 1, rc=3)
        self.invoke("check", "--snapshot", self.old, "--expect-count", 1, rc=3)

    def test_o05_old_filters_cannot_prove_discarded_rows_were_numeric(self):
        for key, raw, expression in (("mProgresstime", 1, "progress=0"), ("mActive", True, "active=false"),
                                     ("eyeOfHarmonyOutputusedEU", 1, "usedEU=0"),
                                     ("mProgresstime", 0, "progress>1"),
                                     ("eyeOfHarmonyOutputusedEU", 1, "usedEU>1")):
            for selector in ((), ("--machine", "15410")):
                self.place(15410, **{key: raw})
                data = self.capture(self.a, *selector, "--where", expression)
                self.result("check", "--snapshot", self.a, "--expect-count", 0)
                old_capture(self.old, data)
                verdict = self.result("check", "--snapshot", self.old, "--expect-count", 0, rc=3)
                self.assertIn("legacy_filter_unverified", verdict["scope"]["reasons"])
        # The saved row is enough to verify an equality that dropped nothing.
        self.place(15410, mProgresstime=0)
        old_capture(self.old, self.capture(self.a, "--where", "progress=0"))
        self.result("check", "--snapshot", self.old, "--expect-count", 1)

    def test_f11_o11_legacy_empty_selection_may_hide_a_name_collision(self):
        for mid, pack, field, values in (
                (13106, "2.8.4", "stored.fluid.a=74", {"stored.fluid.a": 73}),
                (1033, "2.9.0", "inventory.itemCount=1", {"Inventory": (10, [{"Count": 3}])})):
            self.place(mid, pack, **values)
            expression = field.replace("stored.", "storedEntries.")
            data = self.capture(self.a, "--where", expression)
            self.result("check", "--snapshot", self.a, "--expect-count", 0)
            scope = data["snapshot"]["meta"]["scope"]
            scope["where"] = [field]
            for key in ("available", "missing", "unresolved"):
                old = scope["selection"].get(key, {})
                if "storedEntries.fluid.a" in old:
                    old["stored.fluid.a"] = old.pop("storedEntries.fluid.a")
            old_capture(self.old, data)
            self.result("check", "--snapshot", self.old, "--expect-count", 0, rc=3)

    def test_o11_coordinates_and_controller_details_are_independent(self):
        for n in (5, 6, 18):
            for i, path in enumerate((self.a, self.b), 1):
                contents = {"x": 1, "y": 7, "z": 11, **{f"a{k}": k for k in range(n - 1)}, "extraData": i}
                self.place(9403, controller=contents)
                data = self.capture(path)
                fields = data["entries"][0]["fields"]
                self.assertEqual(fields["controller"], [1, 7, 11])
                self.assertNotIn("controller.x", fields)
                self.assertNotIn("x", fields["controllerDetails"])
                self.diff(path, path)
            self.diff(self.a, self.b, rc=1)
            self.diff(self.a, self.b, "--ignore", "controllerDetails")
        self.place(9403, controller={"x": 1, "y": 2, "z": 3})
        data = self.capture(self.a)
        self.assertNotIn("controllerDetails", data["entries"][0]["fields"])
        old_capture(self.old, data)
        self.diff(self.old, self.old, rc=3)
        self.result("check", "--snapshot", self.old, "--expect", "mID=9403")

    def test_o11_controller_requires_three_integer_coordinates(self):
        for point in ({"x": 1, "y": 2}, {"x": 1, "y": 2, "z": {"nested": 3}},
                      {"x": 1, "y": 2, "z": "3"}):
            self.place(9403, controller=point)
            doc = self.capture(self.a, rc=3)
            self.assertIn("controller", doc["entries"][0]["invalid_fields"])
            self.result("check", "--snapshot", self.a, "--require-field", "controller", rc=3)
            self.diff(self.a, self.a, rc=3)
        self.place(9403, controller={"x": 0, "y": -1, "z": 0})
        self.assertEqual(self.capture(self.b)["entries"][0]["fields"]["controller"], [0, -1, 0])

    def test_o11_spinmatron_custom_tag_and_native_inventory(self):
        for stacks in ({"Inventory": (10, [{"Count": 14}])}, {}):
            for i, path in enumerate((self.a, self.b), 1):
                self.place(1033, "2.9.0", inventory={"data": {"raw": i}}, **stacks)
                data = self.capture(path)
                fields = data["entries"][0]["fields"]
                self.assertEqual(fields["inventoryData"], {"data": {"raw": i}})
                self.result("check", "--snapshot", path, "--expect", f"inventoryData.data.raw={i}")
                if stacks:
                    self.assertEqual(fields["inventory"]["itemCount"], 14)
                    fields.pop("inventoryData")
                    old_capture(self.old, data)
                    self.diff(self.old, self.old, rc=3)
                else:
                    self.assertNotIn("inventory", fields)
            self.diff(self.a, self.b, rc=1)
            self.diff(self.a, self.b, "--ignore", "inventoryData")
