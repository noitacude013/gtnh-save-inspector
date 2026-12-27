"""Machine identity and NBT schema resolution.

The inspector no longer guesses what a tile entity is from a couple of NBT
keys. Instead it loads a *machine profile* generated from the mod jars
(``scripts/build_gtnh_schema.py``) which knows, for every GregTech meta tile
entity:

* its class hierarchy and category (multiblock / single machine / hatch / ...)
* the ``mID`` -> class mapping taken from the registration bytecode
* the exact NBT keys each class writes, their value types and the Java field
  they come from

Resolution order is deliberately conservative:

1. live probe: the exact Java class name (or the meta id for factory classes)
2. offline: ``mID`` looked up in the profile
3. unknown ``mID`` (runtime-computed ids, e.g. tiered machines registered in a
   loop): NBT *signature* keys that only one class writes
4. finally the legacy ``mte_ids`` table, for saves from a pack whose profile is
   not installed

Version selection
-----------------
In auto mode an exact, unique GregTech version from the FML mod list in
``level.dat`` selects the profile. Older or stripped saves can lack that list.
For those, when a meta id is known to more than one profile, the profile
whose schema matches more stored keys wins. Once ``AUTO_LOCK_CONFIRMATIONS``
independent tile entities agree, the whole scan uses that pack.

Pipes versus machines
---------------------
``BaseMetaTileEntity`` and ``BaseMetaPipeEntity`` write different bookkeeping
keys onto the tile entity, so the schema only adds the host keys that belong to
the machine category being reported.
"""

from __future__ import annotations

import json
import math
import os
import re
import zipfile
import zlib
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .data.mte_ids import mte_name
from .measurements import INVALID_READING, scalar_valid

PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "profiles")

CATEGORY_MULTIBLOCK = "multiblock"
CATEGORY_MACHINE = "machine"
CATEGORY_HATCH = "hatch"
CATEGORY_PIPE = "pipe"
CATEGORY_STORAGE = "storage"
CATEGORY_OTHER = "other"

#: How many independent tile entities must agree before auto mode pins a pack.
AUTO_LOCK_CONFIRMATIONS = 2

#: Java field name -> friendly output name used by the CLI/GUI/diff.
FIELD_ALIASES = {
    "mProgresstime": "progress",
    "mMaxProgresstime": "max",
    "mTotalRunTime": "totalRun",
    "mLastWorkingTick": "lastWorkingTick",
    "mEUt": "mEUT",
}

#: Output Group used by the GUI to collapse noisy fields.
FIELD_GROUPS = {
    "progress": "progress",
    "max": "progress",
    "totalRun": "progress",
    "lastWorkingTick": "progress",
    "idleSinceStop": "progress",
    "mEUT": "power",
    "mEfficiency": "power",
    "mEfficiencyIncrease": "power",
    "mStoredEnergy": "power",
    "mStoredSteam": "power",
    "shutDownReason": "state",
    "checkRecipeResult": "state",
    "active": "state",
    "works": "state",
    "working": "state",
    "wasShutdown": "state",
    "inventory": "storage",
    "inventoryData": "storage",
    "stored": "storage",
    "storedEntries": "storage",
    "fluid": "storage",
    "owner": "ownership",
    "ownerUuid": "ownership",
    "batchMode": "config",
    "inputSeparation": "config",
    "voidingMode": "config",
    "machineMode": "config",
    "mWrench": "maintenance",
    "mHardHammer": "maintenance",
    "mScrewdriver": "maintenance",
    "mSoftMallet": "maintenance",
    "mSolderingTool": "maintenance",
    "mCrowbar": "maintenance",
}

#: Tile-entity host classes, split by the kind of meta tile entity that owns
#: them. ``CoverableTileEntity`` is the common ancestor of both flavours.
TE_HOST_MACHINE = (
    "gregtech/api/metatileentity/BaseMetaTileEntity",
    "gregtech/api/metatileentity/CommonBaseMetaTileEntity",
    "gregtech/api/metatileentity/CoverableTileEntity",
)
TE_HOST_PIPE = (
    "gregtech/api/metatileentity/BaseMetaPipeEntity",
    "gregtech/api/metatileentity/CoverableTileEntity",
)


@dataclass(frozen=True)
class FieldSpec:
    """One reportable field of a machine."""

    key: str          # NBT key in a save file
    name: str         # canonical output name (friendly alias or Java field)
    java_field: str   # Java field name; empty for computed/opaque values
    kind: str         # bool/int/long/float/double/string/bytes/ints/tag/list/bigint
    layer: str        # class that introduced the field (simple name)
    container: str = ""
    bigint: bool = False
    group: str = "detail"
    dynamic: str = ""      # "", "prefix" or "suffix"

    @property
    def live(self) -> bool:
        """Whether a live probe can supply this field by Java field name."""
        return bool(self.java_field)


