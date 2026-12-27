"""Fields available after profile extraction and machine-specific decoding."""

from __future__ import annotations

import re
from functools import lru_cache

from .machine_decoders import (
    DECODER_RENAMES, EOH_COUNTERS, EOH_JAVA_NAMES, EOH_NAMES, EOH_PREFIX, decoder_name,
)
from .machines import CATEGORY_PIPE, FIELD_GROUPS, Machine, Profile, registry
from .measurements import GENERIC_KINDS, NUMERIC_KINDS


# The CLI accepts scalar operands. A position or a collection is not
# comparable to a scalar, even when the requested area has no rows.
ROW_CONTAINERS = frozenset(("fields", "pos", "chunk", "byte_paths", "invalid_fields", "source_identity",
                            "preview_hashes", "preview_kinds", "preview_equality"))
INVENTORY_COUNTS = frozenset(("inventory.itemCount", "inventory.slotsUsed", "inventory.slots"))


# Only report units established by the source quantity. For example, chance
# fields are kept as supplied by the game, without a percentage conversion.
_DETAILS = {
    "progress": ("Elapsed processing time for the current recipe", "tick"),
    "max": ("Total processing time for the current recipe", "tick"),
    "totalRun": ("Recorded runtime counter", "tick"),
    "lastWorkingTick": ("Recorded last working tick", "tick"),
    "idleSinceStop": ("Runtime minus the last working tick", "tick"),
    "ticksUntilPacketLossFail": ("Time left before packet loss fails the research", "tick"),
    "mEUT": ("Machine power rate", "EU/t"),
    "lEUt": ("Long-precision machine power rate", "EU/t"),
    "inputEUt": ("Input power rate", "EU/t"),
    "baseEUt": ("Base power rate", "EU/t"),
    "mStoredEnergy": ("Stored energy", "EU"),
    "usedEU": ("Recorded energy used", "EU"),
    "outputEU": ("Recorded energy output", "EU"),
    "mID": ("GregTech meta tile entity id", None),
    "shutdown": ("Last shutdown reason key", None),
    "checkRecipe": ("Recipe check result key", None),
    "machineName": ("Resolved machine label", None),
    "machineClass": ("Fully qualified class saved for ambiguous offline labels", None),
    "machineCategory": ("Machine category in the profile", None),
    "machineDisplay": ("Display name", None),
    "machineDisplayZh": ("Chinese display name when distinct", None),
    "machineIds": ("Associated meta tile entity ids", None),
    "inventory": ("Inventory summary with slots, slotsUsed and itemCount", None),
    "extra": ("Preview of values outside the profile schema", None),
    "rocketTier": ("Rocket tier for the current recipe", None),
    "recipeSuccessChance": ("Recorded recipe success chance", None),
    "outputItems": ("Queued item count", None),
    "outputFluids": ("Queued fluid count", None),
    "computationProgress": ("Approximate fraction. Only a zero remainder is complete", None),
    "historySize": ("Full history length before preview limits", None),
    "inventoryData": ("Machine-specific lowercase inventory tag", None),
    "controllerDetails": ("Controller data other than the block coordinates", None),
}

_ALIASES = {
    "active": ("mActive", "bool"), "works": ("mWorks", "bool"),
    "wasShutdown": ("mWasShutdown", "bool"), "owner": ("mOwnerName", "string"),
    "ownerUuid": ("mOwnerUuid", "string"), "shutdown": ("shutDownReason", "string"),
    "checkRecipe": ("checkRecipeResult", "string"), "inputDisabled": ("mInputDisabled", "bool"),
    "outputDisabled": ("mOutputDisabled", "bool"), "softMallet": ("mSoftMallet", "bool"),
}

# The extractor can also flatten scalar children of a small NBT compound.
# These are optional. Indexed names depend on the contents of the save.
_ITEM = {"id": "int", "Count": "int", "Damage": "int"}
_CHILDREN = {
    "shutDownReason": {"key": "string", "wasCritical": "byte", "amount": "int", "required": "string"},
    "checkRecipeResult": {"key": "string", "success": "byte", "persistsOnShutdown": "byte"},
    "master": {"x": "int", "y": "int", "z": "int"},
    "Type": _ITEM, "itemStack": _ITEM, "weaponCache": _ITEM, "lockedItem": _ITEM,
    "whitelist": {"Size": "int"},
    "eDATA": {"qHistory": "int"},
    "inputPlasmas": {"numberOfPlasmas": "long"},
}
_INDEXED = {
    "eDATA": {"qX{index}": "int", "qY{index}": "int", "qZ{index}": "int"},
    "inputPlasmas": {"{index}fluidAmount": "long"},
}


