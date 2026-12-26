"""Limits of evidence captured before filters and inventory reads were lossless."""

from __future__ import annotations

from ..filters import parse_filters, resolve_field
from ..measurements import difference

_EARLY = ("1.3", "1.3.0", "1.3.1")
_OLD = (*_EARLY, "1.3.2")
_TOTALS = ("inventory.itemCount", "inventory.slotsUsed")


def capture_version(scope, version):
    """Older files may have only one version stamp. Honor the older one if both exist."""
    stamps = version, scope.get("tool_version") if isinstance(scope, dict) else None
    return next((v for v in _OLD if v in stamps), version or stamps[1])


def prepare_legacy(data):
    """Recover derived readings from retained inputs. Never rewrite the source file."""
    from .nbt import legacy_text_gaps
    from .preview import mark_legacy_previews

    scope = (data.get("snapshot", {}).get("meta") or {}).get("scope")
    version = capture_version(scope, data.get("tool_version"))
    mark_legacy_previews(data, version)
    if version not in _OLD or not isinstance(scope, dict):
        return
    for row in data["entries"]:
        if row.get("extractor"):
            continue
        fields = row.get("fields", {})
        if version in _EARLY and scope.get("kind") == "offline" and not scope.get("plugins"):
            # A modified UTF-8 NUL or surrogate pair was read as U+FFFD.
            gaps = set(legacy_text_gaps(fields))
            if gaps:
                row["invalid_fields"] = sorted(gaps.union(row.get("invalid_fields", ())))
        counters = fields.get("totalRun"), fields.get("lastWorkingTick")
        if (not scope.get("plugins") and "idleSinceStop" in fields
                and all(type(v) in (int, float) for v in counters)):
            fields["idleSinceStop"] = difference(*counters)
            if fields["idleSinceStop"] is None:
                row["invalid_fields"] = sorted(set(row.get("invalid_fields", ())) | {"idleSinceStop"})


def unverified_filter(scope, version):
    """Rechecking retained rows cannot account for candidates filtered out by old decoders."""
    version = capture_version(scope, version)
    if version not in _OLD:
        return False
    trigger = scope.get("role") == "trigger"
    tested = scope.get("until_selection", {}).get("candidates") if trigger else scope["count"]
    candidates = scope.get("selection", {}).get("candidates")
    expressions = []
    if candidates is None or tested != candidates:
        expressions.extend(scope["where"])
    if trigger and tested != scope["count"]:
        expressions.extend(scope.get("until", ()))
    for name, _, value in parse_filters(expressions):
        field = name.removeprefix("fields.")
        root = field.partition(".")[0]
        if version in _EARLY:
            if name.startswith("fields.") or name.count(".") >= 2:
                return True
            if scope["kind"] == "offline" and any(
                    ord(c) > 0xffff or c in ("\x00", "\ufffd") for c in name + str(value)):
                return True
            if root in ("shutdown", "checkRecipe"):
                return True
        if field in _TOTALS or root in ("idleSinceStop", "itemOutput", "fluidOutput", "stored"):
            return True
    return False


def uncertain_inventory(entry, version):
    """A skipped unreadable stack once looked exactly like an empty slot."""
    if version not in _OLD or not entry or entry.get("extractor"):
        return False
    inventory = entry.get("fields", {}).get("inventory")
    if not isinstance(inventory, dict):
        return False
    used, slots = inventory.get("slotsUsed"), inventory.get("slots")
    return type(used) is int and type(slots) is int and used < slots


def inventory_query_unverified(entries, version, required, rules):
    """Older nonempty readings provide a lower bound, never proof of emptiness."""
    if version not in _OLD:
        return False
    requires_total = any(name.removeprefix("fields.") in _TOTALS for name in required)
    totals = [rule for rule in rules if rule[0].removeprefix("fields.") in _TOTALS]
    if not (requires_total or totals):
        return False
    for entry in entries:
        if not uncertain_inventory(entry, version):
            continue
        if requires_total:
            return True
        for name, op, expected in totals:
            value = resolve_field(entry, name)
            if (type(value) is not int or isinstance(expected, (str, bool))
                    or value < expected or (value == expected and op not in (">=", "<"))):
                return True
    return False