@dataclass(frozen=True)
class Machine:
    class_name: str
    category: str
    label: str
    display: str = ""
    display_zh: str = ""
    ids: Tuple[int, ...] = ()
    abstract: bool = False
    signature: Tuple[str, ...] = ()
    nbt_writes: int = 0
    legacy: bool = False
    #: One class, many machines: the meta id (not the class name) is the identity.
    factory: bool = False

    @property
    def is_multiblock(self) -> bool:
        return self.category == CATEGORY_MULTIBLOCK

    def name_for_display(self) -> str:
        return self.display or self.label


#: Registration-name prefixes -> category, used when a meta id is only known
#: through the generated name table (hatches and buses registered in tier
#: loops, for example).
_NAME_CATEGORIES = (
    (("HATCH", "BUS", "DYNAMO", "ENERGY_HATCH", "INPUT", "OUTPUT", "WIRELESS_"), CATEGORY_HATCH),
    (("PIPE", "CABLE", "WIRE", "FLUID_PIPE", "ITEM_PIPE"), CATEGORY_PIPE),
    (("CONTROLLER", "MULTI", "MULTIBLOCK"), CATEGORY_MULTIBLOCK),
    (("TANK", "CHEST", "BARREL", "STORAGE"), CATEGORY_STORAGE),
)


TIER_SUFFIXES = ("ULV", "LV", "MV", "HV", "EV", "IV", "LuV", "ZPM", "UV", "UHV",
                 "UEV", "UIV", "UMV", "UXV", "MAX")


def display_from_registration(name: str) -> str:
    """``ALLOY_SMELTER_LV`` -> ``Alloy Smelter (LV)`` (cosmetic only)."""
    parts = [part for part in str(name).split("_") if part]
    if not parts:
        return ""
    tier = ""
    if parts[-1] in TIER_SUFFIXES:
        tier = parts.pop()
    words = " ".join(word.capitalize() for word in parts)
    return "%s (%s)" % (words, tier) if tier else words


def category_from_registration(name: str) -> str:
    upper = (name or "").upper()
    for prefixes, category in _NAME_CATEGORIES:
        if upper.startswith(prefixes):
            return category
    return CATEGORY_OTHER


def _legacy_machine(mte_id: int, profile: "Profile" = None,
                    strict: bool = False) -> Optional[Machine]:
    """Synthesise a machine record from the generated registration-name table.

    The profile's own ``id_names`` is authoritative for the pack being read.
    ``strict`` means a pinned profile: an id it does not know stays unknown
    instead of being named by the merged (newest-pack) table.
    """
    name = None
    if profile is not None:
        name = profile._id_names.get(str(mte_id))
    if not name and not strict:
        name = mte_name(mte_id)
    if not name:
        return None
    return Machine(
        class_name="",
        category=category_from_registration(name),
        label=name,
        display="",
        ids=(int(mte_id),),
        legacy=True,
    )


