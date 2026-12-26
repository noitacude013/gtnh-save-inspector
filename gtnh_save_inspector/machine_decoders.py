"""Machine-specific decoding for NBT that the generic schema cannot interpret.

The generated profile knows *which* keys a machine writes and what Java type
each one has, but some values are opaque: Forge ``FluidStack``/``ItemStack``
compounds, TecTech's prefixed Eye-of-Harmony fields, research-station counters.
Those are decoded here, keyed by class name, so the generic extractor stays
table-free and the exceptions stay in one reviewed place.
"""

from __future__ import annotations

from typing import Callable, Dict

Decoder = Callable[[dict, dict, object, object, bool], None]

DECODERS: Dict[str, Decoder] = {}


def decoder(class_name: str):
    def register(function: Decoder) -> Decoder:
        DECODERS[class_name] = function
        return function
    return register


def decoder_name(machine, profile):
    """Resolve the same decoder family for extraction and field discovery."""
    if machine.label in DECODERS:
        return machine.label
    if profile is not None:
        # Family decoders register on an abstract base (e.g.
        # MTEPurificationUnitBase); walk up the hierarchy to find one.
        current = machine.class_name.replace(".", "/")
        guard = 0
        while current and guard < 32:
            record = profile._classes.get(current) or {}
            current = record.get("super") or ""
            parent = current.rsplit("/", 1)[-1]
            if parent in DECODERS:
                return parent
            guard += 1
    return None


def apply_decoders(fields, te, machine, profile, live=False):
    """Run the generic value normaliser and then any machine-specific decoder."""
    _normalise_tags(fields)
    function = DECODERS.get(decoder_name(machine, profile))
    if function is not None:
        function(fields, te, machine, profile, live)


# The catalog uses these exact moves to retain the NBT and Java source names
# while presenting only the names that survive decoding.
DECODER_RENAMES = {
    "MTEResearchStation": {
        "eComputationRemaining": "computationRemaining",
        "eComputationRequired": "computationRequired",
        "ePacketFailIn": "ticksUntilPacketLossFail",
        "ePacketLossDecay": "packetLossDecayFrom",
        "eResearchOutput": "researchOutput",
        "eHold": "heldItem",
        "eMachineType": "machineType",
    },
    "MTEPCBFactory": {"mRoughnessMultiplier": "roughnessMultiplier", "mTier": "tier"},
    "MTEForgeOfGods": {
        "selectedFuelType": "fuelType",
        "starFuelStored": "stellarFuel",
        "batterySize": "batteryCapacity",
        "formatter": "formattingMode",
        "totalPowerConsumed": "totalPowerConsumed",
        "gravitonShardsAvailable": "gravitonShards",
    },
    "MTEPowerSubStation": {
        "mAverageEuUsage": "averageEuUsage",
        "mBatteryCapacity": "batteryCapacity",
        "mIsOutputtingPower": "outputtingPower",
    },
    "MTENanochipAssemblyComplex": {"matrixPortion": "matrixPowerPortion"},
    "MTEExoFoundry": {"multiTier": "tier", "shouldRender": "renderEnabled"},
    "MTEDroneCentre": {
        "Group": "droneGroups", "size": "productionSize", "productionData": "productionRecords",
    },
    "MTEAdvAssLine": {
        "mCurrentRecipe": "currentRecipe", "mRecipeHash": "recipeHash",
        "stuck": "stuck", "inputV": "inputVoltage",
    },
}


# --------------------------------------------------------------------------- #
# shared value shapes
# --------------------------------------------------------------------------- #
def fluid_from_tag(tag, *, used=None):
    """Forge 1.7.10 ``FluidStack.writeToNBT`` uses ``FluidName``/``Amount``.

    Also accepts the already-normalised ``{"name", "amount"}`` shape so a
    decoder can run after ``_normalise_tags`` without losing the alias.
    """
    if not isinstance(tag, dict):
        return None
    name = next((key for key in ("FluidName", "fluid") if tag.get(key)), "Fluid")
    amount = "Amount" if "Amount" in tag else "amount"
    if tag.get(name) is None and "amount" in tag and "count" not in tag:
        name = "name"
    if tag.get(name) is None:
        return None
    if used is not None:
        used.update((name, amount))
    return {"name": tag[name], "amount": tag.get(amount)}


