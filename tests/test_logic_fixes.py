"""Functional/architectural regression tests for the v1.2 logic fixes.

These cover behaviour rather than syntax:

* H1  an explicit live ``--machine`` must not be dropped by the multiblock gate
* H2  a factory class (one class, many machines) keeps its identity in live mode
* M1  auto mode pins the save's pack from decisive evidence instead of always
      falling back to the newest installed profile
* M2  the ``profile`` setting reaches the CLI
* M3  the machine catalog is newest-first for factory ids
* M4  a scan resolves the profile once per tile entity, and a plugin's own name
      survives
* L1  a pipe schema carries the pipe host keys, a machine schema does not
"""

from __future__ import annotations

import argparse
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from gtnh_save_inspector import config as config_module  # noqa: E402
from gtnh_save_inspector.cli.main import _probe_multiblocks_only, _sample_entries  # noqa: E402
from gtnh_save_inspector.core.snapshot import collect  # noqa: E402
from gtnh_save_inspector.core.world import open_world  # noqa: E402
from gtnh_save_inspector.extractors import find_extractor  # noqa: E402
from gtnh_save_inspector.extractors.base import Extractor  # noqa: E402
from gtnh_save_inspector.extractors.plugins import register, unregister  # noqa: E402
from gtnh_save_inspector.live.convert import machine_to_entry  # noqa: E402
from gtnh_save_inspector.machines import (  # noqa: E402
    CATEGORY_MACHINE,
    CATEGORY_PIPE,
    AUTO_LOCK_CONFIRMATIONS,
    Machine,
    Profile,
    begin_scan,
    end_scan,
    registry,
    resolve_machine,
    scan_report,
    set_active_profile,
)
from gtnh_save_inspector.services import machine_catalog  # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "world")


def _profile(pack, classes, id_names=None, te_schema=None):
    return Profile(
        {
            "pack": pack,
            "classes": classes,
            "id_names": id_names or {},
            "te_schema": te_schema or {},
        }
    )


def _write(key, field="", field_desc=""):
    payload = {"key": key, "kind": "int"}
    if field:
        payload["field"] = field
        payload["fieldDesc"] = field_desc or "I"
    return payload


def _class(ids, writes, category=CATEGORY_MACHINE, **extra):
    record = {"category": category, "ids": list(ids), "nbt": {"writes": list(writes)}}
    record.update(extra)
    return record


