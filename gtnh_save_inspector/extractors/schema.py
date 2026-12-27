"""Schema-driven extraction for every machine the profile knows about.

The extractor itself contains no machine table. All it does is:

1. resolve the machine from the profile (``mID`` offline, class name live)
2. read every field of the flattened NBT schema
3. flatten nested compounds/tags into dotted names
4. add a few computed fields (progress delta, shutdown reason, inventory)
5. park anything the schema does not describe under ``extra`` so a save is
   never silently truncated

Machine-specific naming niceties live in :mod:`gtnh_save_inspector.machine_decoders`,
which is a small registry keyed by class name.
"""

from __future__ import annotations

from .base import Extractor, idle_since_stop, inventory_summary, reason_key, stored_fields
from .generic import has_multiblock_progress
from ..machines import (
    CATEGORY_MULTIBLOCK,
    CATEGORY_PIPE,
    Profile,
    Machine,
    get_active_profile,
    normalize_value,
    read_spec,
    registry,
    resolve_machine,
)
from ..machine_decoders import (
    DECODER_RENAMES, EOH_JAVA_NAMES, EOH_NAMES, EOH_PREFIX, apply_decoders, decoder_name,
    EOH_OUTPUTS, UPGRADE_SUFFIXES, eoh_output, split_stack,
)
from ..core.byte_values import ByteArrayView
from ..core.preview import (
    BYTE_LIMIT, CONTAINER_LIMIT, DYNAMIC_LIMIT, EXTRA_LIMIT, PreviewHashes, child_path,
    decoder_paths, shadows_child,
)
from ..measurements import DecimalReading, INVALID_READING
from ..core.observations import valid_member, validate_children

#: Keys that are structural rather than machine state.
BOOKKEEPING_KEYS = frozenset({
    "x", "y", "z", "id", "mID", "nbtVersion", "m", "n",
})

#: Order used by the GUI/CLI when listing fields.
GROUP_ORDER = ("progress", "state", "power", "config", "storage",
               "maintenance", "ownership", "detail")


class SchemaExtractor(Extractor):
    name = "GTMachineProfile"
    priority = 40
    builtin = True
    description = "Profile-driven schema extraction for any GT meta tile entity"

    def matches(self, te: dict) -> bool:
        machine, _profile = resolve_machine(te)
        return machine is not None

    def matches_resolved(self, te: dict, machine, profile) -> bool:
        return machine is not None

    def extract(self, te: dict) -> dict:
        machine, profile = resolve_machine(te)
        if machine is None:
            return {"raw": _scalars(te)}
        return extract_machine(te, machine, profile, live=False)

    def extract_resolved(self, te: dict, machine, profile):
        if machine is None:
            return None
        return extract_machine(te, machine, profile, live=False)


class SchemaExtractorLive(Extractor):
    """Same engine for live-probe field maps (``fields`` + ``inventory``)."""

    name = "GTMachineProfileLive"
    priority = 41
    builtin = True
    description = "Profile-driven schema extraction for live probe samples"

    def matches(self, sample: dict) -> bool:
        return isinstance(sample.get("fields"), dict) and bool(
            sample.get("class") or sample.get("mID"))

    def extract(self, sample: dict) -> dict:
        fields = dict(sample.get("fields") or {})
        class_name = sample.get("fullClass") or sample.get("class") or ""
        lookup = dict(fields)
        if isinstance(sample.get("mID"), int):
            lookup.setdefault("mID", sample["mID"])
            fields.setdefault("mID", sample["mID"])
        machine, profile = registry().resolve_live(
            class_name, lookup, profile=get_active_profile())
        if machine is None:
            return {"raw": fields}
        result = extract_machine(fields, machine, profile, live=True)
        inventory = sample.get("inventory")
        if isinstance(inventory, dict):
            result["inventory"] = {
                key: inventory.get(key) for key in ("slots", "slotsUsed", "itemCount")
            }
        return result