def compound_child_kind(parent, child):
    """Resolve a real child against exactly the same shapes as the CLI catalog."""
    kind = _CHILDREN.get(parent, {}).get(child)
    if kind or parent not in _INDEXED or not re.search("[0-9]", child):
        return kind
    return _INDEXED[parent].get(re.sub("[0-9]+", "{index}", child, count=1))


def stack_id(name):
    """A Forge item ID may be a registry name as well as a numeric ID."""
    parent, _, key = name.partition(".")
    return key == "id" and _CHILDREN.get(parent) is _ITEM


def indexed_member(key, direction, name):
    """Only the declared numbered series has a scalar contract."""
    if direction == "prefix" and name.startswith(key):
        index = name[len(key):]
    elif direction == "suffix" and name.endswith(key):
        index = name[:-len(key)]
    else:
        return False
    return index.isascii() and index.isdecimal()


def _field(name, kind, inputs=(), *, source="derived", live=False, **details):
    item = {"name": name, "kind": kind, "source": source, "live": live,
            "group": FIELD_GROUPS.get(name, "detail"), **details}
    if inputs:
        item["from"] = list(inputs)
    return item


def _add(fields, name, kind, *inputs, decoder=None, **details):
    """A computed name is only available if this profile supplies its inputs."""
    if name in fields or not all(key in fields for key in inputs):
        return
    live = all(fields[key]["live"] for key in inputs)
    if decoder:
        details.update(source="decoder", decoder=decoder)
    fields[name] = _field(name, kind, inputs, live=live, **details)


def _move(fields, old, new, decoder):
    """A rename replaces the public name, retaining the original NBT key and Java field."""
    if old == new or old not in fields:
        return
    item = fields.pop(old)
    item.update(name=new, source="decoder", decoder=decoder)
    item["from"] = [old]
    fields.setdefault(new, item)


def _common(fields, machine):
    for name, (key, kind) in _ALIASES.items():
        _add(fields, name, kind, key)
    _add(fields, "idleSinceStop", "long", "totalRun", "lastWorkingTick")
    # Long-power controllers expose both inherited mEUt and lEUt. Extraction
    # prefers the full-width value for the public mEUT field.
    if fields.get("lEUt", {}).get("key") == "mEUt":
        fields["mEUT"] = dict(fields["lEUt"], name="mEUT", source="derived", group="power")
        fields["mEUT"]["from"] = ["lEUt"]

    # A Lapotronic Supercapacitor has a native BigInteger named "stored".
    name = "storedEntries" if "stored" in fields else "stored"
    fields[name] = _field(
        name, "tag", ["stored.*"], live=True, key="stored.", dynamic="prefix",
        description=f"Stored quantities by key, e.g. {name}.fluid.hydrogen",
    )
    if "inventory" in fields:
        fields["inventoryData"] = dict(fields.pop("inventory"), name="inventoryData")
        sources = ["Inventory"]
    else:
        sources = ["Inventory", "inventory"]
    fields["inventory"] = _field("inventory", "tag", sources, live=True)
    fields["extra"] = _field("extra", "tag", live=True)
    if machine.label in registry().ambiguous_classes:
        fields["machineClass"] = _field("machineClass", "string", source="registry")
    names = ["machineName", "machineCategory"]
    if machine.display or machine.factory:
        names.append("machineDisplay")
    if machine.display_zh and machine.display_zh != machine.display:
        names.append("machineDisplayZh")
    if machine.ids or machine.category == CATEGORY_PIPE:
        names.append("machineIds")
    for name in names:
        kind = "list" if name == "machineIds" else "string"
        fields[name] = _field(name, kind, source="registry", live=True)