class Profile:
    """One generated profile (one GTNH pack version)."""

    def __init__(self, payload: dict, path: str = ""):
        self.payload = payload
        self.path = path
        self.pack = str(payload.get("pack") or "unknown")
        self.generated = payload.get("generated") or ""
        self.gt_jar = payload.get("gt_jar") or ""
        self._classes = payload.get("classes") or {}
        self._te_schema = payload.get("te_schema") or {}
        self._id_names = payload.get("id_names") or {}
        self._machines: Dict[int, Machine] = {}
        self._by_class: Dict[str, Machine] = {}
        self._signatures: Dict[str, List[str]] = {}
        self._schema_cache: Dict[Tuple[str, bool], Tuple[FieldSpec, ...]] = {}
        self._evidence_keys = {}
        self._build_machines()

    # -- construction ---------------------------------------------------
    def _build_machines(self):
        for internal, record in self._classes.items():
            name = internal.replace("/", ".")
            ids = tuple(sorted(int(value) for value in record.get("ids") or ()))
            machine = Machine(
                class_name=name,
                category=str(record.get("category") or CATEGORY_OTHER),
                label=name.rsplit(".", 1)[-1],
                display=str(record.get("display") or ""),
                display_zh=str(record.get("displayZh") or ""),
                ids=ids,
                abstract=bool(record.get("abstract")),
                signature=tuple(record.get("signature") or ()),
                nbt_writes=len(((record.get("nbt") or {}).get("writes")) or ()),
                factory=bool(record.get("factory")),
            )
            self._by_class[name] = machine
            # A factory's signature still identifies the class when a mod
            # supplies an unregistered tier. Only the tier label needs an ID.
            for key in machine.signature:
                self._signatures.setdefault(key, []).append(name)
            if record.get("factory") and self._id_names:
                # One class, many machines: the meta id is the identity.
                for mte_id in ids:
                    registered = self._id_names.get(str(mte_id))
                    if not registered:
                        continue
                    derived = Machine(
                        class_name=name,
                        category=machine.category,
                        label=registered,
                        display=display_from_registration(registered),
                        ids=(mte_id,),
                        signature=machine.signature,
                        factory=True,
                    )
                    existing = self._machines.get(mte_id)
                    if existing is not None and existing.class_name != name:
                        self._machines.pop(mte_id, None)
                        continue
                    self._machines[mte_id] = derived
                continue
            for mte_id in machine.ids:
                existing = self._machines.get(mte_id)
                if existing is not None and existing.class_name != machine.class_name:
                    # conflicting mapping in the generated data: ignore the id
                    self._machines.pop(mte_id, None)
                    continue
                self._machines[mte_id] = machine

    # -- lookups --------------------------------------------------------
    @property
    def class_count(self) -> int:
        return len(self._classes)

    def machine_for_id(self, mte_id) -> Optional[Machine]:
        if not isinstance(mte_id, int):
            return None
        return self._machines.get(mte_id)

    def compatibility_machine(self, mte_id: int) -> Optional[Machine]:
        """Registration-name fallback. Do not promote it to a class match."""
        if mte_id in self._machines:
            return None
        return _legacy_machine(mte_id, self, strict=True)

    def machine_for_class(self, class_name) -> Optional[Machine]:
        if not class_name:
            return None
        if class_name in self._by_class:
            return self._by_class[class_name]
        short = class_name.rsplit(".", 1)[-1]
        for machine in self._by_class.values():
            if machine.label == short:
                return machine
        return None

    def factory_for_class(self, class_name) -> bool:
        machine = self.machine_for_class(class_name)
        return bool(machine and machine.factory)

    def concrete_pipe_parent(self, machine: Machine) -> Optional[Machine]:
        """An add-on pipe can create instances of its concrete GT parent."""
        if machine.category != CATEGORY_PIPE:
            return None
        record = self._classes.get(machine.class_name.replace(".", "/"), {})
        base = self._by_class.get((record.get("super") or "").replace("/", "."))
        if base and base.category == CATEGORY_PIPE and not base.abstract:
            return base
        return None

    def resolve_signature(self, te: dict) -> Optional[Machine]:
        """Identify a machine whose ``mID`` is not in the profile."""
        keys = set(te)
        scores: Dict[str, int] = {}
        for key in keys:
            for class_name in self._signatures.get(key, ()):
                scores[class_name] = scores.get(class_name, 0) + 1
        if not scores:
            return None
        best_name, best_score = max(scores.items(), key=lambda item: item[1])
        machine = self._by_class.get(best_name)
        if machine is None:
            return None
        # Signature keys are unique across every concrete machine, so a single
        # hit is already strong evidence; two are required when the class has
        # enough keys to be distinctive (a legacy/renamed variant may be
        # missing one).
        required = min(2, len(machine.signature))
        if best_score < required:
            return None
        # A tie between two classes means the keys are not distinctive enough.
        tied = [name for name, score in scores.items() if score == best_score]
        if len(tied) > 1:
            return None
        return machine

    # -- schema ---------------------------------------------------------
    def schema(self, machine: Machine) -> Tuple[FieldSpec, ...]:
        is_pipe = machine.category == CATEGORY_PIPE
        cache_key = (machine.class_name or "legacy:%s" % (machine.ids,), is_pipe)
        cached = self._schema_cache.get(cache_key)
        if cached is not None:
            return cached
        specs: List[FieldSpec] = []
        seen: Dict[str, int] = {}

        def add(spec: FieldSpec):
            existing = seen.get(spec.name)
            if existing is None:
                seen[spec.name] = len(specs)
                specs.append(spec)
                return
            if specs[existing].key == spec.key:
                # same NBT key inherited twice: keep the most derived metadata
                specs[existing] = spec
                return
            # Two different NBT keys want the same display name (KubaTech writes
            # its own "progress" next to GregTech's mProgresstime). Keep both,
            # disambiguated, instead of silently dropping one.
            suffix = spec.key if spec.key != spec.name else spec.layer
            renamed = "%s_%s" % (spec.name, suffix)
            java_field = spec.java_field
            if java_field and java_field == specs[existing].java_field:
                # Both specs read the same Java field: the live value is
                # ambiguous, so fall back to the NBT key instead of reporting
                # the other machine mode's value under this name.
                java_field = ""
            spec = FieldSpec(
                key=spec.key, name=renamed, java_field=java_field,
                kind=spec.kind, layer=spec.layer, container=spec.container,
                bigint=spec.bigint, group=spec.group, dynamic=spec.dynamic,
            )
            if renamed not in seen:
                seen[renamed] = len(specs)
                specs.append(spec)

        # A pipe and a machine never share the same tile-entity host class, so
        # only the hosts that apply are folded in (BaseMetaPipeEntity does not
        # write mStoredEnergy, and BaseMetaTileEntity does not write mConnections).
        hosts = TE_HOST_PIPE if is_pipe else TE_HOST_MACHINE
        for host in hosts:
            for write in (self._te_schema.get(host, {}).get("writes") or ()):
                spec = _spec_from_write(write, host.rsplit("/", 1)[-1])
                if spec is not None:
                    add(spec)

        chain = []
        current = machine.class_name.replace(".", "/")
        guard = 0
        while current and guard < 32:
            chain.append(current)
            record = self._classes.get(current)
            if not record:
                break
            current = record.get("super") or ""
            guard += 1
        for internal in reversed(chain):
            record = self._classes.get(internal) or {}
            layer = internal.rsplit("/", 1)[-1]
            for write in ((record.get("nbt") or {}).get("writes") or ()):
                spec = _spec_from_write(write, layer)
                if spec is not None:
                    add(spec)

        result = tuple(specs)
        self._schema_cache[cache_key] = result
        return result

    def delegates(self, machine: Machine) -> Tuple[str, ...]:
        found: List[str] = []
        current = machine.class_name.replace(".", "/")
        guard = 0
        while current and guard < 32:
            record = self._classes.get(current) or {}
            for name in ((record.get("nbt") or {}).get("delegates") or ()):
                if name not in found:
                    found.append(name)
            current = record.get("super") or ""
            guard += 1
        return tuple(found)