def extract_machine(te: dict, machine: Machine, profile: Profile, live: bool = False) -> dict:
    if profile is None:
        profile = registry().default()
    if profile is None:
        return {"raw": _scalars(te)}
    fields: dict = {}
    previews = PreviewHashes()
    stack_details = {}
    consumed: set = set()

    specs = profile.schema(machine)
    # A broad prefix (e.g. upgrade*) must never consume a declared tag
    # (upgrades), even when the wildcard occurs first in the source schema.
    has_inventory_tag = any(s.name == "inventory" and not s.container for s in specs)
    # Long-power controllers persist lEUt under the inherited mEUt key.
    long_power = any(s.key == "mEUt" and s.java_field == "lEUt" for s in specs)
    # For overlapping wildcard names prefer fuelsamount* to fuels*, etc.
    # Python's stable sort preserves source order for equally specific keys.
    for spec in sorted(specs, key=lambda s: (1, -len(s.key)) if s.dynamic else (0, 0)):
        if spec.dynamic:
            matched = {}
            skipped = {}
            original = None
            for key in _ordered_keys(te):
                value = te[key]
                name = str(key)
                if spec.dynamic == "suffix":
                    matches = name.endswith(spec.key)
                else:
                    matches = name.startswith(spec.key)
                if not matches or name in consumed or name.startswith("stored."):
                    continue
                # Mark every match consumed so the remainder does not leak into
                # `extra` and bypass the size cap.
                consumed.add(name)
                # Type errors must survive clipping. Earlier writers hashed
                # the raw tail, so retain it only when a conversion occurred.
                normalized = normalize_value(spec, value)
                if not valid_member(spec.key, spec.dynamic, spec.kind, name, normalized):
                    normalized = INVALID_READING
                if len(matched) >= DYNAMIC_LIMIT:
                    if normalized is not value and original is None:
                        original = skipped.copy()
                    if original is not None:
                        original[name] = value
                    skipped[name] = normalized
                    continue
                matched[name] = _compact(normalized, previews, child_path(child_path("", spec.name), name))
            if matched:
                fields[spec.name] = matched
                if skipped:
                    previews.clip_map(child_path("", spec.name), matched, skipped, original=original)
                    if spec.dynamic == "suffix" and spec.key in UPGRADE_SUFFIXES:
                        # Only a plain index can be safely hidden without
                        # shadowing a visible dotted or indexed selector.
                        indices = (name.removesuffix(spec.key) for name in skipped)
                        if all(index and "." not in index and "[" not in index for index in indices):
                            previews.kinds[spec.name] = "upgrades"
            continue
        value = read_spec(te, spec, live=live)
        if live and value is None and spec.java_field:
            # a live sample may expose only the Java field; read_spec covers it
            value = normalize_value(spec, te.get(spec.java_field))
        if spec.container:
            continue
        if value is None:
            continue
        consumed.add(spec.key)
        if spec.java_field:
            consumed.add(spec.java_field)
        if spec.kind in ("tag", "list"):
            path = child_path("", spec.name)
            if spec.name == "inventory":
                # Spinmatron's lowercase tag holds its own data, not the
                # standard item-stack list or a live inventory summary.
                fields["inventoryData"] = _compact(value, previews, "inventoryData")
                continue
            if (spec.name == "controller" and isinstance(value, dict)
                    and decoder_name(machine, profile) == "MTEPurificationUnitBase"
                    and any(value.get(key) is not None for key in "xyz")):
                # Resolve the link before clipping. Store remaining members
                # under a distinct path so masks and preview hashes agree.
                details = {k: v for k, v in value.items() if k not in ("x", "y", "z")}
                if details:
                    fields["controllerDetails"] = _compact(details, previews, "controllerDetails")
                fields["controller"] = {key: value.get(key) for key in "xyz"}
                continue
            # Derive these aliases from the source, even if numbered
            # parameters occupy all eight slots in the displayed preview.
            if spec.name in ("shutDownReason", "checkRecipeResult"):
                alias = "shutdown" if spec.name == "shutDownReason" else "checkRecipe"
                key = reason_key(value)
                fields[alias] = key if isinstance(key, str) else None
            # Preserve scalar aliases even when the stack decoder only
            # displays its ID, count and damage.
            if isinstance(value, dict):
                if spec.name in EOH_OUTPUTS:
                    value = eoh_output(value)
                if len(value) > CONTAINER_LIMIT:
                    # Check the unabridged compound before a preview can
                    # hide an invalid counter, including numbered children.
                    value = validate_children(spec.name, value)
                if len(value) <= CONTAINER_LIMIT:
                    for child_key, child in value.items():
                        if type(child) in (str, int, float, bool):
                            fields["%s.%s" % (spec.name, child_key)] = child
                value, omitted = split_stack(spec.name, value)
                if omitted:
                    stack_details[spec.name] = omitted
            fields[spec.name] = _compact(value, previews, path)
        else:
            fields[spec.name] = value

    if long_power and fields.get("lEUt") is not None:
        fields["mEUT"] = fields["lEUt"]

    # Multi-block bookkeeping: the same value is written once, but the friendly
    # names below are what the CLI has always shown.
    idle = idle_since_stop(fields.get("totalRun"), fields.get("lastWorkingTick"))
    if idle is not None:
        fields["idleSinceStop"] = idle
    if fields.get("mActive") is not None:
        fields["active"] = fields["mActive"]
    if fields.get("mWorks") is not None:
        fields["works"] = fields["mWorks"]
    if fields.get("mWasShutdown") is not None:
        fields["wasShutdown"] = fields["mWasShutdown"]
    if fields.get("mOwnerName") is not None:
        fields["owner"] = fields["mOwnerName"]
    if fields.get("mOwnerUuid") is not None:
        fields["ownerUuid"] = fields["mOwnerUuid"]
    if fields.get("mInputDisabled") is not None:
        fields["inputDisabled"] = fields["mInputDisabled"]
    if fields.get("mOutputDisabled") is not None:
        fields["outputDisabled"] = fields["mOutputDisabled"]
    if fields.get("mSoftMallet") is not None:
        fields["softMallet"] = fields["mSoftMallet"]

    # A live inventory comes from the agent's dedicated summary, never
    # from a reflected array named like an offline inventory tag.
    inventory = None if live or (has_inventory_tag and "Inventory" not in te) else inventory_summary(te)
    if inventory:
        fields["inventory"] = inventory
        consumed.add("Inventory")
        consumed.add("inventory")
    stored = stored_fields(te)
    if stored:
        # Reserve "stored" for a declared scalar even if its value was
        # missing or unreadable. A map is never a substitute for a number.
        name = "storedEntries" if any(s.name == "stored" and not s.container for s in specs) else "stored"
        fields[name] = stored

    apply_decoders(fields, te, machine, profile, live=live)

    # Some decoders also remove scalar aliases. Fingerprint exactly what
    # the final public fields no longer expose, independent of preview order.
    for name, details in stack_details.items():
        if len(details) <= CONTAINER_LIMIT:
            for key in list(details):
                if "%s.%s" % (name, key) in fields:
                    del details[key]
        if details:
            previews.record(child_path("", name), details, "stack")

    fields["machineName"] = machine.label
    if machine.display:
        fields["machineDisplay"] = machine.display
    if machine.display_zh and machine.display_zh != machine.display:
        fields["machineDisplayZh"] = machine.display_zh
    fields["machineCategory"] = machine.category
    if machine.category == CATEGORY_PIPE:
        # Cable and frame families share one class across hundreds of ids.
        # The complete list belongs in the catalog, once per class.
        if type(te.get("mID")) is int:
            fields["machineIds"] = [te["mID"]]
    elif machine.ids and (live or te.get("mID") in machine.ids):
        # Signature inference can recognize a runtime ID that was never
        # registered. Do not claim its class's other IDs describe this row.
        fields["machineIds"] = list(machine.ids)

    extra = _extra_fields(te, observed=consumed, previews=previews)
    if extra:
        fields["extra"] = extra
    if previews:
        family = decoder_name(machine, profile)
        decoded = _decoded_paths(previews, family)
        fields["_preview_hashes"] = decoded
        if decoded.invalid:
            fields["_preview_invalid"] = sorted(decoded.invalid)
    return fields