class AutoPackLockTest(unittest.TestCase):
    """M1: the save, not the newest installed profile, decides the pack."""

    def setUp(self):
        self.old = _profile(
            "1.0.0",
            {"example/MTEOldMachine": _class([42], [_write("discriminator"), _write("onlyOld")])},
        )
        self.new = _profile(
            "2.0.0",
            {"example/MTENewMachine": _class([42], [_write("discriminator")])},
        )
        from gtnh_save_inspector.machines import Registry

        self.registry = Registry([self.old, self.new])
        self.assertEqual([item.pack for item in self.registry.profiles], ["1.0.0", "2.0.0"])

    def tearDown(self):
        set_active_profile(None)

    def _te(self, **extra):
        te = {"mID": 42, "discriminator": 1}
        te.update(extra)
        return te

    def test_tie_still_prefers_the_newest_profile_without_evidence(self):
        machine, profile = self.registry.resolve(self._te())
        self.assertEqual(machine.label, "MTENewMachine")
        self.assertEqual(profile.pack, "2.0.0")

    def test_decisive_evidence_pins_the_whole_scan(self):
        begin_scan()
        try:
            for _ in range(AUTO_LOCK_CONFIRMATIONS):
                machine, profile = self.registry.resolve(self._te(onlyOld=7))
                self.assertEqual(machine.label, "MTEOldMachine")
                self.assertEqual(profile.pack, "1.0.0")
            self.assertEqual(scan_report()["profile"], "1.0.0")
            # From here on the ambiguous machines follow the inferred pack.
            machine, profile = self.registry.resolve(self._te())
            self.assertEqual(machine.label, "MTEOldMachine")
            self.assertEqual(profile.pack, "1.0.0")
            # ... and they are reported as ambiguous rather than silently guessed.
            self.assertGreaterEqual(scan_report()["ambiguous"], 1)
        finally:
            end_scan()

    def test_scan_scope_resets_between_scans(self):
        begin_scan()
        for _ in range(AUTO_LOCK_CONFIRMATIONS):
            self.registry.resolve(self._te(onlyOld=7))
        self.assertEqual(scan_report()["profile"], "1.0.0")
        end_scan()
        self.assertIsNone(scan_report()["profile"])
        machine, _profile = self.registry.resolve(self._te())
        self.assertEqual(machine.label, "MTENewMachine")

    def test_pinning_a_profile_drops_the_auto_lock(self):
        begin_scan()
        for _ in range(AUTO_LOCK_CONFIRMATIONS):
            self.registry.resolve(self._te(onlyOld=7))
        set_active_profile(self.new)
        self.assertIsNone(scan_report()["profile"])
        end_scan()

    def test_signature_resolution_is_not_cached_across_evidence(self):
        # An unknown meta id resolved by NBT signature depends on the tile
        # entity, so it must never be cached as "id 999 is MTEFirst".
        profile = _profile(
            "9.0.0",
            {
                "example/MTEFirst": _class([], [_write("alpha"), _write("beta")],
                                            signature=["alpha", "beta"]),
                "example/MTESecond": _class([], [_write("gamma"), _write("delta")],
                                            signature=["gamma", "delta"]),
            },
        )
        from gtnh_save_inspector.machines import Registry

        local = Registry([profile])
        first, _p = local.resolve({"mID": 999, "alpha": 1, "beta": 2}, profile)
        self.assertEqual(first.label, "MTEFirst")
        second, _p = local.resolve({"mID": 999, "gamma": 1, "delta": 2}, profile)
        self.assertEqual(second.label, "MTESecond")
        self.assertNotIn(("9.0.0", 999), local._id_cache)

    def test_name_only_fallback_is_not_cached(self):
        # A name-only machine must not shadow a signature match for a later tile
        # entity that shares the same unmapped meta id.
        profile = _profile(
            "9.0.0",
            {
                "example/MTESigned": _class([], [_write("alpha"), _write("beta")],
                                            signature=["alpha", "beta"]),
            },
            id_names={"999": "SOME_REGISTERED_NAME"},
        )
        from gtnh_save_inspector.machines import Registry

        local = Registry([profile])
        anonymous, _p = local.resolve({"mID": 999}, profile)
        self.assertEqual(anonymous.label, "SOME_REGISTERED_NAME")
        signed, _p = local.resolve({"mID": 999, "alpha": 1, "beta": 2}, profile)
        self.assertEqual(signed.label, "MTESigned")


class CollectReportTest(unittest.TestCase):
    def tearDown(self):
        set_active_profile(None)

    def test_collect_reports_the_scan_profile(self):
        world = open_world(FIXTURE)
        report = {}
        snapshot = collect(world, ["overworld"], find_extractor, report=report)
        self.assertEqual(len(snapshot.entries), 3)
        self.assertIn("profile", report)
        self.assertEqual(report["resolved"], 3)
        # Every fixture machine is known to both profiles, so the report must
        # survive the end of the scan scope and say so.
        self.assertGreaterEqual(report["ambiguous"], 1)

    def test_scan_reports_the_effective_profile_and_its_source(self):
        from gtnh_save_inspector import services

        auto = services.scan(FIXTURE, mte="MTEEyeOfHarmony")
        self.assertEqual(auto["profile_source"], "auto")
        self.assertIsNone(auto["profile"])

        set_active_profile(registry().profile_named("2.9.0"))
        pinned = services.scan(FIXTURE, mte="MTEEyeOfHarmony")
        self.assertEqual(pinned["profile_source"], "pinned")
        self.assertEqual(pinned["profile"], "2.9.0")

    def test_extractor_is_not_re_resolved_per_field(self):
        from gtnh_save_inspector.extractors import schema as schema_module

        calls = []
        original = schema_module.resolve_machine
        schema_module.resolve_machine = lambda *a, **k: calls.append(1) or original(*a, **k)
        try:
            world = open_world(FIXTURE)
            collect(world, ["overworld"], find_extractor)
        finally:
            schema_module.resolve_machine = original
        self.assertEqual(calls, [], "the schema extractor re-resolved the tile entity")