def _machine_fields(fields, family):
    """Special output shapes that cannot be described by direct field moves."""
    for old, new in DECODER_RENAMES.get(family, {}).items():
        _move(fields, old, new, family)

    if family == "MTEEyeOfHarmony":
        for name in list(fields):
            if name.startswith(EOH_PREFIX):
                suffix = name[len(EOH_PREFIX):]
                _move(fields, name, EOH_NAMES.get(suffix, suffix), family)
        for old, new in EOH_JAVA_NAMES.items():
            _move(fields, old, new, family)
        for container, key in EOH_COUNTERS.items():
            _add(fields, EOH_NAMES[key], "long", container, decoder=family,
                 key=EOH_PREFIX + key, container=EOH_PREFIX + container)
        # Prefix removal runs on the flattened keys as well. Only the whole
        # compound gets the short name, e.g. starMatter and recipeStarMatter.Amount.
        for suffix in ("recipeStarMatter", "recipeStellarPlasma"):
            for key, kind in (("Amount", "int"), ("FluidName", "string")):
                _add(fields, suffix + "." + key, kind, EOH_NAMES[suffix], decoder=family,
                     key=key, container=EOH_PREFIX + suffix)
    elif family == "MTEQuantumComputer":
        if "computation" in fields and "eAvailableData" in fields:
            fields["computation"].update(
                live=fields["eAvailableData"]["live"], fallback=["eAvailableData", "availableData"],
            )
        _add(fields, "availableComputation", "double", "computation", decoder=family)
    elif family == "MTEResearchStation":
        _add(fields, "computationProgress", "double", "computationRequired",
             "computationRemaining", decoder=family)
    elif family == "MTEPurificationUnitBase" and "controller" in fields:
        _add(fields, "controllerDetails", "tag", "controller", decoder=family)
        fields["controller"].update(
            kind="list", source="decoder", decoder=family, live=True,
            description="Controller block coordinates [x, y, z]",
            java_fields=["controllerX", "controllerY", "controllerZ"],
        )
    elif family in ("MTEBasicTank", "MTEBasicMachine", "MTETankTFFT"):
        _add(fields, "fluid", "tag", "mFluid", decoder=family)
        if family == "MTEBasicMachine":
            _add(fields, "outputFluid", "tag", "mOutputFluid", decoder=family)
            _add(fields, "fluidOut", "tag", "mFluidOut", decoder=family)
    elif family == "MTEPCBFactory":
        for before, after in (("mBioChamber", "bioChamber"), ("mCoolingTower", "coolingTower")):
            _add(fields, after, "list", before, decoder=family,
                 description="Block coordinates [x, y, z]")
    elif family == "MTEForgeOfGods":
        keys = [key for key in ("*storedUpgradeItem", "*stacksizeOfStoredUpgradeItems")
                if key in fields]
        if keys:
            fields["upgrades"] = _field("upgrades", "tag", keys, source="decoder", decoder=family)
            for key in keys:
                del fields[key]
    elif family == "MTEBECIONode":
        _move(fields, "nanite*", "nanites", family)
    elif family == "MTEBECStorage":
        _add(fields, "condensateStacks", "tag", "condensate", decoder=family)
    elif family == "MTENanochipAssemblyComplex":
        _add(fields, "historySize", "int", "history", decoder=family)
    elif family == "MTEExoFoundry":
        modules = [name for name in ("module1OR", "module2OR", "module3OR", "module4OR")
                   if name in fields]
        if modules:
            _add(fields, "activeModules", "list", *modules, decoder=family)
    elif family == "MTEDroneCentre":
        # This count can also be a standalone NBT key omitted from the profile.
        fields.setdefault("productionSize", _field("productionSize", "int", ["size"],
                                                    source="decoder", decoder=family, key="size"))
    elif family == "MTEAdvAssLine":
        _move(fields, "mProgressTimeArray*", "progressTimes", family)


def _compound_fields(fields, wanted):
    for parent, children in _CHILDREN.items():
        if parent not in fields or fields[parent]["kind"] != "tag":
            continue
        container = fields[parent]["key"]
        if parent in _INDEXED:
            patterns = _INDEXED[parent]
            fields[parent]["child_patterns"] = dict(patterns)
            children = dict(children)
            for name in wanted or ():
                root, _, child = name.partition(".")
                if root == parent:
                    kind = compound_child_kind(root, child)
                    if kind:
                        children[child] = kind
        for child, kind in children.items():
            _add(fields, parent + "." + child, kind, parent, key=child, container=container)
    for name in wanted or ():
        root, _, child = name.partition(".")
        item = fields.get(root, {})
        if item.get("item_kind") and indexed_member(item["key"], item["dynamic"], child):
            _add(fields, name, item["item_kind"], root, key=child, container=root)


def describe_fields(profile: Profile, machine: Machine, wanted=None) -> list:
    """Return possible output fields. A specific machine may omit optional values."""
    fields = {}
    for spec in profile.schema(machine):
        if spec.container:
            continue
        item = dict(vars(spec), live=spec.live, source="profile")
        if spec.dynamic:
            # Wildcard matches are grouped by their original key in a dictionary.
            item.update(kind="tag", item_kind=spec.kind)
        fields[spec.name] = item
    _common(fields, machine)
    _machine_fields(fields, decoder_name(machine, profile))
    _compound_fields(fields, wanted)
    result = []
    for name, item in fields.items():
        if wanted and name not in wanted:
            continue
        if name in _DETAILS:
            item["description"], unit = _DETAILS[name]
            if unit:
                item["unit"] = unit
        result.append(item)
    return result