def _spec_from_write(write: dict, layer: str) -> Optional[FieldSpec]:
    key = str(write.get("key") or "")
    if not key:
        return None
    if write.get("container"):
        return None
    if key in ("Inventory", "nbtVersion"):
        # Hundreds of stacks / bookkeeping: the extractor summarises or drops it.
        return None
    java_field = str(write.get("field") or "")
    field_desc = str(write.get("fieldDesc") or "")
    # The Java field name is the canonical output name only when it is a plain
    # value. Fields whose Java type is a wrapper (TecTech's ParameterOut, lists,
    # custom holders) cannot be read by the live probe and their NBT key is the
    # meaningful name.
    simple_field = field_desc in ("Z", "B", "S", "I", "J", "F", "D") or field_desc in (
        "Ljava/lang/String;", "Ljava/math/BigInteger;")
    # fieldLocal=False means the value came from another object (e.g.
    # starMatter.fluidStack): the key is the meaningful name and the live probe
    # cannot supply that value anyway.
    if simple_field and write.get("fieldLocal") is False:
        simple_field = False
    canonical_source = java_field if (java_field and simple_field) else key
    name = FIELD_ALIASES.get(canonical_source, canonical_source)
    kind = str(write.get("kind") or "tag")
    if write.get("bigint"):
        kind = "bigint"
    dynamic = str(write.get("dynamic") or "")
    if dynamic == "true":
        dynamic = "prefix"
    if dynamic:
        # Keys built at runtime: "mOutputItem"+i is a prefix, i+"itemStack" a
        # suffix. Report every matching key under a wildcard name.
        name = "%s*" % key if dynamic == "prefix" else "*%s" % key
    return FieldSpec(
        key=key,
        name=name,
        java_field=java_field if simple_field else "",
        kind=kind,
        layer=layer,
        bigint=bool(write.get("bigint")),
        group=FIELD_GROUPS.get(name, "detail"),
        dynamic=dynamic,
    )


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
class Registry:
    """All installed profiles plus the resolution rules."""

    def __init__(self, profiles: Sequence[Profile] = ()):
        self.profiles: List[Profile] = list(profiles)
        self.profiles.sort(key=lambda profile: _version_key(profile.pack))
        self._id_cache: Dict[Tuple[str, int], Tuple[Machine, Optional[Profile]]] = {}
        self._id_support: Dict[int, int] = {}
        self.exact_names = frozenset(
            name.casefold() for pack in self.profiles
            for machine in (*pack._by_class.values(), *pack._machines.values())
            for name in (machine.class_name, machine.label, machine.display, machine.display_zh)
            if name
        )
        spellings = {}
        classes_by_identity = {}
        for pack in self.profiles:
            for machine in (*pack._by_class.values(), *pack._machines.values()):
                # When two packs only differ by Java package, an auto scan
                # must save the actual class to preserve qualified selectors.
                identity = (machine.label, machine.category, machine.display,
                            machine.display_zh or machine.display)
                classes_by_identity.setdefault(identity, set()).add(machine.class_name)
                for name in (machine.class_name, machine.class_name.rsplit(".", 1)[-1], machine.label):
                    if name:
                        spellings.setdefault(name.casefold(), set()).add(name)
        self.ambiguous_names = {key: frozenset(values) for key, values in spellings.items()
                                if len(values) > 1}
        self.ambiguous_classes = frozenset(key[0] for key, values in classes_by_identity.items()
                                           if len(values) > 1)

    @classmethod
    def installed(cls) -> "Registry":
        profiles = []
        if os.path.isdir(PROFILE_DIR):
            for name in sorted(os.listdir(PROFILE_DIR)):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(PROFILE_DIR, name)
                try:
                    with open(path, encoding="utf-8") as handle:
                        payload = json.load(handle)
                except (OSError, ValueError):
                    continue
                if isinstance(payload, dict) and payload.get("classes"):
                    profiles.append(Profile(payload, path))
        return cls(profiles)

    @property
    def packs(self) -> List[str]:
        return [profile.pack for profile in self.profiles]

    def default(self) -> Optional[Profile]:
        return self.profiles[-1] if self.profiles else None

    def machine_for_id(self, mte_id):
        """First profile (newest first) that maps this meta id."""
        for profile in reversed(self.profiles):
            machine = profile.machine_for_id(mte_id)
            if machine is not None:
                return machine
        return None

    def machine_for_class(self, class_name):
        for profile in reversed(self.profiles):
            machine = profile.machine_for_class(class_name)
            if machine is not None:
                return machine
        return None

    def profile_named(self, pack) -> Optional[Profile]:
        for profile in self.profiles:
            if profile.pack == pack:
                return profile
        return None

    def id_support(self, mte_id: int) -> int:
        """How many installed profiles map this meta id (cached)."""
        known = self._id_support.get(mte_id)
        if known is None:
            known = sum(1 for item in self.profiles
                        if item.machine_for_id(mte_id) is not None)
            self._id_support[mte_id] = known
        return known

    def resolve(self, te: dict, profile: Optional[Profile] = None, *, vote=True):
        """Return ``(machine, profile)`` for a tile entity compound."""
        if not gt_identity(te) or type(te.get("mID")) is not int:
            return None, None
        state = _scan_state()
        locked = _locked_profile(self) if profile is None else None
        candidates = [profile] if profile is not None else (
            [locked] if locked is not None else self.profiles)
        candidates = [item for item in candidates if item is not None]
        is_pipe = te.get("id") in PIPE_HOSTS
        mte_id = te.get("mID")
        # Only a pure meta-id lookup is cacheable: signature/evidence resolution
        # depends on the tile entity contents, not just on the id.
        if locked is not None and isinstance(mte_id, int) and self.id_support(mte_id) > 1:
            scores = [_evidence(p, m, te) for p in self.profiles
                      for m in [p.machine_for_id(mte_id)] if _matches_host(m, is_pipe)]
            if scores and scores.count(max(scores)) > 1:
                _record_ambiguous(state)
        cache_key = None
        if profile is not None or locked is not None:
            if isinstance(mte_id, int):
                pack = (profile or locked).pack
                cache_key = (pack, mte_id)
                known = self._id_cache.get(cache_key)
                if known is not None and _matches_host(known[0], is_pipe):
                    return known
        ranked = []
        # Newest profile first: when two packs map the same id to different
        # classes, the newest pack wins ties (it is the one being played).
        direct = True
        for item in reversed(candidates):
            machine = item.machine_for_id(mte_id) if mte_id is not None else None
            if machine is None:
                direct = False
                machine = item.resolve_signature(te)
            if _matches_host(machine, is_pipe):
                ranked.append((item, machine))
        if not ranked:
            selected = profile or locked or self.default()
            # Do not reintroduce an incompatible direct match through its
            # registration name (e.g. WIREMILL also starts with WIRE).
            if not is_pipe or not any(item.machine_for_id(mte_id) for item in candidates):
                legacy = _legacy_machine(mte_id, selected,
                                         strict=profile is not None or locked is not None)
                # Deliberately not cached: another tile entity with the same
                # unmapped id may still be identifiable from its NBT signature.
                if _matches_host(legacy, is_pipe):
                    return legacy, selected
            if is_pipe:
                # Preserve the pipe schema even if the id is unknown or
                # inconsistent with the selected pack.
                return Machine(
                    class_name="",
                    category=CATEGORY_PIPE,
                    label="GTMetaPipe",
                    ids=(mte_id,),
                    legacy=True,
                ), selected
            return None, None
        if len(ranked) == 1:
            resolved = (ranked[0][1], ranked[0][0])
            if cache_key is not None and direct:
                self._id_cache[cache_key] = resolved
            return resolved
        # Several packs know this machine: prefer the one whose own NBT keys
        # actually appear in the tile entity (packs rename/reshuffle classes).
        scores = [(_evidence(item, machine, te), index)
                  for index, (item, machine) in enumerate(ranked)]
        best = max(score for score, _index in scores)
        winners = [index for score, index in scores if score == best]
        if profile is None:
            if len(winners) == 1:
                if vote:
                    _record_decisive(self, ranked[winners[0]][0])
            else:
                _record_ambiguous(state)
        best_index = winners[0]
        return ranked[best_index][1], ranked[best_index][0]

    def resolve_live(self, machine_class: str, fields: Optional[dict] = None,
                     profile: Optional[Profile] = None):
        candidates = [profile] if profile is not None else self.profiles
        candidates = [item for item in candidates if item is not None]
        class_name = machine_class if isinstance(machine_class, str) else ""
        mte_id = (fields or {}).get("mID")
        # 1. exact fully-qualified class name (the probe sends it) -- unless the
        # class is a *factory* (one class, many machines: MTEBasicMachineWithRecipe
        # covers ~490 single-block machines). For those the meta id is the only
        # thing that identifies the machine, so it must be consulted first or the
        # live sample loses its identity and never matches the offline snapshot.
        if class_name and type(mte_id) is int:
            # Prefer an agreement on both identifiers. Some classes retained
            # their name while moving to a smaller set of IDs in newer packs.
            for item in reversed(candidates):
                registered = item.machine_for_id(mte_id)
                if registered and registered.class_name == class_name:
                    return registered, item
        if class_name:
            for item in reversed(candidates):
                record = item._by_class.get(class_name)
                if record is not None and not record.factory:
                    if record.category == CATEGORY_PIPE:
                        registered = item.machine_for_id(mte_id)
                        if registered and item.concrete_pipe_parent(registered) is record:
                            return registered, item
                    return record, item
        # 2. meta id from the sample (authoritative when class names collide
        #    between GT and add-ons, e.g. two MTELargeTurbineGas classes)
        if isinstance(mte_id, int):
            for item in reversed(candidates):
                machine = item.machine_for_id(mte_id)
                if machine is not None:
                    return machine, item
        if class_name:
            for item in reversed(candidates):
                record = item._by_class.get(class_name)
                if record is not None:
                    return record, item
        # 3. simple class name / label
        if class_name:
            for item in reversed(candidates):
                machine = item.machine_for_class(class_name)
                if machine is not None:
                    return machine, item
        # 4. NBT signature
        if fields:
            for item in reversed(candidates):
                machine = item.resolve_signature(fields)
                if machine is not None:
                    return machine, item
        return None, None

    def schema(self, machine: Machine, profile: Profile):
        return profile.schema(machine)


