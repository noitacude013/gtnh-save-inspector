#!/usr/bin/env python3
"""Integrity checks for the shipped machine profiles.

Runs in CI without any game jars: it only loads the generated JSON and asserts
the invariants the extractor relies on. A failure here means a profile was
regenerated incorrectly (or a schema feature regressed).

    python scripts/check_profiles.py
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gtnh_save_inspector.machines import CATEGORY_MULTIBLOCK, registry  # noqa: E402

FAILURES = []


def check(name, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + name + ("  " + detail if detail else ""))
    if not condition:
        FAILURES.append(name)


def classes_of(profile, category=None, concrete=True):
    return [
        machine for machine in profile._by_class.values()
        if (category is None or machine.category == category)
        and (not concrete or not machine.abstract)
    ]


def main() -> int:
    loaded = registry()
    check("profiles installed", set(loaded.packs) >= {"2.8.4", "2.9.0"}, str(loaded.packs))
    expected = {
        "2.8.4": {"classes": 480, "ids": 3200, "multiblocks": 230},
        "2.9.0": {"classes": 600, "ids": 3300, "multiblocks": 320},
    }
    for pack, minimum in expected.items():
        profile = loaded.profile_named(pack)
        if profile is None:
            check("profile %s present" % pack, False)
            continue
        multiblocks = classes_of(profile, CATEGORY_MULTIBLOCK)
        check("profile %s size" % pack,
              profile.class_count >= minimum["classes"]
              and len(profile._machines) >= minimum["ids"]
              and len(multiblocks) >= minimum["multiblocks"],
              "%d classes, %d ids, %d multiblocks" % (
                  profile.class_count, len(profile._machines), len(multiblocks)))
        mappings = profile.payload.get("machines", {})
        mismatched = [
            mid for mid, name in mappings.items()
            if profile.machine_for_id(int(mid)) is None
            or profile.machine_for_id(int(mid)).class_name != name.replace("/", ".")
        ]
        check("profile %s runtime id mapping" % pack,
              not mismatched and len(mappings) == len(profile._machines)
              and profile.payload.get("stats", {}).get("conflicting_ids") == 0,
              "mismatches %s" % mismatched[:4])
        miners = [profile.machine_for_id(mid) for mid in (14008, 14009)]
        check("profile %s miner whitelist" % pack, all(
            m is not None and {"whitelist", "isWhitelisted"} <= {s.key for s in profile.schema(m)}
            for m in miners
        ))
        check("profile %s te schema" % pack,
              any("mID" in {write.get("key") for write in payload["writes"]}
                  for payload in profile._te_schema.values())
              and any("shutDownReason" in {write.get("key") for write in payload["writes"]}
                      for payload in profile._te_schema.values()))

        empty = [
            machine.label for machine in multiblocks
            if not profile.schema(machine)
        ]
        check("profile %s multiblocks have schemas" % pack, not empty, str(empty[:4]))

        owners = {}
        duplicates = []
        for machine in multiblocks:
            for key in machine.signature:
                if key in owners and owners[key] != machine.label:
                    duplicates.append((key, owners[key], machine.label))
                owners[key] = machine.label
        check("profile %s signature keys unique" % pack, not duplicates, str(duplicates[:3]))

        eoh = profile.machine_for_class("MTEEyeOfHarmony")
        keys = {spec.key for spec in profile.schema(eoh)} if eoh else set()
        specs = {spec.key: spec for spec in profile.schema(eoh)} if eoh else {}
        check("profile %s Eye of Harmony" % pack,
              eoh is not None and 15410 in eoh.ids
              and "eyeOfHarmonyOutputrecipeRunning" in keys
              and "eyeOfHarmonyOutputusedEU" in keys
              and specs["eyeOfHarmonyOutputusedEU"].bigint,
              str(eoh.ids if eoh else None))

        quantum = profile.machine_for_class("MTEQuantumComputer")
        quantum_keys = {spec.key for spec in profile.schema(quantum)} if quantum else set()
        check("profile %s quantum computer" % pack,
              quantum is not None and 15311 in quantum.ids and "computation" in quantum_keys,
              str(sorted(k for k in quantum_keys if "wireless" in k or k == "computation")))

    # 2.9.0 renamed the quantum computer's wireless flag into a data packet.
    old = loaded.profile_named("2.8.4")
    new = loaded.profile_named("2.9.0")
    if old and new:
        old_keys = {spec.key for spec in old.schema(old.machine_for_class("MTEQuantumComputer"))}
        new_keys = {spec.key for spec in new.schema(new.machine_for_class("MTEQuantumComputer"))}
        check("2.9.0 quantum NBT drift tracked",
              "wirelessModeEnabled" in old_keys and "wirelessModeEnabled" not in new_keys
              and "pendingPacket" in new_keys)
        check("research station drift tracked",
              any(spec.key == "eResearchOutput"
                  for spec in new.schema(new.machine_for_class("MTEResearchStation")))
              and not any(spec.key == "eResearchOutput"
                          for spec in old.schema(old.machine_for_class("MTEResearchStation"))))

    if FAILURES:
        print("\n%d profile check(s) failed: %s" % (len(FAILURES), ", ".join(FAILURES)))
    else:
        print("\nall profile checks passed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
