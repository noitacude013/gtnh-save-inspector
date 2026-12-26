"""Fallback extractors for machines the installed profile does not describe.

These only run when no pack profile could identify the tile entity. They are
intentionally conservative: the old heuristic ("has mProgresstime, therefore a
multiblock") matched every GregTech basic machine as well, so a plain machine
is now excluded explicitly.
"""

from __future__ import annotations

from ..machines import PIPE_HOSTS, gt_identity
from .base import Extractor, common_fields, idle_since_stop, inventory_summary, reason_key, stored_fields

#: Keys that only a basic (single-block) GregTech machine writes.
BASIC_MACHINE_MARKERS = ("mMainFacing", "mItemTransfer", "mFluidTransfer", "mDisableFilter")


def has_multiblock_progress(te: dict) -> bool:
    """Legacy partial exports can omit both identifiers, but not the progress pair."""
    if type(te.get("mProgresstime")) is not int or type(te.get("mMaxProgresstime")) is not int:
        return False
    if te.get("id") not in (None, "") and (not gt_identity(te) or te["id"] in PIPE_HOSTS):
        return False
    return not any(marker in te for marker in BASIC_MACHINE_MARKERS)


def _first(te: dict, *names, default=None):
    for name in names:
        if name in te and te[name] is not None:
            return te[name]
    return default


class GenericGTMultiblockExtractor(Extractor):
    name = "GTMultiblock"
    priority = 90
    builtin = True
    description = "Unknown multiblock: progress, total run time and status"

    def matches(self, te: dict) -> bool:
        return has_multiblock_progress(te)

    def extract(self, te: dict) -> dict:
        total = te.get("mTotalRunTime")
        last = te.get("mLastWorkingTick")
        result = {
            "progress": te.get("mProgresstime"),
            "max": te.get("mMaxProgresstime"),
            "totalRun": total,
            "lastWorkingTick": last,
            "idleSinceStop": idle_since_stop(total, last),
            "mEfficiency": te.get("mEfficiency"),
            "mEfficiencyIncrease": te.get("mEfficiencyIncrease"),
            "mEUT": _first(te, "mEUt", "mEUT"),
            "mID": te.get("mID"),
            "mUpdate": te.get("mUpdate"),
            "mWorks": te.get("mWorks"),
            "working": te.get("mWorking"),
            "shutdown": reason_key(te.get("shutDownReason")),
            "checkRecipe": reason_key(te.get("checkRecipeResult")),
            "stored": stored_fields(te),
            "inventory": inventory_summary(te),
            "powerPanelMaxParallel": te.get("powerPanelMaxParallel"),
            "alwaysMaxParallel": te.get("alwaysMaxParallel"),
            "inputDisabled": te.get("mInputDisabled"),
            "outputDisabled": te.get("mOutputDisabled"),
            "softMallet": te.get("mSoftMallet"),
            "facing": te.get("mFacing"),
            "redstone": te.get("mRedstone"),
            "redstoneSided": te.get("mRedstoneSided"),
            "muffler": te.get("mMuffler"),
            "lastStop": te.get("lastStop"),
            "owner": te.get("mOwnerName"),
            "ownerUuid": te.get("mOwnerUuid"),
            "upgrades": te.get("mOtherUpgrades"),
            "extra": multiblock_extra(te),
        }
        result.update(common_fields(te))
        return result


_ALREADY_EXTRACTED = {
    "mProgresstime", "mMaxProgresstime", "mTotalRunTime", "mLastWorkingTick",
    "mEfficiency", "mEfficiencyIncrease", "mEUt", "mEUT", "mID", "mUpdate", "mWorks",
    "mWorking", "shutDownReason", "checkRecipeResult", "Inventory", "mActive",
    "mWasShutdown", "batchMode", "inputSeparation", "voidingMode", "mLockUpgrade",
    "mStoredEnergy", "mStoredSteam", "mPollution", "mRuntime", "shutDownReasonID",
    "checkRecipeResultID", "mFluid", "fluidTank", "mFluidStack", "mTank",
    "powerPanelMaxParallel", "alwaysMaxParallel", "mInputDisabled", "mOutputDisabled",
    "mSoftMallet", "mFacing", "mRedstone", "mRedstoneSided", "mMuffler", "lastStop",
    "mOwnerName", "mOwnerUuid", "mWrench", "mHardHammer", "mScrewdriver", "mCrowbar",
    "mSolderingTool", "mOtherUpgrades", "mColor", "eFlip", "eRotation", "mLightValue",
    "x", "y", "z", "id", "nbtVersion",
}


def multiblock_extra(te: dict) -> dict:
    """Expose other scalar NBT fields of any GT multiblock without per-machine code."""
    extra = {}
    for key, value in te.items():
        name = str(key)
        if name.startswith("stored.") or name in _ALREADY_EXTRACTED:
            continue
        if isinstance(value, bool):
            extra[name] = value
        elif isinstance(value, (int, float)):
            extra[name] = value
        elif isinstance(value, str):
            extra[name] = value
    return extra


class GTMachineExtractor(Extractor):
    """Fallback for every GT meta tile entity (hatches, buses, simple machines, ...)."""

    name = "GTMachine"
    priority = 1000
    builtin = True
    description = "Any GT meta tile entity: registration name, state flags and inventory summary"

    def matches(self, te: dict) -> bool:
        return type(te.get("mID")) is int and gt_identity(te)

    def extract(self, te: dict) -> dict:
        total = te.get("mTotalRunTime")
        last = te.get("mLastWorkingTick")
        result = {
            "progress": te.get("mProgresstime"),
            "max": te.get("mMaxProgresstime"),
            "totalRun": total,
            "lastWorkingTick": last,
            "idleSinceStop": idle_since_stop(total, last),
            "mEUT": _first(te, "mEUt", "mEUT"),
            "mEfficiency": te.get("mEfficiency"),
            "mEfficiencyIncrease": te.get("mEfficiencyIncrease"),
            "inventory": inventory_summary(te),
            "stored": stored_fields(te),
        }
        result.update(common_fields(te))
        return result