@lru_cache(maxsize=8)
def _predicate_kinds(profile_name):
    """Public predicate domains, including decoded fields and aliases."""
    catalog = registry()
    pinned = catalog.profile_named(profile_name)
    numbers, flags, nested = set(), set(), set()
    domains = {name: {kind} for name, kind in GENERIC_KINDS.items()}
    for profile in ([pinned] if pinned else catalog.profiles):
        for machine in profile._by_class.values():
            if machine.abstract:
                continue
            for item in describe_fields(profile, machine):
                name, kind = item["name"], item["kind"]
                domains.setdefault(name, set()).add(kind)
                if kind == "bool":
                    flags.add(name)
                elif kind in NUMERIC_KINDS:
                    numbers.add(name)
                if item.get("container") or item.get("fallback"):
                    nested.add(name)
    return frozenset(numbers), frozenset(flags), frozenset(nested), domains


@lru_cache(maxsize=8)
def scalar_fields(profile_name=None):
    """Public numeric and boolean fields, including decoder aliases."""
    numbers, flags, _, _ = _predicate_kinds(profile_name)
    return numbers | flags


def unchecked_filter(name, value, profile_name, *, fallback=False):
    """Could a pre-1.4 filter have discarded a row without checking its type?"""
    if fallback and name in GENERIC_KINDS and name not in (
            "progress", "max", "totalRun", "lastWorkingTick", "mEUT", "idleSinceStop", "mID",
            "stored", "extra"):
        return True
    numbers, flags, nested, _ = _predicate_kinds(profile_name)
    if name in nested or name in flags:
        return True
    if name in numbers:
        return isinstance(value, (str, bool))
    return (name in ("productionSize", "availableComputation", "runtime_full_class")
            or "." in name and not name.startswith("inventory."))


def incompatible_operands(rules, machine=None, profile=None):
    """An empty selection cannot type-check its predicates against real rows."""
    names = {key.removeprefix("fields.") for key, _, _ in rules}
    kinds = {"mID": {"int"}, "machine": {"string"}, "dim": {"string"}}
    for key in INVENTORY_COUNTS:
        kinds[key] = {"int"}
    catalog = registry()
    pinned = catalog.profile_named(profile)
    target = str(machine or "").strip()
    recognized = False
    for pack in ([pinned] if pinned else catalog.profiles):
        resolved = (pack.machine_for_id(int(target)) if target.removeprefix("-").isdecimal()
                    else pack.machine_for_class(target) if target else None)
        if resolved:
            recognized = True
            for item in describe_fields(pack, resolved, names):
                kinds.setdefault(item["name"], set()).add(item["kind"])
    # A category or --all can span many classes. Reject a type only when
    # the class-independent domain permits no such operand.
    if not recognized and names.difference(kinds):
        domains = _predicate_kinds(profile)[3]
        for name in names.difference(kinds):
            if name in domains:
                kinds[name] = domains[name]
    invalid = []
    for key, _, value in rules:
        if key in ROW_CONTAINERS:
            invalid.append(key)
            continue
        name = key.removeprefix("fields.")
        options = kinds.get(name)
        if not options:
            continue
        # A name can cover several machine families. At least one declared
        # scalar type must admit this operand. Collections admit none.
        if type(value) is bool:
            comparable = "bool" in options
        elif isinstance(value, str):
            comparable = "string" in options or stack_id(name)
        else:
            comparable = bool(options & NUMERIC_KINDS)
        if not comparable:
            invalid.append(key)
    return invalid


def unverified_fields(names, machine=None, profile=None):
    """Check spelling against a known schema when no rows are available."""
    originals = {name: name.removeprefix("fields.") for name in names
                 if name not in ("fields", "machine", "pos", "dim", "chunk")}
    names = set(originals.values()) - {"mID"} - INVENTORY_COUNTS
    if not names:
        return []
    target = str(machine or "").strip()
    catalog = registry()
    pinned = catalog.profile_named(profile)
    recognized = False
    for pack in ([pinned] if pinned else catalog.profiles):
        resolved = (pack.machine_for_id(int(target)) if target.removeprefix("-").isdecimal()
                    else pack.machine_for_class(target) if target else None)
        if resolved:
            recognized = True
            names.difference_update(item["name"] for item in describe_fields(pack, resolved, names))
    if not recognized:
        names.difference_update(_DETAILS, _ALIASES, FIELD_GROUPS, GENERIC_KINDS)
    return sorted(original for original, name in originals.items() if name in names)