class LiveMachineGateTest(unittest.TestCase):
    """H1: an explicit live --machine is a request, not a fallback."""

    HATCH = {
        "machines": [
            {
                "class": "MTEHatchInput",
                "fullClass": "gregtech.api.metatileentity.implementations.MTEHatchInput",
                "mID": 41,
                "dim": 0,
                "x": 1,
                "y": 64,
                "z": 1,
                "fields": {"mID": 41, "mActive": True},
            }
        ]
    }

    def test_default_gate_drops_hatches(self):
        self.assertEqual(len(_sample_entries(self.HATCH)), 0)

    def test_explicit_machine_bypasses_the_gate(self):
        entries = _sample_entries(self.HATCH, machine="MTEHatchInput")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["machine"], "MTEHatchInput")

    def test_all_includes_hatches(self):
        self.assertEqual(len(_sample_entries(self.HATCH, include_fallback=True)), 1)

    def test_probe_asks_the_agent_to_prefilter(self):
        explicit = argparse.Namespace(machine="MTEHatchInput", all=False)
        everything = argparse.Namespace(machine=None, all=True)
        default = argparse.Namespace(machine=None, all=False)
        self.assertFalse(_probe_multiblocks_only(explicit))
        self.assertFalse(_probe_multiblocks_only(everything))
        self.assertTrue(_probe_multiblocks_only(default))


class LiveFactoryIdentityTest(unittest.TestCase):
    """H2: factory classes keep their per-id identity in live mode."""

    def tearDown(self):
        set_active_profile(None)

    def _entry(self, mte_id):
        full = "gregtech.api.metatileentity.implementations.MTEBasicMachineWithRecipe"
        return machine_to_entry(
            {
                "class": "MTEBasicMachineWithRecipe",
                "fullClass": full,
                "mID": mte_id,
                "dim": 0,
                "x": 1,
                "y": 2,
                "z": 3,
                "fields": {"mID": mte_id, "mProgresstime": 10, "mMaxProgresstime": 20},
            }
        )

    def test_factory_machine_keeps_its_registered_name(self):
        entry = self._entry(211)
        self.assertEqual(entry["machine"], "ASSEMBLER_LV")
        self.assertEqual(entry["fields"]["machineName"], "ASSEMBLER_LV")
        self.assertEqual(entry["fields"]["machineDisplay"], "Assembler (LV)")

    def test_live_and_offline_agree_on_the_label(self):
        machine, _profile = resolve_machine({"mID": 221})
        entry = self._entry(221)
        self.assertEqual(entry["machine"], machine.label)

    def test_non_factory_class_still_resolves_by_class_name(self):
        entry = machine_to_entry(
            {
                "class": "MTEEyeOfHarmony",
                "fullClass": "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony",
                "mID": 15410,
                "dim": 0,
                "x": 1,
                "y": 2,
                "z": 3,
                "fields": {"mID": 15410},
            }
        )
        self.assertEqual(entry["machine"], "MTEEyeOfHarmony")
        self.assertEqual(entry["fields"]["machineCategory"], "multiblock")


class CatalogOrderTest(unittest.TestCase):
    """M3: the merged catalog must be newest-first, including factory ids."""

    def tearDown(self):
        set_active_profile(None)

    def test_factory_ids_carry_the_newest_pack(self):
        catalog = machine_catalog()
        entry = [item for item in catalog if 211 in item["ids"]]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["pack"], "2.9.0")

    def test_catalog_uses_the_profile_factory_flag(self):
        profile = registry().profile_named("2.9.0")
        factory_classes = {
            machine.class_name for machine in profile._by_class.values() if machine.factory
        }
        self.assertIn(
            "gregtech.api.metatileentity.implementations.MTEBasicMachineWithRecipe",
            factory_classes,
        )
        self.assertIn("gregtech.api.metatileentity.implementations.MTEHatch", factory_classes)


