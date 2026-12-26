#!/usr/bin/env python3
"""Validate a generated profile against a real save.

For every GregTech tile entity in the save the script checks:

* was it identified (``mID`` in the profile, or an NBT signature match)?
* are all of its persisted NBT keys described by the profile schema?

The second number is the coverage gate: an uncovered key means the bytecode
scanner missed a write path, which would silently hide machine state in the
inspector. Run it after regenerating a profile and before shipping it.
An empty sample fails validation. A sample with no schema keys reports
coverage as unavailable.

Usage::

    python scripts/validate_profile.py \
        --world "E:/.../saves/backup/Horizon" --pack 2.8.4 --max-chunks 400
"""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
import zlib
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gtnh_save_inspector.core import nbt  # noqa: E402
from gtnh_save_inspector.core.region import tile_entities_of  # noqa: E402
from gtnh_save_inspector.core.world import open_world  # noqa: E402
from gtnh_save_inspector.machines import (  # noqa: E402
    gt_identity, profile_from_level, registry as machine_registry,
)
from gtnh_save_inspector.services import dims_of  # noqa: E402

BOOKKEEPING = {"x", "y", "z", "id", "mID", "nbtVersion", "m", "n"}

#: Keys written by third-party helpers rather than by GregTech's own NBT code:
#: ``Inventory`` comes from the shared item-array helper and ``proxy`` from
#: Applied Energistics' network proxy. The inspector still reports them (as an
#: inventory summary and a raw tag), they just cannot be discovered from
#: GregTech bytecode.
EXTERNAL_KEYS = {"Inventory", "proxy"}


def iter_tile_entities(world, dims, max_chunks):
    seen = 0
    for dim in dims:
        for relpath, _rx, _rz in world.region_entries(dim):
            region = world.open_region(relpath)
            for slot in region.iter_slots():
                raw = region.read_slot_bytes(slot)
                if raw is None or b"mID" not in raw:
                    continue
                try:
                    chunk = nbt.parse_nbt(raw)
                except nbt.NbtError as exc:
                    raise ValueError("%s slot %d: %s" % (relpath, slot, exc)) from exc
                matched = False
                for te in tile_entities_of(chunk):
                    if "mID" not in te or not gt_identity(te):
                        continue
                    if type(te["mID"]) is not int:
                        raise ValueError("%s slot %d: invalid GT meta id" % (relpath, slot))
                    matched = True
                    yield dim, te
                # A foreign mod's "mID" must not consume the sample budget.
                if matched:
                    seen += 1
                    if seen >= max_chunks:
                        return


def coverage_text(count, total):
    """Do not round partial coverage (e.g. 172306/172310) up to 100%."""
    if not total:
        return "n/a"
    percent = 100.0 * count / total
    if count < total and percent >= 99.995:
        return ">99.99%"
    return "%.2f%%" % percent


def schema_keys(profile, machine):
    keys = set()
    prefixes = set()
    suffixes = set()
    for spec in profile.schema(machine):
        if spec.dynamic == "suffix":
            suffixes.add(spec.key)
        elif spec.dynamic:
            prefixes.add(spec.key)
        else:
            keys.add(spec.key)
    return keys, prefixes, suffixes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--world", required=True)
    parser.add_argument("--pack", help="profile to validate (default: level.dat, then newest)")
    parser.add_argument("--dim", action="append", help="dimension (repeatable, default: all)")
    parser.add_argument("--max-chunks", type=int, default=200,
                        help="stop after this many chunks that contain machines")
    parser.add_argument("--show", type=int, default=15,
                        help="how many uncovered keys to list")
    parser.add_argument("--allow-uncovered", action="store_true",
                        help="exit 0 even when NBT keys are unexplained")
    parser.add_argument("--strict-ids", action="store_true",
                        help="also fail when a meta id is not in the profile")
    args = parser.parse_args(argv)
    if args.max_chunks <= 0:
        print("--max-chunks must be positive", file=sys.stderr)
        return 2
    try:
        return validate(args)
    except (ValueError, OSError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        print("cannot validate profile: %s" % exc, file=sys.stderr)
        return 2


def validate(args):
    world = open_world(args.world)
    registry = machine_registry()
    profile = (registry.profile_named(args.pack) if args.pack
               else profile_from_level(world) or registry.default())
    if profile is None:
        print("unknown profile %r" % args.pack if args.pack else "no profile installed",
              file=sys.stderr)
        return 2

    dims = dims_of(world, args.dim)
    unknown_dims = set(dims) - set(world.dims())
    if unknown_dims:
        raise ValueError("unknown dimension(s): %s" % ", ".join(sorted(unknown_dims)))
    total = 0
    resolved = 0
    covered = 0
    legacy = 0
    missing = Counter()
    unknown_classes = Counter()

    for _dim, te in iter_tile_entities(world, dims, args.max_chunks):
        total += 1
        mid = te["mID"]
        registered = profile.machine_for_id(mid) is not None or str(mid) in profile._id_names
        if args.strict_ids and not registered:
            unknown_classes[mid] += 1
            continue
        machine, resolved_profile = registry.resolve(te, profile)
        # GTMetaPipe preserves an unknown pipe for display. It provides no
        # evidence that the selected profile actually recognises this id.
        if machine is None or (machine.legacy and not registered):
            unknown_classes[mid] += 1
            continue
        resolved += 1
        if machine.legacy:
            # The meta id is known by name (hatches registered in tier loops,
            # add-on pipes) but no class was recovered, so class-specific keys
            # cannot be predicted. Value extraction still keeps them in `extra`.
            legacy += 1
            continue
        keys, prefixes, suffixes = schema_keys(resolved_profile or profile, machine)
        for key in te:
            if key.startswith("stored.") or key in BOOKKEEPING or key in EXTERNAL_KEYS:
                continue
            if (key in keys
                    or any(key.startswith(prefix) for prefix in prefixes)
                    or any(key.endswith(suffix) for suffix in suffixes)):
                covered += 1
            else:
                missing[(machine.label, key)] += 1

    print("profile: GTNH %s (%s)" % (profile.pack, profile.gt_jar))
    print("tile entities scanned : %d" % total)
    print("identified            : %d (%s)" % (resolved, coverage_text(resolved, total)))
    print("  of which name-only  : %d" % legacy)
    total_keys = covered + sum(missing.values())
    print("keys covered by schema: %d/%d (%s)" % (
        covered, total_keys, coverage_text(covered, total_keys)))
    print("uncovered key hits    : %d" % sum(missing.values()))
    if unknown_classes:
        print("\nunidentified meta ids:")
        for mte_id, count in unknown_classes.most_common(20):
            print("  mID=%-8s %d" % (mte_id, count))
    if missing:
        print("\nuncovered keys:")
        for (label, key), count in missing.most_common(args.show):
            print("  %-40s %-38s x%d" % (label, key, count))
    if not total:
        print("\nFAILED: no GregTech tile entities with mID found in the selected dimensions")
        return 1
    if args.strict_ids and unknown_classes:
        print("\nFAILED: the profile has unregistered meta ids")
        return 1
    if missing and not args.allow_uncovered:
        print("\nFAILED: the profile does not explain every persisted key")
        return 1
    if unknown_classes:
        print("\nnote: %d meta id(s) are unknown to the profile; their fields are "
              "reported through the generic fallback" % len(unknown_classes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