PIPE_HOSTS = frozenset(("BaseMetaPipeEntity", "gregtech:BaseMetaPipeEntity",
                       "gregtech.api.metatileentity.BaseMetaPipeEntity"))
GT_HOSTS = PIPE_HOSTS | frozenset((
    "BaseMetaTileEntity", "gregtech:BaseMetaTileEntity",
    "gregtech.api.metatileentity.BaseMetaTileEntity",
    "gt.blockmachines", "gregtech:gt.blockmachines",
))


def validate_offline_machine(text):
    """Offline selectors accept a single ID. Never join digits across punctuation."""
    name = (text or "").strip()
    if not name or name.removeprefix("-").isdecimal():
        return
    if (any(ch.isdecimal() for ch in name) and not any(ch.isalpha() for ch in name)
            or re.search(r"(?:^|[,，])\s*[+-]?\d+\s*(?:[,，]|$)", name)):
        raise ValueError("invalid offline --machine %r: use one decimal ID or one machine name" % text)


def canonical_machine_name(text):
    """Fold selectors unless distinct registered identities differ only in case."""
    name = (text or "").strip()
    folded = name.casefold()
    if not folded:
        return folded
    choices = registry().ambiguous_names.get(folded)
    if not choices:
        return folded
    if name not in choices:
        raise ValueError("ambiguous machine %r, use an ID or exact spelling: %s" %
                         (name, ", ".join(sorted(choices))))
    return name


