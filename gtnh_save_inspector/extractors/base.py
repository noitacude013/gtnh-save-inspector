"""Extractor base class: turns raw tile entity NBT into named, reportable fields."""

from __future__ import annotations

from ..machines import legacy_name
from ..measurements import INVALID_READING, difference, valid_inventory_summary


class Extractor:
    """A machine-specific NBT field extractor."""

    name = "unknown"
    priority = 100
    description = ""
    #: Built-in extractors keep the profile's machine label; a plugin's own
    #: ``name`` wins when it matches, so ``--mte`` addressing stays predictable.
    builtin = False

    def matches(self, te: dict) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def extract(self, te: dict) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    # -- resolved fast path ------------------------------------------------
    def matches_resolved(self, te: dict, machine, profile) -> bool:
        """``matches`` with the machine profile already resolved.

        A scanner resolves the machine once and reuses it for every extractor,
        so schema-driven extractors do not have to re-resolve the tile entity
        (which, before an auto-lock is established, builds two schemas per
        lookup).  The default keeps third-party plugins honest.
        """
        return bool(self.matches(te))

    def extract_resolved(self, te: dict, machine, profile):
        """``extract`` with the machine profile already resolved.

        Returning ``None`` means "this extractor cannot use the resolved
        machine"; the caller then falls back to :meth:`extract`.
        """
        return None


def reason_key(value):
    """GT shutdown/check-recipe results serialise as {'key': '...', 'params': [...]}."""
    if isinstance(value, dict):
        return value.get("key")
    if isinstance(value, str):
        return value
    return None


def idle_since_stop(total, last):
    """A mistyped NBT counter cannot produce a duration, but its TE is usable."""
    if type(total) in (int, float) and type(last) in (int, float):
        value = difference(total, last)
        return value if value is not None else INVALID_READING
    return None


def stored_fields(te: dict) -> dict:
    """Collect GT multiblock ``stored.*`` entries (e.g. stored.fluid.hydrogen)."""
    return {
        str(key)[len("stored.") :]: value
        for key, value in te.items()
        if str(key).startswith("stored.")
    }


def common_fields(te: dict) -> dict:
    """Fields shared by every GT meta tile entity (state flags, registration name)."""
    mte_id = te.get("mID")
    return {
        "mID": mte_id,
        "machineName": legacy_name(te),
        "active": te.get("mActive"),
        "works": te.get("mWorks"),
        "wasShutdown": te.get("mWasShutdown"),
        "batchMode": te.get("batchMode"),
        "inputSeparation": te.get("inputSeparation"),
        "voidingMode": te.get("voidingMode"),
        "mLockUpgrade": te.get("mLockUpgrade"),
        "mStoredEnergy": te.get("mStoredEnergy"),
        "mStoredSteam": te.get("mStoredSteam"),
        "mPollution": te.get("mPollution"),
        "mRuntime": te.get("mRuntime"),
        "mEUT": te.get("mEUt", te.get("mEUT")),
        "shutdownID": te.get("shutDownReasonID"),
        "checkRecipeID": te.get("checkRecipeResultID"),
        "inventory": inventory_summary(te),
        "fluid": _first_fluid(te),
    }


def inventory_summary(te: dict):
    """Summarise a GT ``Inventory`` NBT list (offline) or live inventory dict."""
    live = te.get("inventory")
    if "Inventory" not in te and isinstance(live, dict):
        keys = ("slots", "slotsUsed", "itemCount")
        if not valid_inventory_summary(live):
            return dict.fromkeys(keys, INVALID_READING)
        return {key: live[key] for key in keys}
    if "Inventory" not in te:
        return None
    inventory = te["Inventory"]
    if not isinstance(inventory, list):
        return dict.fromkeys(("slots", "slotsUsed", "itemCount"), INVALID_READING)
    used = 0
    items = 0
    for entry in inventory:
        if entry == {}:
            continue
        count = entry.get("Count") if isinstance(entry, dict) else None
        if type(count) is float and count.is_integer() and count < (1 << 63):
            count = int(count)
        if type(count) is not int or count < 0:
            # The length is known, but even one unreadable stack prevents
            # any conclusion about emptiness or the total number of items.
            used = items = INVALID_READING
            break
        if count > 0:
            used += 1
            items += count
    return {"slots": len(inventory), "slotsUsed": used, "itemCount": items}


def _first_fluid(te: dict):
    """First fluid stack on a tile entity.

    Offline compounds use Forge's ``FluidName``/``Amount`` spelling; the live
    probe emits the same information as ``fluid``/``amount``.
    """
    for key in ("mFluid", "fluidTank", "mFluidStack", "mTank", "mOutputFluid"):
        value = te.get(key)
        if not isinstance(value, dict):
            continue
        name = value.get("FluidName") or value.get("fluid")
        amount = value.get("Amount", value.get("amount"))
        if name is not None:
            return {"name": name, "amount": amount}
    return None