def _drop_children(fields, prefix):
    """Remove flattened ``prefix.child`` keys left behind by a rename."""
    for key in list(fields):
        if key.startswith(prefix + "."):
            del fields[key]


def _rename(fields, mapping):
    """Move/alias fields without leaving stale keys behind."""
    for source, target in mapping.items():
        if source not in fields:
            continue
        value = fields.pop(source)
        _drop_children(fields, source)
        if fields.get(target) is None:
            fields[target] = value


def _coordinates(fields, container, target):
    """``{"x": 1, "y": 2, "z": 3}`` -> ``[1, 2, 3]`` (and drop children)."""
    payload = fields.get(container)
    if not isinstance(payload, dict):
        return
    _drop_children(fields, container)
    coordinates = [payload.get("x"), payload.get("y"), payload.get("z")]
    if any(value is not None for value in coordinates):
        fields[target] = coordinates


def item_from_tag(tag, *, used=None):
    if not isinstance(tag, dict):
        return None
    if "id" not in tag and "Item" not in tag:
        return None
    item_id = "id" if tag.get("id") is not None else "Item"
    if not isinstance(tag.get(item_id), (str, int)):
        return None
    damage = "Damage" if "Damage" in tag else "damage"
    count = "Count" if "Count" in tag else "count"
    if used is not None:
        used.update((item_id, damage, count))
    return {
        "id": tag[item_id],
        "damage": tag.get(damage, 0),
        "count": tag.get(count, 1),
    }


# A cover or result can have an 'id' without being an inventory stack.
_NON_STACK_TAGS = frozenset(("gt.covers", "shutDownReason", "checkRecipeResult"))


def split_stack(name, tag):
    """Separate the raw fields a Forge stack decoder displays from those it drops."""
    if name in _NON_STACK_TAGS:
        return tag, None
    used = set()
    if fluid_from_tag(tag, used=used) is None and item_from_tag(tag, used=used) is None:
        return tag, None
    visible = {key: value for key, value in tag.items() if key in used}
    omitted = {key: value for key, value in tag.items() if key not in used}
    return visible, omitted


def _normalise_tags(fields):
    """Replace raw Forge compound shapes with compact dicts."""
    for key, value in list(fields.items()):
        if isinstance(value, dict) and key not in _NON_STACK_TAGS:
            fluid = fluid_from_tag(value)
            if fluid is not None:
                fields[key] = fluid
                continue
            item = item_from_tag(value)
            if item is not None:
                fields[key] = item


# --------------------------------------------------------------------------- #
# Eye of Harmony (TecTech)
# --------------------------------------------------------------------------- #
EOH_PREFIX = "eyeOfHarmonyOutput"

EOH_NAMES = {
    "recipeRunning": "recipeRunning",
    "recipeSuccessChance": "recipeSuccessChance",
    "pityChance": "pityChance",
    "rocketTier": "rocketTier",
    "astralArrayAmount": "astralArrayAmount",
    "parallelAmount": "parallelAmount",
    "successfulParallelAmount": "successfulParallelAmount",
    "yield": "yield",
    "outputEU_BigInt": "outputEU",
    "usedEU": "usedEU",
    "previousChance": "previousChance",
    "currentCircuitMultiplier": "currentCircuitMultiplier",
    "animationsEnabled": "animationsEnabled",
    "numberOfItems": "outputItems",
    "numberOfFluids": "outputFluids",
    "itemOutput": "itemOutput",
    "fluidOutput": "fluidOutput",
    "recipeStarMatter": "starMatter",
    "starMatter": "starMatter",
    "recipeStellarPlasma": "stellarPlasma",
    "stellarPlasma": "stellarPlasma",
    "recipeFixedOutputs": "fixedOutputs",
}


EOH_JAVA_NAMES = {
    "recipeRunning": "recipeRunning",
    "successChance": "recipeSuccessChance",
    "currentRecipeRocketTier": "rocketTier",
    "currentCircuitMultiplier": "currentCircuitMultiplier",
    "animationsEnabled": "animationsEnabled",
    "parallelAmount": "parallelAmount",
    "successfulParallelAmount": "successfulParallelAmount",
    "yield": "yield",
    "astralArrayAmount": "astralArrayAmount",
    "outputEU_BigInt": "outputEU",
    "usedEU": "usedEU",
    "pityChance": "pityChance",
    "previousRecipeChance": "previousChance",
    "outputItems": "outputItems",
    "outputFluids": "outputFluids",
}


