"""Observation invariants. Expected outcomes come from native NBT and field kinds."""

from __future__ import annotations

import json
import unittest
from urllib.parse import unquote

from gtnh_save_inspector.core.observations import validate_entry
from gtnh_save_inspector.field_catalog import describe_fields
from gtnh_save_inspector.filters import evaluate_rule, parse_where, resolve_field
from gtnh_save_inspector.machines import registry
from tests._build import Raw, gzipped
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class SchemaContractTest(unittest.TestCase):
    def test_alternative_field_domains_still_require_a_compatible_operand(self):
        from gtnh_save_inspector.field_catalog import incompatible_operands
        for pack in ("2.8.4", "2.9.0", None):
            # Across machine families mode can be text or a number. A
            # fallback upgrade count can share its name with an item map.
            for term in ("mode=1", "mode=normal", "upgrades=1", "stored=42"):
                self.assertEqual(incompatible_operands([parse_where(term)], profile=pack), [])
            for term in ("mode=true", "upgrades=false", 'upgrades="1"', "stored=false"):
                rule = parse_where(term)
                self.assertEqual(incompatible_operands([rule], profile=pack), [rule[0]])

    def test_every_public_numeric_and_boolean_measurement_rejects_wrong_shapes(self):
        # Exercise both declared fields and decoder-produced names. The
        # negative row contains *no* scalar. A list, a compound or text must
        # never pass just because it compares unequal to a numeric operand.
        numeric = {"byte", "short", "int", "long", "bigint", "double", "float", "bool"}
        observed = set()
        for profile in registry().profiles:
            for machine in profile._by_class.values():
                if machine.abstract:
                    continue
                fields = {item["name"]: item["kind"] for item in describe_fields(profile, machine)
                          if item["kind"] in numeric}
                observed.update(fields)
                for value in ({}, [], "0"):
                    row = {"machine": machine.label, "fields": dict.fromkeys(fields, value)}
                    validate_entry(row, profile=profile, machine=machine)
                    missing = set(fields) - {unquote(p) for p in row.get("invalid_fields", ())}
                    if isinstance(value, str):
                        # Forge also serializes stack IDs as registry names.
                        missing = {key for key in missing if not key.endswith(".id")}
                    self.assertFalse(missing, (profile.pack, machine.label, value, missing))
                # Real zeros, including False, are usable readings.
                good = {name: False if kind == "bool" else 0 for name, kind in fields.items()}
                if "computationProgress" in good:
                    good.update(computationRequired=1, computationRemaining=1)
                row = {"machine": machine.label, "fields": good}
                validate_entry(row, profile=profile, machine=machine)
                self.assertFalse(row.get("invalid_fields"),
                                 (profile.pack, machine.label, row.get("invalid_fields")))
        self.assertTrue({"outputItems", "outputFluids", "historySize", "productionSize",
                         "availableComputation", "active", "mStoredEnergy"} <= observed)

    def test_plugin_fields_do_not_borrow_an_unrelated_schema(self):
        row = {"extractor": "Custom", "machine": "MTEEyeOfHarmony", "fields": {"outputItems": "0"}}
        validate_entry(row, profile="2.8.4")
        self.assertTrue(evaluate_rule(row, parse_where('outputItems="0"')))
        with self.assertRaises(ValueError):
            evaluate_rule(row, parse_where("outputItems!=0"))


class EvidencePathsTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "evidence"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Contract"}}))
        self.snapshot = self.root / "capture.json"
        self.other = self.root / "reloaded.json"

    def place(self, mid=15410, pack="2.8.4", **fields):
        tile = dict(id="gregtech:gt.blockmachines", x=1, y=49, z=1, **fields)
        if mid is not None:
            tile["mID"] = mid
        self.region.write_bytes(build_region({0: [tile]}))
        self.source = ("--world", self.world, "--profile", pack, "--all")

    def capture(self, *flags, rc=0):
        return self.result("scan", *self.source, "--out", self.snapshot, "--strict", *flags, rc=rc)

    def test_output_counters_on_both_sides_of_the_preview_limit(self):
        prefix = "eyeOfHarmonyOutput"
        for container, counter, public in (("itemOutput", "numberOfItems", "outputItems"),
                                           ("fluidOutput", "numberOfFluids", "outputFluids")):
            for width in (0, 9):
                for tag in (Raw(4, 0), "0", 0.5):
                    data = {"a" + str(i): 1 for i in range(width)}
                    data[prefix + counter] = tag
                    valid = isinstance(tag, Raw)
                    self.place(**{prefix + container: data})
                    result = self.capture(rc=0 if valid else 3)
                    if not valid:
                        self.assertIn(public, result["entries"][0]["invalid_fields"])
                    for src in (self.source, ("--snapshot", self.snapshot)):
                        for name in (public, "fields." + public):
                            self.result("check", *src, "--expect", name + "!=0", rc=1 if valid else 3)
                            self.result("check", *src, "--where", name + "=0", "--expect-count", 0,
                                        rc=1 if valid else 3)
                        self.result("check", *src, "--expect", public + "=0", rc=0 if valid else 3)
                    self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--strict",
                                "--max-changes", 0, rc=0 if valid else 3)

    def test_wrong_sibling_key_is_never_an_item_count(self):
        self.place(eyeOfHarmonyOutputitemOutput={"numberOfFluids": 8})
        self.capture()
        for source in (self.source, ("--snapshot", self.snapshot)):
            self.result("check", *source, "--expect", "outputItems=8", rc=3)
            self.result("check", *source, "--expect", "itemOutput.numberOfFluids=8")
        self.place(eyeOfHarmonyOutputfluidOutput={"numberOfItems": 7, "numberOfFluids": 3})
        self.result("check", *self.source, "--expect", "outputFluids=3")

    def test_indexed_compound_counters_validate_before_clipping_and_after_reload(self):
        for pack in ("2.8.4", "2.9.0"):
            for mid, parent, member in ((10503, "eDATA", "qX0"), (15415, "inputPlasmas", "0fluidAmount")):
                path = parent + "." + member
                for value in (1, 0.5, "1"):
                    ok = type(value) is int
                    self.place(mid, pack, **{parent: {member: value}})
                    data = self.capture(rc=0 if ok else 3)
                    for src in (self.source, ("--snapshot", self.snapshot)):
                        self.result("check", *src, "--expect", path + "=" + json.dumps(value), rc=0 if ok else 3)
                        self.result("check", *src, "--where", path + "=0", "--expect-count", 0, rc=0 if ok else 3)
                    # Old writers recorded no invalid_fields marker. The reader
                    # must also check a nested member by itself.
                    row = data["entries"][0]
                    row.pop("invalid_fields", None)
                    row["fields"].pop(path, None)
                    self.other.write_text(json.dumps(data), encoding="utf-8")
                    self.result("check", "--snapshot", self.other, "--expect", path + "=" + json.dumps(value),
                                rc=0 if ok else 3)
                    many = {"a" + str(i): 0 for i in range(9)}
                    self.place(mid, pack, **{parent: {**many, member: value}})
                    self.capture(rc=0 if ok else 3)
                    self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--strict",
                                "--max-changes", 0, rc=0 if ok else 3)

    def test_registry_ids_allow_text_with_and_without_matching_machines(self):
        for mid, tag in ((80, "lockedItem"), (12735, "Type"), (9416, "itemStack"), (14201, "weaponCache")):
            for present in (True, False):
                stock = {"id": "minecraft:stone", "Count": 1, "Damage": 0}
                if present:
                    self.place(mid, **{tag: stock})
                else:
                    self.place()
                self.capture()
                for src in (self.source, ("--snapshot", self.snapshot)):
                    self.result("check", *src, "--mte", mid, "--where", tag + ".id=minecraft:stone",
                                "--expect-count", int(present))
                    if not present:
                        self.result("check", *src, "--mte", mid, "--where", tag + ".id=true",
                                    "--expect-count", 0, rc=3)

    def test_specificity_of_exact_and_wildcard_keys(self):
        for tag in ({}, {"upgrade0": 1}):
            self.place(15411, upgrades=tag, upgrade0=1)
            fields = self.capture()["entries"][0]["fields"]
            self.assertEqual(fields["upgrades"], tag)
            self.assertEqual(fields["upgrade*"], {"upgrade0": True})
        self.place(15411, upgrades={}, upgrade0=2)
        self.capture(rc=3)
        self.place(12791, "2.9.0", fuels8="x", fuelsamount8=0.5, burnedfuels8="y", burnedfuelsamount8=1.5)
        self.capture()
        for src in (self.source, ("--snapshot", self.snapshot)):
            self.result("check", *src, "--expect", "fuels*.fuels8=x", "--expect", "burnedfuels*.burnedfuels8=y",
                        "--expect", "fuelsamount*.fuelsamount8=0.5",
                        "--expect", "burnedfuelsamount*.burnedfuelsamount8=1.5")

    def test_numbered_dynamic_counters_and_decoded_names(self):
        for mid, key, public in (
            (15410, "1stackSize", "*stackSize.1stackSize"),
            (15410, "5fluidAmount", "*fluidAmount.5fluidAmount"),
            (15411, "costPaid0", "costPaid*.costPaid0"),
            (15411, "8stacksizeOfStoredUpgradeItems", "upgrades.8.count"),
            (349, "eData8", "eData*.eData8"),
            (3015, "VALUE8", "VALUE*.VALUE8"),
            (3014, "KEY8", "KEY*.KEY8"),
            (15548, "oreOutputAmount8", "oreOutputAmount*.oreOutputAmount8"),
            (15757, "nanite8", "nanites.nanite8"),
        ):
            for value in (1, 0.5, "1"):
                ok = type(value) is int
                self.place(mid, "2.8.4" if mid in (15410, 15411) else "2.9.0", **{key: value})
                data = self.capture(rc=0 if ok else 3)
                for src in (self.source, ("--snapshot", self.snapshot)):
                    self.result("check", *src, "--expect", public + "=" + json.dumps(value), rc=0 if ok else 3)
                if ok:
                    row = data["entries"][0]
                    node = row["fields"]
                    *parts, child = public.split(".")
                    for part in parts:
                        node = node[part]
                    node[child] = "1"
                    self.other.write_text(json.dumps(data), encoding="utf-8")
                    self.result("check", "--snapshot", self.other, "--expect", public + '="1"', rc=3)
        for tail, code in ((17, 0), (0.5, 3), ("17", 3)):
            self.place(15411, **{"costPaid" + str(i): i if i < 16 else tail for i in range(17)})
            self.capture(rc=code)
            self.result("diff", "--a", self.snapshot, "--b", self.snapshot, "--max-changes", 0, rc=code)

    def test_saved_history_length_cannot_contradict_the_list(self):
        for length in (3, 19):
            self.place(9500, "2.9.0", history=(10, [{"id": i} for i in range(length)]))
            data = self.capture()
            self.result("check", "--snapshot", self.snapshot, "--expect", f"historySize={length}")
            data["entries"][0]["fields"]["historySize"] = 9
            self.other.write_text(json.dumps(data), encoding="utf-8")
            self.result("check", "--snapshot", self.other, "--expect", "historySize=9", rc=3)
            self.result("diff", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=3)

    def test_same_validation_on_old_and_current_snapshot_even_when_markers_are_absent(self):
        self.place(eyeOfHarmonyOutputitemOutput={"numberOfItems": 0})
        doc = self.capture()
        for version in (doc["tool_version"], "1.3.5", "1.3.4"):
            doc["tool_version"] = doc["snapshot"]["meta"]["scope"]["tool_version"] = version
            for counter in ("0", 0.25, True, 42, {"value": 0}, [0]):
                doc["entries"][0]["fields"]["outputItems"] = counter
                self.other.write_text(json.dumps(doc), encoding="utf-8")
                self.result("check", "--snapshot", self.other, "--expect", "outputItems!=0", rc=3)
                self.result("check", "--snapshot", self.other, "--where", "outputItems=0",
                            "--expect-count", 0, rc=3)
                self.result("diff", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=3)
            doc["entries"][0]["fields"]["outputItems"] = 0
            self.other.write_text(json.dumps(doc), encoding="utf-8")
            self.result("check", "--snapshot", self.other, "--expect", "outputItems=0")

    def test_legacy_filtered_zero_lacks_evidence_about_discarded_measurements(self):
        self.place(eyeOfHarmonyOutputitemOutput={"numberOfItems": 1})
        data = self.capture("--where", "outputItems=0")
        self.result("check", "--snapshot", self.snapshot, "--expect-count", 0)
        data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        self.other.write_text(json.dumps(data), encoding="utf-8")
        result = self.result("check", "--snapshot", self.other, "--expect-count", 0, rc=3)
        self.assertIn("legacy_filter_unverified", result["scope"]["reasons"])
        self.place(mProgresstime=1)
        data = self.capture("--where", "progress=0")
        data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        self.other.write_text(json.dumps(data), encoding="utf-8")
        self.result("check", "--snapshot", self.other, "--expect-count", 0)

    def test_malformed_flags_and_nonboolean_values(self):
        for value, rc in ((0, 1), (1, 0), (2, 3), (-1, 3), (0.5, 3), ("true", 3)):
            self.place(eyeOfHarmonyOutputrecipeRunning=value)
            self.capture(rc=3 if rc == 3 else 0)
            for src in (self.source, ("--snapshot", self.snapshot)):
                self.result("check", *src, "--expect", "recipeRunning=true", rc=rc)
                self.result("check", *src, "--where", "recipeRunning=false", "--expect-count", 0, rc=rc)

    def test_empty_selection_uses_common_domains_without_a_specific_class(self):
        self.place()
        self.capture()
        for selector in ((), ("--machine", "multiblock"), ("--machine", 15410)):
            for src in (self.source, ("--snapshot", self.snapshot)):
                for term in ("progress=false", "active=1", 'progress="0"', "owner=2",
                             "progress>0", "active=false"):
                    expected = 0 if term in ("progress>0", "active=false") else 3
                    self.result("check", *src, *selector, "--pos", "2,49,1", "--where", term,
                                "--expect-count", 0, rc=expected)

    def test_container_predicates_cannot_certify_absence_with_or_without_rows(self):
        self.place(mProgresstime=1)
        self.capture()
        for src in (self.source, ("--snapshot", self.snapshot)):
            for pos in ("1,49,1", "2,49,1"):
                for term in ('pos="1,49,1"', 'chunk="0,0"', "fields=1", "extra!=false",
                             "machineIds=15410", 'fields.machineIds="15410"', "inventory!=0"):
                    with self.subTest(src=src, pos=pos, term=term):
                        self.result("check", *src, "--pos", pos, "--where", term, "--expect-count", 0, rc=3)
            for term in ("pos>0", "machineIds>5", "inventory>3", "fields.inventory.slots=false"):
                self.result("check", *src, "--pos", "2,49,1", "--where", term, "--expect-count", 0, rc=3)
            self.error("check", *src, "--where", "pos>0", "--expect-count", 0)
            self.result("check", *src, "--pos", "1,49,1", "--where", "mID=15410", "--expect-count", 1)
            for term in ("inventory.slotsUsed>0", "inventory.itemCount>0", "fields.inventory.slots=0"):
                self.result("check", *src, "--pos", "2,49,1", "--where", term, "--expect-count", 0)
                self.result("check", *src, "--pos", "1,49,1", "--where", term, "--expect-count", 0, rc=3)

    def test_old_filter_cannot_certify_absence_after_comparing_a_collection(self):
        self.place(mProgresstime=1)
        for term, rc in (('pos="1,49,1"', 3), ("fields=1", 3), ("machineIds=15410", 3),
                         ('fields.machineIds="15410"', 3), ("progress>100", 0), ("mID=40", 0)):
            data = self.capture("--where", "progress>100")
            scope = data["snapshot"]["meta"]["scope"]
            data["tool_version"] = scope["tool_version"] = "1.3.5"
            # A 1.3.5 scan marked the collection available before removing
            # the row. Reproduce its recorded selection, including counts.
            key = parse_where(term)[0]
            scope["where"] = [term]
            scope["selection"] = {"candidates": 1, "available": {key: 1}, "missing": {key: 0}}
            self.other.write_text(json.dumps(data), encoding="utf-8")
            result = self.result("check", "--snapshot", self.other, "--expect-count", 0, rc=rc)
            if rc:
                self.assertIn("legacy_filter_unverified", result["scope"]["reasons"])
            self.result("diff", "--strict", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=rc)

    def test_native_collection_guards_cover_fallback_metadata_and_decoder_paths(self):
        samples = (
            (31871, {"mProgresstime": 1, "mMaxProgresstime": 3, "stored.fluid.a": 2, "mFoo": "value",
                     "mOtherUpgrades": 1, "mRedstoneSided": Raw(7, b"AB")},
             ("stored", "extra", "redstoneSided", "byte_paths"),
             ("stored.fluid.a=2", "extra.mFoo=value", "upgrades=1")),
            (15410, {"stored.token": Raw(7, b"AB"), "box": {str(i): i for i in range(12)},
                     "mOutputItem0": {"id": 15, "Count": 1}, "1stackSize": 1},
             ("preview_hashes", "preview_kinds", "preview_equality", "byte_paths", "mOutputItem*",
              "mOutputItem*.mOutputItem0", "fields.mOutputItem*.mOutputItem0"),
             ("*stackSize.1stackSize=1", "extra.box.0=0")),
            (15411, {"1storedUpgradeItem": {"id": 1, "Count": 1}, "1stacksizeOfStoredUpgradeItems": 2},
             ("upgrades", "upgrades.1", "fields.upgrades.1", "upgrades.1.item"),
             ("upgrades.1.count=2",)),
        )
        for mid, values, containers, controls in samples:
            self.place(mid, **values)
            row = self.capture()["entries"][0]
            for name in containers:
                self.assertIsInstance(resolve_field(row, name), (list, dict), name)
            for src in (self.source, ("--snapshot", self.snapshot)):
                for name in containers:
                    with self.subTest(mid=mid, src=src, field=name):
                        self.result("check", *src, "--where", name + '="x"', "--expect-count", 0, rc=3)
                for rule in controls:
                    self.result("check", *src, "--where", rule, "--expect-count", 1)

    def test_text_filters_still_select_open_payloads_by_exact_type(self):
        for root in ("extra", "raw", "stored", "storedEntries"):
            for value, match in (({"id": 1}, False), ({"hex": "4142"}, False), ("AB", True)):
                row = {"fields": {root: {"token": value}}}
                for prefix in ("", "fields."):
                    rule = parse_where(prefix + root + '.token="AB"')
                    self.assertIs(evaluate_rule(row, rule), match)
        row = {"fields": {"raw": {"name": "AB"}}}
        self.assertIsNone(evaluate_rule(row, parse_where('raw="AB"')))
        row = {"extractor": "custom", "preview_kinds": {"test": "map"}, "fields": {"preview_kinds": "map"}}
        self.assertTrue(evaluate_rule(row, parse_where('preview_kinds="map"')))

    def test_plugin_payload_names_do_not_alias_row_containers(self):
        row = {"extractor": "Custom", "pos": [1, 49, 1], "fields": {"pos": "label", "machineIds": "custom"}}
        self.assertIsNone(evaluate_rule(row, parse_where('pos="label"')))
        self.assertTrue(evaluate_rule(row, parse_where('fields.pos="label"')))
        self.assertTrue(evaluate_rule(row, parse_where('machineIds="custom"')))

    def test_unregistered_machine_retains_typed_common_fields_without_a_pinned_pack(self):
        for n in (0, 1, 2):
            self.place(31871, mActive=n, mWorks=n, mWasShutdown=n, mProgresstime=1)
            self.source = ("--world", self.world, "--all")
            valid = n != 2
            self.capture(rc=0 if valid else 3)
            for src in (self.source, ("--snapshot", self.snapshot)):
                self.result("check", *src, "--expect", "active=true", rc=int(n == 0) if valid else 3)
                self.result("check", *src, "--expect", "active=" + str(n), rc=1 if valid else 3)
                self.result("check", *src, "--where", "works=true", "--expect-count", 0, rc=n if valid else 3)
        keys = ("mStoredEnergy", "mEfficiency", "mStoredSteam", "mPollution", "mRuntime")
        for n in (1, 0.5, "1"):
            self.place(31871, mProgresstime=1, **dict.fromkeys(keys, n))
            self.source = ("--world", self.world, "--all")
            rc = 0 if type(n) is int else 3
            data = self.capture(rc=rc)
            if rc:
                self.assertTrue(set(keys) <= set(data["entries"][0]["invalid_fields"]))
            for src in (self.source, ("--snapshot", self.snapshot)):
                self.result("check", *src, "--expect", "mStoredEnergy=" + json.dumps(n), rc=rc)
                self.result("check", *src, "--where", "mStoredSteam=0", "--expect-count", 0, rc=rc)

    def test_partial_gt_exports_cannot_prove_absence(self):
        self.place()
        base = dict(x=1, y=49, z=1, mProgresstime=7, mMaxProgresstime=10)
        for host, rc in (({}, 3), ({"id": ""}, 3), ({"id": "mod:other"}, 0), ({"mID": 15410}, 1)):
            self.region.write_bytes(build_region({0: [{**base, **host}]}))
            self.capture(rc=3 if rc == 3 else 0)
            for src in (self.source, ("--snapshot", self.snapshot)):
                self.result("check", *src, "--machine", 15410, "--expect-count", 0, rc=rc)

    def test_old_all_scan_with_unidentified_tiles_cannot_prove_a_census(self):
        self.place()
        valid = dict(id="gregtech:gt.blockmachines", mID=15410, x=1, y=49, z=1, mProgresstime=1)
        unknown = dict(id="mod:other", x=2, y=49, z=1)
        self.region.write_bytes(build_region({0: [valid, unknown]}))
        for flags in ((), ("--all",)):
            self.source = ("--world", self.world, "--profile", "2.8.4", *flags)
            data = self.capture()
            self.result("check", "--snapshot", self.snapshot, "--expect-count", 1)
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
            self.other.write_text(json.dumps(data), encoding="utf-8")
            for opts in (("--expect-count", 1), ("--where", "progress>1", "--expect-count", 0)):
                result = self.result("check", "--snapshot", self.other, *opts, rc=3)
                self.assertIn("legacy_identity_unverified", result["scope"]["reasons"])
            result = self.result("diff", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=3)
            self.assertIn("legacy_identity_unverified", result["comparison"]["reasons"])
        self.place(31871, mStoredEnergy=1)
        data = self.capture("--where", "mStoredEnergy=0")
        self.result("check", "--snapshot", self.snapshot, "--expect-count", 0)
        data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        self.other.write_text(json.dumps(data), encoding="utf-8")
        old = self.result("check", "--snapshot", self.other, "--expect-count", 0, rc=3)
        self.assertIn("legacy_filter_unverified", old["scope"]["reasons"])

    def test_legacy_profile_ties_prove_ids_only_when_the_entire_world_is_accounted_for(self):
        self.place()
        self.source = ("--world", self.world)
        first = dict(id="gregtech:gt.blockmachines", mID=15410, x=1, y=49, z=1, mProgresstime=1)
        for second, code in (({"mID": 40}, 0), ({"id": "mod:other"}, 3)):
            extra = dict(id="gregtech:gt.blockmachines", x=2, y=49, z=1)
            extra.update(second)
            self.region.write_bytes(build_region({0: [first, extra]}))
            data = self.capture()
            scope = data["snapshot"]["meta"]["scope"]
            self.assertEqual(scope["ambiguous"], 2 if not code else 1)
            data["tool_version"] = scope["tool_version"] = "1.3.5"
            self.other.write_text(json.dumps(data), encoding="utf-8")
            self.result("check", "--snapshot", self.other, "--expect-count", 1, rc=code)
            self.result("check", "--snapshot", self.other, "--where", "progress>1", "--expect-count", 0, rc=code)

    def test_no_predicate_injection_or_cross_domain_inequality(self):
        self.place(mProgresstime=0, shutDownReason={"key": "structure_incomplete"})
        self.capture()
        for src in (self.source, ("--snapshot", self.snapshot)):
            for joiner in (" AND ", " && ", " ", " OR "):
                term = '"structure_incomplete"' + joiner + 'machine="MTEEyeOfHarmony"'
                self.error("check", *src, "--where", "shutdown=" + term, "--expect-count", 0)
                self.error("check", *src, "--expect", "shutdown!=" + term)
            self.result("check", *src, "--where", 'shutdown="structure_incomplete"',
                        "--where", 'machine="MTEEyeOfHarmony"', "--expect-count", 0, rc=1)
            for operand in ("zero", "false", '"0"', "O"):
                self.error("check", *src, "--expect", "progress!=" + operand)
                self.error("check", *src, "--where", "progress=" + operand, "--expect-count", 0)
            self.result("check", *src, "--expect", "progress=0")

    def test_unknown_machine_not_a_negative_result(self):
        for mid, expected in ((None, 3), ("15410", 3), (15410, 1), (13106, 0)):
            self.place(mid, mProgresstime=7)
            self.capture(rc=3 if expected == 3 else 0)
            for src in (self.source, ("--snapshot", self.snapshot)):
                self.result("check", *src, "--machine", 15410, "--expect-count", 0, rc=expected)

    def test_empty_target_cannot_hide_a_mistyped_predicate(self):
        self.place(13106)
        flags = ("--machine", 15410)
        self.capture(*flags)
        for source in (self.source, ("--snapshot", self.snapshot)):
            for term in ("progress=false", "recipeRunning=1", "mID=missing"):
                result = self.result("check", *source, *flags, "--where", term, "--expect-count", 0, rc=3)
                self.assertIn("missing_fields", result["scope"]["reasons"])
            self.result("check", *source, *flags, "--where", "progress=0", "--expect-count", 0)

    def test_legacy_id_filter_cannot_prove_unexamined_tile_was_not_a_match(self):
        for mid, count in ((13106, 0), (15410, 1)):
            self.place(mid)
            data = self.capture("--machine", 15410)
            self.result("check", "--snapshot", self.snapshot, "--expect-count", count)
            data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
            self.other.write_text(json.dumps(data), encoding="utf-8")
            result = self.result("check", "--snapshot", self.other, "--expect-count", count, rc=0 if count else 3)
            if not count:
                self.assertIn("legacy_identity_unverified", result["scope"]["reasons"])
            self.result("diff", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=0 if count else 3)

    def test_old_nonzero_flags_cannot_prove_a_well_formed_boolean(self):
        for key, name in (("mActive", "active"), ("mActive", "mActive"), ("upgrade1", "upgrade*.upgrade1")):
            for raw in (0, 1):
                mid = 15411 if key == "upgrade1" else 15410
                self.place(mid, **{key: raw})
                data = self.capture()
                data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
                self.other.write_text(json.dumps(data), encoding="utf-8")
                predicate = name + ("=true" if raw else "=false")
                self.result("check", "--snapshot", self.snapshot, "--expect", predicate)
                self.result("check", "--snapshot", self.other, "--expect", f"mID={mid}")
                rc = 3 if raw else 0
                old = self.result("check", "--snapshot", self.other, "--expect", "fields." + predicate, rc=rc)
                self.result("check", "--snapshot", self.other, "--where", name + "=false",
                            "--expect-count", 1 - raw, rc=rc)
                diff = self.result("diff", "--a", self.other, "--b", self.snapshot, "--max-changes", 0)
                if raw:
                    self.assertIn("legacy_boolean_unverified", old["scope"]["reasons"])
                    self.assertIn(name, diff["comparison"]["legacy_boolean_fields"])
                else:
                    self.assertNotIn("legacy_boolean_fields", diff["comparison"])

    def test_recover_disjoint_legacy_fuel_series_only_from_saved_values(self):
        self.place(12791, "2.9.0", fuels8="test", fuelsamount8=0.5)
        data = self.capture()
        data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        fields = data["entries"][0]["fields"]
        fields["fuels*"].update(fields.pop("fuelsamount*"))
        self.other.write_text(json.dumps(data), encoding="utf-8")
        self.result("check", "--snapshot", self.other, "--expect", "fuelsamount*.fuelsamount8=0.5")
        self.result("diff", "--a", self.snapshot, "--b", self.other, "--max-changes", 0)
        self.assertNotIn("fuelsamount*", json.loads(self.other.read_bytes())["entries"][0]["fields"])
        fields["fuels*"]["fuelsamount8"] = "0.5"
        self.other.write_text(json.dumps(data), encoding="utf-8")
        self.result("check", "--snapshot", self.other, "--expect", 'fuelsamount*.fuelsamount8="0.5"', rc=3)

    def test_old_hidden_dynamic_flags_need_recapture_only_when_evidence_was_clipped(self):
        for mid, pack, prefix in ((15411, "2.8.4", "upgrade"), (3014, "2.9.0", "VALUE")):
            for count in (16, 17):
                self.place(mid, pack, **{prefix + str(i): 0 for i in range(count)})
                data = self.capture()
                data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
                row = data["entries"][0]
                metadata = row.pop("preview_equality", None)
                if metadata:
                    row["preview_hashes"].update(metadata["legacy"])
                self.other.write_text(json.dumps(data), encoding="utf-8")
                expected = 0 if count == 16 else 3
                self.result("check", "--snapshot", self.other, "--expect", f"mID={mid}")
                term = prefix + "*." + prefix + "0=true"
                self.result("check", "--snapshot", self.other, "--where", term, "--expect-count", 0,
                            rc=expected)
                self.result("diff", "--a", self.other, "--b", self.other, "--max-changes", 0, rc=expected)

    def test_decoder_fallback_validation_and_control(self):
        for pack, mid, source, name in (("2.8.4", 15311, "availableData", "availableComputation"),
                                         ("2.9.0", 9400, "size", "productionSize")):
            for value in ("0", 0):
                self.place(mid, pack, **{source: value})
                self.capture(rc=3 if isinstance(value, str) else 0)
                for src in (self.source, ("--snapshot", self.snapshot)):
                    self.result("check", *src, "--expect", name + "!=0",
                                rc=3 if isinstance(value, str) else 1)
                    self.result("check", *src, "--expect", name + "=0",
                                rc=3 if isinstance(value, str) else 0)