def gt_identity(te):
    """Keep the namespace. Unlabelled, partial compounds may carry just an mID."""
    host = te.get("id")
    if host is None or host == "":
        return type(te.get("mID")) is int
    return isinstance(host, str) and host in GT_HOSTS


def invalid_gt_id(te):
    """An identified GT host with no usable ID cannot exclude a numeric target."""
    if type(te.get("mID")) is int:
        return False
    if te.get("id") not in (None, ""):
        return gt_identity(te)
    if "mID" in te:
        return True
    # A partial export with just the two progress counters can still be
    # recognized as a GT multiblock. It provides no evidence about its ID.
    from .extractors.generic import has_multiblock_progress
    return has_multiblock_progress(te)


def _matches_host(machine: Optional[Machine], pipe_host: bool) -> bool:
    """An explicit pipe host excludes machines. A shared GT host accepts both."""
    return machine is not None and (not pipe_host or machine.category == CATEGORY_PIPE)


def _evidence(profile: Profile, machine: Machine, te: dict) -> int:
    """How many keys of this machine's *flattened* schema are present in *te*.

    Counting only the class's own writes ignores inherited fields, which is most
    of a multiblock's state (and makes ties resolve to the oldest profile).
    """
    cache_key = (machine.class_name, machine.category)
    keys = profile._evidence_keys.get(cache_key)
    if keys is None:
        keys = frozenset(spec.key for spec in profile.schema(machine))
        profile._evidence_keys[cache_key] = keys
    return len(keys.intersection(te))