@decoder("MTEEyeOfHarmony")
def _eye_of_harmony(fields, te, machine, profile, live):
    for key, value in list(fields.items()):
        if key.startswith(EOH_PREFIX):
            suffix = key[len(EOH_PREFIX):]
            target = EOH_NAMES.get(suffix, suffix)
            if fields.get(target) is None:
                fields[target] = value
            del fields[key]
    # Live samples expose the Java field names instead of the prefixed NBT keys.
    for source, target in EOH_JAVA_NAMES.items():
        if source in fields and fields.get(target) is None:
            fields[target] = fields.pop(source)
        elif source in fields and source != target:
            del fields[source]
    # The count lives inside the item/fluid output compounds; surface it
    # directly because it is the useful "how much is queued" number.
    for container, target in (("itemOutput", "outputItems"), ("fluidOutput", "outputFluids"),
                              ("recipeFixedOutputs", "fixedOutputs")):
        _drop_children(fields, container)
        payload = fields.get(container)
        if not isinstance(payload, dict):
            continue
        normalised = {}
        for child_key, child in payload.items():
            name = child_key[len(EOH_PREFIX):] if child_key.startswith(EOH_PREFIX) else child_key
            normalised[name] = child
        fields[container] = normalised
        # Read counters from the original compound, independent of preview order.
        raw = te.get(EOH_PREFIX + container, payload)
        if not isinstance(raw, dict):
            raw = payload
        for name in ("numberOfItems", "numberOfFluids", "numberOfOutputs"):
            count = raw.get(EOH_PREFIX + name, raw.get(name))
            if count is not None:
                fields[target] = count
                break


# --------------------------------------------------------------------------- #
# Quantum computer / data bank / research station (TecTech)
# --------------------------------------------------------------------------- #
@decoder("MTEQuantumComputer")
def _quantum_computer(fields, te, machine, profile, live):
    if fields.get("computation") is None:
        for source in ("eAvailableData", "availableData"):
            value = fields.get(source)
            if value is None:
                value = te.get(source) if isinstance(te, dict) else None
            if value is not None:
                fields["computation"] = value
                break
    if "computation" in fields:
        fields.setdefault("availableComputation", fields["computation"])


@decoder("MTEResearchStation")
def _research_station(fields, te, machine, profile, live):
    for source, target in DECODER_RENAMES["MTEResearchStation"].items():
        if source in fields:
            value = fields.pop(source)
            if fields.get(target) is None:
                fields[target] = value
            _drop_children(fields, source)
    if fields.get("computationRequired") and fields.get("computationRemaining") is not None:
        remaining = fields["computationRemaining"]
        required = fields["computationRequired"]
        if isinstance(remaining, (int, float)) and isinstance(required, (int, float)):
            fields["computationProgress"] = (required - remaining) / required if required else 0.0


# --------------------------------------------------------------------------- #
# Waterline purification units
# --------------------------------------------------------------------------- #
@decoder("MTEPurificationUnitBase")
def _purification(fields, te, machine, profile, live):
    controller = fields.get("controller")
    if isinstance(controller, dict):
        coordinates = [controller.get("x"), controller.get("y"), controller.get("z")]
        if any(value is not None for value in coordinates):
            fields["controller"] = coordinates
            _drop_children(fields, "controller")
    elif controller is None:
        # Live samples keep the controller link as three plain integers.
        coordinates = [
            te.get("controllerX"),
            te.get("controllerY"),
            te.get("controllerZ"),
        ]
        if all(isinstance(value, int) for value in coordinates) and te.get(
                "controllerSet", True):
            fields["controller"] = coordinates


# --------------------------------------------------------------------------- #
# Basic machines / tanks: single fluid slot
# --------------------------------------------------------------------------- #
def _fluid_alias(fields, source, target="fluid"):
    payload = fields.get(source)
    if isinstance(payload, dict):
        fluid = fluid_from_tag(payload)
        if fluid is not None:
            fields[target] = fluid
            _drop_children(fields, source)
            return True
    return False


@decoder("MTEBasicMachine")
def _basic_machine(fields, te, machine, profile, live):
    _fluid_alias(fields, "mFluid")
    _fluid_alias(fields, "mOutputFluid", "outputFluid")
    _fluid_alias(fields, "mFluidOut", "fluidOut")


