"""Inventory, elapsed time and numeric equality in the CLI and stored evidence."""

import json

from tests._build import Raw, gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class MeasurementTest(CommandTest):
    def setUp(self):
        super().setUp()
        folder = self.root / "world"
        self.region = folder / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (folder / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Measurements"}}))
        self.source = ("--world", folder, "--profile", "2.8.4", "--all")
        self.a, self.b = self.root / "a.json", self.root / "b.json"

    def capture(self, path, tile, rc=0):
        self.region.write_bytes(build_region({0: [tile]}))
        result = self.result("scan", *self.source, "--strict", "--out", path, rc=rc)
        self.assertEqual(result["count"], 1)
        return result["entries"][0]

    def compare(self, *flags, rc=0):
        return self.result("diff", "--a", self.a, "--b", self.b, "--strict", "--max-changes", 0,
                           *flags, rc=rc)

    def test_a08_invalid_or_non_integral_counts_never_prove_empty_inventory(self):
        hatch = TILE_ENTITIES[1]
        self.capture(self.a, dict(hatch, Inventory=(10, [{"Count": 0}])))
        for inventory in ((10, [{"Count": x}]) for x in
                          (float("nan"), float("inf"), -1, 0.5, "8", 1e30)):
            with self.subTest(inventory=inventory):
                self._unreadable_inventory(inventory)
        for inventory in ((10, [{"id": 4}]), (3, [8]), "invalid"):
            self._unreadable_inventory(inventory)

    def _unreadable_inventory(self, inventory):
        tile = dict(TILE_ENTITIES[1], Inventory=inventory,
                    inventory={"slots": 1, "slotsUsed": 0, "itemCount": 0})
        row = self.capture(self.b, tile, rc=3)
        for key in ("itemCount", "slotsUsed"):
            self.assertIsNone(row["fields"]["inventory"][key])
            self.assertIn("inventory." + key, row["invalid_fields"])
        for source in (self.source, ("--snapshot", self.b)):
            verdict = self.result("check", *source, "--expect", "inventory.itemCount=0", rc=3)
            self.assertEqual(verdict["status"], "INCONCLUSIVE")
            self.result("check", *source, "--where", "inventory.itemCount>0", "--expect-count", 0, rc=3)
        self.compare(rc=3)

    def test_a08_integer_double_byte_and_real_empty_stacks(self):
        self.capture(self.a, dict(TILE_ENTITIES[1], Inventory=(10, [{"Count": 0}])))
        for count in (8.0, 8, Raw(1, 8), Raw(4, 8)):
            tile = dict(TILE_ENTITIES[1], Inventory=(10, [{"Count": count}]),
                        inventory={"slots": 1, "slotsUsed": 0, "itemCount": 0})
            row = self.capture(self.b, tile)
            self.assertEqual(row["fields"]["inventory"], {"slots": 1, "slotsUsed": 1, "itemCount": 8})
            for source in (self.source, ("--snapshot", self.b)):
                self.result("check", *source, "--expect", "inventory.itemCount=0", rc=1)
                self.result("check", *source, "--expect", "inventory.itemCount=8")
            self.compare(rc=1)
        for stacks in ([], [{}], [{"Count": 0}]):
            self.capture(self.b, dict(TILE_ENTITIES[1], Inventory=(10, stacks)))
            self.result("check", "--snapshot", self.b, "--expect", "inventory.itemCount=0")

    def test_a08_a09_legacy_offline_summary_cannot_prove_which_inventory_was_read(self):
        self.capture(self.a, dict(TILE_ENTITIES[1], Inventory=(10, [{}, {"Count": 8}])))
        for count in (8, 0):
            doc = json.loads(self.a.read_bytes())
            doc["tool_version"] = doc["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.2"
            doc["entries"][0]["fields"]["inventory"].update(itemCount=count, slotsUsed=int(bool(count)))
            self.b.write_text(json.dumps(doc), encoding="utf8")
            check = ("check", "--snapshot", self.b, "--expect-count", 1)
            # A lowercase summary can replace the actual Inventory list,
            # so it proves neither the slot count nor a quantity lower bound.
            self.result(*check, "--expect", "inventory.slots=2", rc=3)
            self.result(*check, "--expect", "fields.inventory.itemCount=0", rc=3)
            self.result(*check, "--expect", "inventory.itemCount=8", rc=3)
            self.result(*check, "--require-field", "inventory.slotsUsed", rc=3)
            self.result("check", "--snapshot", self.b, "--where", "inventory.itemCount>8",
                        "--expect-count", 0, rc=3)
            if count:
                for op in (">0", "!=0", ">=8"):
                    verdict = self.result(*check, "--expect", "inventory.itemCount" + op, rc=3)
                    self.assertEqual(verdict["reason"], "legacy_inventory_unverified")
            self.compare(rc=3)

    def test_a10_mixed_counter_duration_is_exact_before_and_after_replay(self):
        base = 1 << 60
        for path, step in ((self.a, 1), (self.b, 2)):
            tile = dict(TILE_ENTITIES[0], mTotalRunTime=Raw(4, base + step),
                        mLastWorkingTick=float(base))
            row = self.capture(path, tile)
            self.assertEqual(row["fields"]["idleSinceStop"], step)
            for source in (self.source, ("--snapshot", path)):
                self.result("check", *source, "--expect", "idleSinceStop=0", rc=1)
                self.result("check", *source, "--expect", f"idleSinceStop={step}")
        delta = self.compare("--ignore", "totalRun", rc=1)["changes"][0]["fields"]
        self.assertEqual(delta["idleSinceStop"], {"before": 1, "after": 2, "delta": 1})
        for path in (self.a, self.b):
            doc = json.loads(path.read_bytes())
            doc["tool_version"] = doc["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.2"
            doc["entries"][0]["fields"]["idleSinceStop"] = 0.0
            path.write_text(json.dumps(doc), encoding="utf8")
            self.result("check", "--snapshot", path, "--expect", "idleSinceStop=0", rc=1)
            self.assertEqual(json.loads(path.read_bytes())["entries"][0]["fields"]["idleSinceStop"], 0)
        self.compare("--ignore", "totalRun", rc=1)

    def test_a10_unrepresentable_fraction_is_not_an_integral_duration(self):
        tile = dict(TILE_ENTITIES[0], mTotalRunTime=Raw(4, (1 << 60) + 1), mLastWorkingTick=0.5)
        row = self.capture(self.a, tile, rc=3)
        self.assertIn("idleSinceStop", row["invalid_fields"])
        self.result("check", *self.source, "--expect", "idleSinceStop=1152921504606846976", rc=3)

    def test_a15_outside_long_range_diff_and_predicates_share_decimal_semantics(self):
        self.capture(self.a, TILE_ENTITIES[0])
        # Exercise the decimal/float contract on a double field. outputEU
        # is an exact BigInteger and must reject floating point encodings.
        template = json.loads(self.a.read_bytes())
        exact, decimal = 1 << 63, 9223372036854776000
        def write(path, value):
            template["entries"][0]["fields"].update(pityChance=value, gauge={"energy": value})
            path.write_text(json.dumps(template), encoding="utf8")
        for value, expected in ((exact, exact), (decimal, decimal), (float(exact), decimal)):
            write(self.a, value)
            for field in ("pityChance", "gauge.energy"):
                for threshold in (exact, decimal):
                    check = ("check", "--snapshot", self.a)
                    expression = f"{field}={threshold}"
                    self.result(*check, "--expect", expression, rc=int(threshold != expected))
                    self.result(*check, "--where", expression, "--expect-count", int(threshold == expected))
        write(self.a, exact)
        write(self.b, float(exact))
        fields = self.compare(rc=1)["changes"][0]["fields"]
        self.assertEqual(fields["pityChance"]["delta"], 192)
        self.assertIn("gauge", fields)
        self.compare("--ignore", "pityChance", rc=1)
        write(self.a, decimal)
        self.compare()
        write(self.a, float(exact))
        write(self.b, exact)
        self.assertEqual(self.compare(rc=1)["changes"][0]["fields"]["pityChance"]["delta"], -192)
        write(self.a, float(1 << 60))
        write(self.b, 1 << 60)
        self.compare()

    def test_a15_big_integer_preserves_digits_and_rejects_float_encodings(self):
        self.capture(self.a, TILE_ENTITIES[0])
        template = json.loads(self.a.read_bytes())
        for path, number in ((self.a, 1 << 63), (self.b, 9223372036854776000)):
            template["entries"][0]["fields"]["outputEU"] = number
            path.write_text(json.dumps(template), encoding="utf8")
            self.result("check", "--snapshot", path, "--expect", f"outputEU={number}")
            self.result("check", "--snapshot", path, "--expect", f"outputEU={number + 1}", rc=1)
        fields = self.compare(rc=1)["changes"][0]["fields"]
        self.assertEqual(fields["outputEU"]["delta"], 192)
        for value in (1.0, float(1 << 60), float(1 << 63)):
            template["entries"][0]["fields"]["outputEU"] = value
            self.b.write_text(json.dumps(template), encoding="utf8")
            self.result("check", "--snapshot", self.b, "--expect", f"outputEU={value}", rc=3)
            self.result("check", "--snapshot", self.b, "--where", "outputEU=0",
                        "--expect-count", 0, rc=3)
            self.compare(rc=3)

    def test_a15_sort_orders_the_same_numeric_values_as_check(self):
        plugin = self.root / "power.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Power(Extractor):
    name = "Power"
    priority = 1
    def matches(self, te): return True
    def extract(self, te):
        return {"power": (1 << 63) + 1 if te["x"] == 1 else float(1 << 63)}
""", encoding="utf8")
        self.region.write_bytes(build_region({0: [TILE_ENTITIES[0], dict(TILE_ENTITIES[0], x=2)]}))
        result = self.result("--plugin", plugin, "scan", *self.source, "--sort", "power", "--out", self.a)
        self.assertEqual([e["pos"][0] for e in result["entries"]], [2, 1])
        self.result("check", "--snapshot", self.a, "--where", "power>9223372036854775809",
                    "--expect-count", 1)