def _decoded_paths(previews, family):
    """Use the same public paths in masks, assertions and omission evidence."""
    renames = DECODER_RENAMES.get(family, {})
    if family == "MTEEyeOfHarmony":
        renames = {**EOH_JAVA_NAMES, **{EOH_PREFIX + key: value for key, value in EOH_NAMES.items()}}
    elif family == "MTEBECIONode":
        renames = {"nanite*": "nanites"}
    elif family == "MTEAdvAssLine":
        renames = {**renames, "mProgressTimeArray*": "progressTimes"}
    elif family == "MTEForgeOfGods":
        renames = {**renames, **{"*" + key: "upgrades" for key in UPGRADE_SUFFIXES}}
    if not renames and family != "MTEBECStorage":
        return previews
    grouped = {}
    for path, digest in previews.items():
        root, dot, suffix = path.partition(".")
        target = renames.get(root, root) + dot + suffix
        for public in decoder_paths(family, target):
            grouped.setdefault(public, {})[path] = digest
    decoded = PreviewHashes()
    for name, parts in grouped.items():
        decoded.merge(name, parts, previews)
        if not previews.invalid.isdisjoint(parts):
            decoded.invalid.add(name)
        if family == "MTEForgeOfGods" and name == "upgrades":
            safe = all(previews.kinds[key] == "upgrades" for key in parts)
            decoded.kinds[name] = "upgrades" if safe else "merged"
        else:
            decoded.kinds[name] = "merged" if len(parts) > 1 else previews.kinds[next(iter(parts))]
    return decoded