@decoder("MTEBasicTank")
def _basic_tank(fields, te, machine, profile, live):
    _fluid_alias(fields, "mFluid")


@decoder("MTETankTFFT")
def _tank_tfft(fields, te, machine, profile, live):
    _fluid_alias(fields, "mFluid")


# --------------------------------------------------------------------------- #
# GTNH 2.9.0 flagship multiblocks
# --------------------------------------------------------------------------- #
@decoder("MTEPCBFactory")
def _pcb_factory(fields, te, machine, profile, live):
    _coordinates(fields, "mBioChamber", "bioChamber")
    _coordinates(fields, "mCoolingTower", "coolingTower")
    _rename(fields, DECODER_RENAMES["MTEPCBFactory"])


@decoder("MTEForgeOfGods")
def _forge_of_gods(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTEForgeOfGods"])
    upgrades = {}

    def add_upgrades(payload, suffix, kind):
        if not isinstance(payload, dict):
            return
        for key, value in payload.items():
            index = key[: -len(suffix)] if key.endswith(suffix) else key
            upgrades.setdefault(index, {})[kind] = value

    # Dynamically-keyed schema fields are already grouped by the extractor.
    add_upgrades(fields.pop("*storedUpgradeItem", None), "storedUpgradeItem", "item")
    add_upgrades(fields.pop("*stacksizeOfStoredUpgradeItems", None),
                 "stacksizeOfStoredUpgradeItems", "count")
    # Flat fallback (callers/tests that did not run the extractor).
    for key, value in list(fields.items()):
        if key.endswith("storedUpgradeItem"):
            upgrades.setdefault(key[: -len("storedUpgradeItem")], {})["item"] = value
            del fields[key]
        elif key.endswith("stacksizeOfStoredUpgradeItems"):
            upgrades.setdefault(key[: -len("stacksizeOfStoredUpgradeItems")], {})["count"] = value
            del fields[key]
    if upgrades:
        fields["upgrades"] = upgrades


@decoder("MTEPowerSubStation")
def _power_substation(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTEPowerSubStation"])


@decoder("MTEBECIONode")
def _bec_io_node(fields, te, machine, profile, live):
    grouped = fields.pop("nanite*", None)
    if isinstance(grouped, dict):
        fields["nanites"] = grouped
    else:
        nanites = {
            key: value for key, value in fields.items()
            if key.startswith("nanite") and key != "naniteCount"
        }
        if nanites:
            fields["nanites"] = nanites
            for key in nanites:
                del fields[key]


@decoder("MTEBECStorage")
def _bec_storage(fields, te, machine, profile, live):
    if "condensate" in fields:
        fields["condensateStacks"] = fields["condensate"]


@decoder("MTENanochipAssemblyComplex")
def _nanochip(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTENanochipAssemblyComplex"])
    if "history" in fields:
        fields["historySize"] = (
            len(fields["history"]) if isinstance(fields["history"], list) else None
        )


@decoder("MTEExoFoundry")
def _exo_foundry(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTEExoFoundry"])
    modules = [
        name for name in ("module1OR", "module2OR", "module3OR", "module4OR")
        if fields.get(name)
    ]
    if modules:
        fields["activeModules"] = modules


@decoder("MTEDroneCentre")
def _drone_centre(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTEDroneCentre"])
    if isinstance(te, dict):
        if fields.get("productionSize") is None and te.get("size") is not None:
            fields["productionSize"] = te["size"]
        if fields.get("droneGroups") is None and te.get("Group") is not None:
            fields["droneGroups"] = te["Group"]
        if fields.get("productionRecords") is None and te.get("productionData") is not None:
            fields["productionRecords"] = te["productionData"]


@decoder("MTEAdvAssLine")
def _adv_ass_line(fields, te, machine, profile, live):
    _rename(fields, DECODER_RENAMES["MTEAdvAssLine"])
    grouped = fields.pop("mProgressTimeArray*", None)
    if isinstance(grouped, dict):
        fields["progressTimes"] = grouped
    else:
        progress = {
            key: value for key, value in fields.items()
            if key.startswith("mProgressTimeArray")
        }
        if progress:
            fields["progressTimes"] = progress
            for key in progress:
                del fields[key]
