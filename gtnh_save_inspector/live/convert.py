"""Map live probe samples onto snapshot entries.

The live agent emits Java field names; a save file contains NBT keys. The
generated pack profile records both sides of that mapping, so this module is a
thin adapter: resolve the machine by class name (or ``mID``), run the same
schema extractor the offline path uses, and produce an identical entry shape.

That equality is what makes ``diff`` between an offline snapshot and a live
sample meaningful instead of a wall of spurious changes.
"""

from __future__ import annotations

from ..dimensions import label_for_id
from ..filters import normalize_measurements
from ..extractors.schema import SchemaExtractorLive

_LIVE = SchemaExtractorLive()
_CATEGORIES = frozenset(("machine", "hatch", "multiblock", "pipe", "storage", "other"))


def _tokens(machine):
    return [token.strip() for token in (machine or "").split(",") if token.strip()]


def selects_all(machine):
    return any(token.casefold() in ("all", "*") for token in _tokens(machine))


def multiblocks_only(machine, include_fallback):
    return not include_fallback and (machine or "").strip().lower() in ("", "gtmultiblock")


def live_candidates(entries, machine, include_fallback=False, profile=None):
    """Check decoded categories as well as the preliminary registration-ID filter."""
    if multiblocks_only(machine, include_fallback):
        return [entry for entry in entries if is_multiblock_entry(entry)]
    tokens = _tokens(machine)
    categories = {name.casefold() for name in tokens} & _CATEGORIES
    if not categories or selects_all(machine):
        return entries
    # Comma-separated alternatives are ORed. Keep explicit ID and class
    # alternatives even when their category differs from the others.
    from ..core.snapshot import matches_machine
    others = [name for name in tokens if name.casefold() not in categories]
    return [entry for entry in entries
            if (entry.get("fields") or {}).get("machineCategory") in categories
            or any(matches_machine(entry, name, profile) for name in others)]


def to_pseudo_nbt(fields: dict, machine_class=None) -> dict:
    """Compatibility shim.

    Older callers (and the demo fixtures) used a pseudo-NBT dictionary with the
    Eye-of-Harmony prefix. The profile now maps Java fields to NBT keys itself,
    so the dictionary is returned unchanged; the schema extractor reads Java
    field names directly.
    """
    return dict(fields)


def dimension_label(dimension, labels=None) -> str:
    if type(dimension) is not int or dimension == -2147483648:
        return "DIM_unknown"
    if labels and dimension in labels:
        return labels[dimension]
    return label_for_id(dimension)


def is_multiblock_entry(entry: dict) -> bool:
    """True when a live entry resolved to a multiblock controller."""
    fields = entry.get("fields") or {}
    return fields.get("machineCategory") == "multiblock"


def machine_to_entry(machine: dict, dim_labels=None) -> dict:
    """Convert one machine dict from the live agent into a snapshot-style entry."""
    sample = dict(machine)
    if not sample.get("class") and sample.get("mteClass"):
        sample["class"] = sample["mteClass"]
    fields = _LIVE.extract(sample)
    label = fields.get("machineName") or sample.get("class") or "GTMachine"
    entry = {
        "dim": dimension_label(sample.get("dim"), dim_labels),
        "chunk": sample.get("chunk") or [None, None],
        "pos": [sample.get("x"), sample.get("y"), sample.get("z")],
        "machine": label,
        "fields": fields,
    }
    if sample.get("chunkModified") is not None:
        entry["chunk_modified"] = sample["chunkModified"]
    if sample.get("duplicatePosition") is True:
        entry["duplicate_position"] = True
    return normalize_measurements(entry)


def agent_filter(machine, profile=None):
    """Translate registered and display names before the JVM applies its budget."""
    from ..machines import canonical_machine_name, registry
    if not machine or machine.strip().lower() == "gtmultiblock":
        return None
    if ";" in machine:
        raise ValueError("invalid machine filter")
    if selects_all(machine):
        return None
    values = []
    catalog = registry()
    packs = [profile] if profile else catalog.profiles
    for token in _tokens(machine):
        if token.isdigit():
            values.append("#" + str(int(token)))
            continue
        matches = set()
        folded = canonical_machine_name(token)
        if folded in _CATEGORIES:
            # Narrow the JVM scan before --max applies. For reused IDs such
            # as 15499, only the exact class distinguishes the two categories.
            for pack in packs:
                for mid, m in pack._machines.items():
                    if m.category != folded:
                        continue
                    conflict = any(other._machines[mid].category != folded
                                   for other in catalog.profiles if mid in other._machines)
                    matches.add("=" + m.class_name if conflict and not m.factory else "#" + str(mid))
            # An empty category for a pinned pack must never disable filtering.
            # The agent treats '=' as an exact match for an empty class name.
            values.extend(sorted(matches) or ["="])
            continue
        exact = token.casefold() in catalog.ambiguous_names
        for pack in packs:
            for mid, m in pack._machines.items():
                if exact:
                    if token in (m.label, m.class_name, m.class_name.rsplit(".", 1)[-1]):
                        matches.add("=" + m.class_name)
                elif folded in (m.label.casefold(), m.display.casefold(), m.display_zh.casefold()):
                    # Some registered add-on pipes instantiate their GT parent
                    # in the world. Match the registration before the JVM cap.
                    by_id = m.factory or pack.concrete_pipe_parent(m) is not None
                    matches.add("#" + str(mid) if by_id else "=" + m.class_name)
                elif m.factory and folded in (m.class_name.casefold(),
                                              m.class_name.rsplit(".", 1)[-1].casefold()):
                    # The class itself selects all its tiers, without also
                    # selecting similarly named classes such as MTEBasicHullBronze.
                    matches.add("=" + m.class_name)
        values.extend(sorted(matches) or [token])
    return ",".join(dict.fromkeys(values)) or None