def _ordered_keys(values):
    """Keep a literal 'box.sub' ahead of the 'box' it could shadow.

    With many such pairs it is fine to omit both keys. Keeping only the
    shorter one would silently redirect the public selector into a subtree.
    """
    def order(key):
        name = str(key)
        # Preserve the leading slots of numbered series (slot2 before slot10).
        base = name.rstrip("0123456789")
        digits = name[len(base):]
        shadows = shadows_child(name, values)
        # In chains such as a, a[0], a[0].value both longer keys shadow
        # something. This also applies to "..." and "....value".
        return (not shadows, -len(name) if shadows else 0, name != "...",
                not digits, base, len(digits), digits)

    return sorted(values, key=order)


def _compact(value, previews, path):
    """Bound nested payloads: lists/compounds keep a preview, bytes become hex."""
    if isinstance(value, DecimalReading):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) > BYTE_LIMIT:
            previews.record(path, memoryview(raw)[BYTE_LIMIT:], "bytes")
        return ByteArrayView(raw, BYTE_LIMIT)
    if isinstance(value, dict):
        preview = {}
        keys = _ordered_keys(value) if len(value) > CONTAINER_LIMIT else value
        visible = keys[:CONTAINER_LIMIT] if len(keys) > CONTAINER_LIMIT else keys
        for key in visible:
            preview[str(key)] = _compact(value[key], previews, child_path(path, key))
        if len(value) > CONTAINER_LIMIT:
            previews.clip_map(path, preview, {k: value[k] for k in keys[CONTAINER_LIMIT:]})
        return preview
    if isinstance(value, (list, tuple)):
        preview = [_compact(item, previews, "%s[%d]" % (path, index))
                   for index, item in enumerate(value[:CONTAINER_LIMIT])]
        if len(value) > CONTAINER_LIMIT:
            preview.append("... %d more" % (len(value) - CONTAINER_LIMIT))
            previews.record(path, value[CONTAINER_LIMIT:], "list")
        return preview
    return value


def _extra_fields(te: dict, observed, previews) -> dict:
    extra = {}
    skipped = {}
    for key in _ordered_keys(te) if len(te) > EXTRA_LIMIT else te:
        value = te[key]
        name = str(key)
        if name in observed or name in BOOKKEEPING_KEYS:
            continue
        if name.startswith("stored."):
            continue
        if name == "inventory" and isinstance(value, dict):
            continue
        if len(extra) >= EXTRA_LIMIT:
            skipped[name] = value
            continue
        extra[name] = _compact(value, previews, child_path("extra", name))
    if skipped:
        previews.clip_map("extra", extra, skipped)
    return extra


def _scalars(te: dict) -> dict:
    return {
        str(key): value
        for key, value in te.items()
        if isinstance(value, (bool, int, float, str))
    }


def is_multiblock(te: dict) -> bool:
    machine, _profile = resolve_machine(te)
    if machine is None:
        return has_multiblock_progress(te)
    return machine.category == CATEGORY_MULTIBLOCK