def _version_key(pack: str):
    parts = []
    for chunk in str(pack).replace("-", ".").split("."):
        parts.append(int(chunk) if chunk.isdigit() else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


# --------------------------------------------------------------------------- #
# active profile (thread local) + auto pack lock
# --------------------------------------------------------------------------- #
class _Unset:
    """Sentinel: 'this thread never chose a profile'."""

    __slots__ = ()

    def __repr__(self):  # pragma: no cover - debugging aid
        return "<unset>"


_UNSET = _Unset()

_REGISTRY = None
_ACTIVE = None  # threading.local, created lazily
_GLOBAL_PROFILE = _UNSET


class _ScanState:
    """Per-thread auto-detection state for one scan."""

    __slots__ = ("depth", "auto")

    def __init__(self):
        self.depth = 0
        self.auto = None


def _active_state():
    global _ACTIVE
    import threading

    if _ACTIVE is None:
        _ACTIVE = threading.local()
    return _ACTIVE


def _scan_state() -> _ScanState:
    state = getattr(_active_state(), "scan", None)
    if state is None:
        state = _ScanState()
        _active_state().scan = state
    return state


def begin_scan() -> None:
    """Open an auto-detection scope (nested calls only bump a counter)."""
    state = _scan_state()
    if state.depth == 0:
        state.auto = {"pack": None, "votes": {}, "pending": None, "ambiguous": 0}
    state.depth += 1


def end_scan() -> None:
    state = _scan_state()
    state.depth = max(0, state.depth - 1)
    if state.depth == 0:
        state.auto = None


class scan_scope:
    """``with scan_scope():`` -- scopes one scan's auto-detection state."""

    def __enter__(self):
        begin_scan()
        return self

    def __exit__(self, *_exc):
        end_scan()
        return False


def scan_report() -> dict:
    """What auto mode learned during the current scan."""
    auto = _scan_state().auto or {}
    return {
        "profile": auto.get("pack"),
        "votes": dict(auto.get("votes") or {}),
        "ambiguous": int(auto.get("ambiguous") or 0),
    }


def profile_from_level(world) -> Optional[Profile]:
    """Match the exact GT jar version recorded by Forge, never the directory name."""
    try:
        fml = world.level_root.get("FML")
    except (AttributeError, EOFError, OSError, ValueError, zipfile.BadZipFile, zlib.error):
        return None
    mods = fml.get("ModList") if isinstance(fml, dict) else None
    if not isinstance(mods, list):
        return None
    versions = {
        mod["ModVersion"] for mod in mods
        if isinstance(mod, dict) and mod.get("ModId") in ("gregtech_nh", "gregtech")
        and isinstance(mod.get("ModVersion"), str)
    }
    matches = [p for p in registry().profiles
               if any(p.gt_jar == "gregtech-%s.jar" % version for version in versions)]
    return matches[0] if len(matches) == 1 else None


def prepare_scan_profile(world) -> bool:
    """Apply the world header once. Return whether machine evidence is still needed."""
    state = _scan_state()
    if get_active_profile() or not state.auto or len(registry().profiles) < 2:
        return False
    if not state.auto.get("prepared"):
        state.auto["prepared"] = True
        profile = profile_from_level(world)
        if profile is not None:
            state.auto["pack"] = profile.pack
    return not state.auto["pack"]


def infer_scan_profile(world, dims, cancel=None):
    """Recover the same pack for a standalone detail lookup on a metadata-free save."""
    from .core.world import iter_scan_rows
    from .core.region import RegionError
    if not prepare_scan_profile(world):
        return
    try:
        for (_, _, _, te), unique in iter_scan_rows(world, dims, needle=b"mID", cancel=cancel):
            if unique and type(te.get("mID")) is int:
                resolve_machine(te)
                if _locked_pack():
                    break
    except (OSError, RegionError, zipfile.BadZipFile, zlib.error):
        # A different region cannot invalidate an already-read tile entity.
        pass


def finish_profile_detection() -> bool:
    """Reset tentative ambiguity counts before replaying candidates under the lock."""
    auto = _scan_state().auto
    if not auto or not auto.get("pack"):
        return False
    auto["ambiguous"] = 0
    return True


def _locked_pack() -> Optional[str]:
    auto = _scan_state().auto
    return auto.get("pack") if auto else None


def _locked_profile(registry_obj: "Registry") -> Optional[Profile]:
    pack = _locked_pack()
    if not pack:
        return None
    return registry_obj.profile_named(pack)


def _record_ambiguous(state: _ScanState) -> None:
    auto = state.auto
    if auto:
        auto["ambiguous"] = int(auto.get("ambiguous") or 0) + 1


def _record_decisive(registry_obj: "Registry", profile: Profile) -> None:
    """Vote for a pack; pin the whole scan once enough machines agree."""
    auto = _scan_state().auto
    if not auto or auto.get("pack"):
        return
    votes = auto["votes"]
    votes[profile.pack] = votes.get(profile.pack, 0) + 1
    pending = auto.get("pending")
    if pending != profile.pack:
        auto["pending"] = profile.pack
        auto["pending_count"] = 1
    else:
        auto["pending_count"] = int(auto.get("pending_count") or 1) + 1
    if int(auto.get("pending_count") or 0) >= AUTO_LOCK_CONFIRMATIONS:
        auto["pack"] = profile.pack


def set_active_profile(profile: Optional[Profile]) -> None:
    """Pin one pack profile for the current thread (a scan job / live reader).

    ``None`` means "auto": resolve per machine, with the auto-lock described in
    the module docstring.  Setting a profile (or explicitly resetting it) also
    drops any auto lock the current scan had acquired.
    """
    _active_state().profile = profile
    state = _scan_state()
    state.auto = None


def set_global_profile(profile: Optional[Profile]) -> None:
    """Pin a profile for every thread (used by ``gtnh-inspect ... --profile``).

    The GUI serves requests on worker threads, so a thread-local pin set on the
    main thread would be invisible there.
    """
    global _GLOBAL_PROFILE
    _GLOBAL_PROFILE = _UNSET if profile is None else profile


def get_active_profile() -> Optional[Profile]:
    local = getattr(_active_state(), "profile", _UNSET)
    resolved = local if local is not _UNSET else _GLOBAL_PROFILE
    return None if resolved is _UNSET else resolved


def global_profile() -> Optional[Profile]:
    """The process-wide default set by ``gtnh-inspect ... --profile`` (or None)."""
    return None if _GLOBAL_PROFILE is _UNSET else _GLOBAL_PROFILE


def is_profile_pinned() -> bool:
    return get_active_profile() is not None


def registry() -> Registry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = Registry.installed()
    return _REGISTRY


def reload_registry() -> Registry:
    global _REGISTRY
    _REGISTRY = Registry.installed()
    return _REGISTRY


def profile_for_pack(pack: Optional[str]) -> Optional[Profile]:
    if not pack:
        return None
    return registry().profile_named(pack)


def resolve_machine(te: dict, profile: Optional[Profile] = None, *, vote=True):
    return registry().resolve(te, profile if profile is not None else get_active_profile(), vote=vote)


def machine_label(te: dict) -> str:
    """Human label for legacy code paths (``GTMachine``/``GTMultiblock``)."""
    machine, _profile = resolve_machine(te)
    if machine is not None:
        return machine.label
    return "GTMachine" if "mID" in te else ""


def legacy_name(te: dict) -> Optional[str]:
    """Fallback extractors must respect the same pack as the schema lookup."""
    mte_id = te.get("mID")
    if type(mte_id) is not int:
        return None
    selected = get_active_profile() or _locked_profile(registry())
    if selected is not None:
        return selected._id_names.get(str(mte_id))
    return mte_name(mte_id)


def _bigint(value):
    if isinstance(value, (bytes, bytearray)):
        # Java BigInteger(byte[]) rejects an empty representation. A
        # real zero has a sign byte; int.from_bytes(b"") would invent it.
        if not value:
            return INVALID_READING
        return int.from_bytes(bytes(value), "big", signed=True)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?[0-9]+", text):
            try:
                return int(text)
            except ValueError:
                return INVALID_READING
    return value if type(value) is int else INVALID_READING


#: ForgeDirection ordinals: the probe reports the enum name, a save stores the int.
FORGE_DIRECTIONS = {
    "DOWN": 0, "UP": 1, "NORTH": 2, "SOUTH": 3, "WEST": 4, "EAST": 5, "UNKNOWN": 6,
}


def normalize_value(spec: FieldSpec, value):
    """Coerce a raw NBT/live value according to its schema kind."""
    if value is None:
        return None
    if spec.kind == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, float) and not math.isfinite(value):
            # Keep the invalid reading until normalize_measurements records
            # both the underlying field and any public aliases.
            return value
        # A nonzero counter is not evidence that a boolean flag was set.
        if scalar_valid("int", value) and value in (0, 1):
            return bool(value)
        return INVALID_READING
    if (spec.key in ("mFacing", "mMainFacing") and isinstance(value, str)
            and value.upper() in FORGE_DIRECTIONS):
        # mFacing / mMainFacing: live emits "NORTH", saves store 2.
        return FORGE_DIRECTIONS[value.upper()]
    if spec.kind == "bigint" or (spec.bigint and spec.kind == "bytes"):
        return _bigint(value)
    if spec.kind == "bytes":
        if isinstance(value, (bytes, bytearray)):
            from .core.byte_values import ByteArrayView
            return ByteArrayView(value)
        return value
    if spec.kind in ("int", "long", "short", "byte", "float", "double"):
        # A wildcard is a name pattern, not proof of a scalar's type.
        if spec.dynamic:
            return value
        return value if scalar_valid(spec.kind, value) else INVALID_READING
    return value


def read_spec(te: dict, spec: FieldSpec, live: bool = False):
    """Read one field from a tile entity compound or a live probe field map."""
    if live and spec.java_field:
        if spec.java_field in te:
            return normalize_value(spec, te[spec.java_field])
        # fall through: the live map may still contain the NBT key
    if spec.key in te:
        if not live and spec.name in ("totalRun", "lastWorkingTick"):
            # Keep corrupt counters visible for diagnosis. Offline evidence
            # flags their type separately before running any filters.
            return te[spec.key]
        return normalize_value(spec, te[spec.key])
    return None