class ProfileDefaultTest(unittest.TestCase):
    """M2: the saved profile setting reaches the CLI."""

    def setUp(self):
        self._env = os.environ.get("GTNH_INSPECTOR_CONFIG")
        import tempfile

        self._dir = tempfile.TemporaryDirectory()
        os.environ["GTNH_INSPECTOR_CONFIG"] = os.path.join(self._dir.name, "config.json")

    def tearDown(self):
        if self._env is None:
            os.environ.pop("GTNH_INSPECTOR_CONFIG", None)
        else:
            os.environ["GTNH_INSPECTOR_CONFIG"] = self._env
        self._dir.cleanup()

    def test_apply_defaults_fills_profile(self):
        config_module.set_value("profile", "2.9.0")
        args = argparse.Namespace(world=None, pid=None, java=None, dir=None, profile=None)
        config_module.apply_defaults(args)
        self.assertEqual(args.profile, "2.9.0")

    def test_cli_profile_wins_over_config(self):
        config_module.set_value("profile", "2.9.0")
        args = argparse.Namespace(world=None, pid=None, java=None, dir=None, profile="2.8.4")
        config_module.apply_defaults(args)
        self.assertEqual(args.profile, "2.8.4")

    def test_empty_config_profile_leaves_auto(self):
        config_module.set_value("profile", "")
        args = argparse.Namespace(world=None, pid=None, java=None, dir=None, profile=None)
        config_module.apply_defaults(args)
        self.assertIsNone(args.profile)


class PipeSchemaTest(unittest.TestCase):
    """L1: pipe and machine tile-entity hosts are not mixed."""

    TE_SCHEMA = {
        "gregtech/api/metatileentity/BaseMetaTileEntity": {
            "writes": [_write("mID"), _write("mStoredEnergy", "mStoredEnergy", "J")]
        },
        "gregtech/api/metatileentity/BaseMetaPipeEntity": {
            "writes": [_write("mID"), _write("mConnections", "mConnections", "B")]
        },
    }

    def setUp(self):
        self.profile = _profile(
            "1.0.0",
            {"example/MTEPipeThing": _class([1], [_write("pipeState")], category=CATEGORY_PIPE)},
            te_schema=self.TE_SCHEMA,
        )

    def test_pipe_schema_has_pipe_host_keys(self):
        machine = self.profile.machine_for_id(1)
        self.assertIsNotNone(machine)
        self.assertEqual(machine.category, CATEGORY_PIPE)
        keys = {spec.key for spec in self.profile.schema(machine)}
        self.assertIn("mConnections", keys)
        self.assertNotIn("mStoredEnergy", keys)

    def test_machine_schema_has_machine_host_keys(self):
        machine = Machine(class_name="", category=CATEGORY_MACHINE, label="legacy",
                          ids=(5,), legacy=True)
        keys = {spec.key for spec in self.profile.schema(machine)}
        self.assertIn("mStoredEnergy", keys)
        self.assertNotIn("mConnections", keys)


class PluginNameTest(unittest.TestCase):
    """M4: a plugin that matches a machine keeps its own label."""

    class _Plugin(Extractor):
        name = "MyPlugin"
        priority = 10

        def matches(self, te):
            return False

        def matches_resolved(self, te, machine, profile):
            return machine is not None and machine.category == "hatch"

        def extract(self, te):  # pragma: no cover - never used
            return {}

        def extract_resolved(self, te, machine, profile):
            return {"custom": True}

    def setUp(self):
        self.extractor = self._Plugin()
        register(self.extractor)

    def tearDown(self):
        unregister(self._Plugin.name)
        set_active_profile(None)

    def test_plugin_label_is_used(self):
        world = open_world(FIXTURE)
        snapshot = collect(world, ["overworld"], find_extractor, machine_filter="MyPlugin")
        for entry in snapshot.entries:
            self.assertEqual(entry["machine"], "MyPlugin")
        self.assertEqual(len(snapshot.entries), 1, [e["machine"] for e in snapshot.entries])


if __name__ == "__main__":
    unittest.main()
