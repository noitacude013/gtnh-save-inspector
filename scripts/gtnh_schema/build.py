"""Compile a GTNH ``mods/`` directory into a machine profile.

Usage::

    python scripts/build_gtnh_schema.py \
        --mods "E:/MC/HCML/.minecraft/versions/GT New Horizons 2.9.0/mods" \
        --pack "2.9.0" \
        --out gtnh_save_inspector/data/profiles/gtnh-2.9.0.json

The resulting profile is a compact, version-specific description of every
GregTech meta tile entity:

* the class hierarchy (so a concrete machine inherits its parents' NBT contract)
* the ``mID`` -> class mapping recovered from registration call sites
* the NBT keys each class writes/reads, with their value types and source
  Java field names (this is what makes the offline and live paths agree)
* display names from the mod's language files

The profile is *generated data*; nothing here runs at inspector runtime, and
regenerating it for a new GTNH release only takes a few minutes.
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import pickle
import struct
import sys
import zipfile
from collections import Counter, defaultdict

if __package__:
    from . import bytecode, classfile, nbt_scan, registrations as dynamic_ids
else:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from gtnh_schema import bytecode, classfile, nbt_scan, registrations as dynamic_ids

MTE_BASE = "gregtech/api/metatileentity/MetaTileEntity"
PIPE_BASE = "gregtech/api/metatileentity/MetaPipeEntity"
#: Generic factory classes: one class, many machines. Their meta id carries the
#: real identity, so the profile records per-id names for them.
GENERIC_FACTORY_CLASSES = {
    *dynamic_ids.TIERED_CLASSES,
    "gregtech/api/metatileentity/implementations/MTEBasicHull",
    "gregtech/api/metatileentity/implementations/MTEBasicMachineWithRecipe",
    "gregtech/api/metatileentity/implementations/MTEBasicMachine",
    "gregtech/api/metatileentity/implementations/MTEBasicTank",
    "gregtech/api/metatileentity/implementations/MTETieredMachineBlock",
    "gregtech/api/metatileentity/implementations/MTEHatch",
}
MULTI_BASE = "gregtech/api/metatileentity/implementations/MTEMultiBlockBase"
BASIC_MACHINE = "gregtech/api/metatileentity/implementations/MTEBasicMachine"
TIERED_MACHINE = "gregtech/api/metatileentity/implementations/MTETieredMachineBlock"
HATCH_BASE = "gregtech/api/metatileentity/implementations/MTEHatch"
PIPE_INTERFACE = "gregtech/api/interfaces/metatileentity/IMetaTileEntityPipe"
TE_BASE = "gregtech/api/metatileentity/BaseMetaTileEntity"
TE_COMMON = "gregtech/api/metatileentity/CommonBaseMetaTileEntity"
META_TILE_ENTITY_IDS = "gregtech/api/enums/MetaTileEntityIDs"

#: Classes whose NBT is written directly on the tile entity rather than on the
#: meta tile entity itself. Their keys appear at the top level of a save chunk.
TE_LEVEL_CLASSES = (
    TE_BASE,
    TE_COMMON,
    "gregtech/api/metatileentity/CoverableTileEntity",
    "gregtech/api/metatileentity/BaseMetaPipeEntity",
)

CATEGORY_MULTIBLOCK = "multiblock"
CATEGORY_MACHINE = "machine"
CATEGORY_HATCH = "hatch"
CATEGORY_PIPE = "pipe"
CATEGORY_STORAGE = "storage"
CATEGORY_OTHER = "other"


def log(message):
    print(message, flush=True)


# --------------------------------------------------------------------------- #
# indexing
# --------------------------------------------------------------------------- #
class Entry:
    """Compact per-class record kept for the whole indexing pass."""

    __slots__ = ("name", "super_name", "interfaces", "access", "jar", "has_nbt",
                 "mentions_mte_ids")

    def __init__(self, name, super_name, interfaces, access, jar, has_nbt,
                 mentions_mte_ids):
        self.name = name
        self.super_name = super_name
        self.interfaces = interfaces
        self.access = access
        self.jar = jar
        self.has_nbt = has_nbt
        self.mentions_mte_ids = mentions_mte_ids

    @property
    def is_abstract(self):
        return bool(self.access & classfile.ACC_ABSTRACT)

    @property
    def simple_name(self):
        return self.name.rsplit("/", 1)[-1]


def jar_paths(mods_dir):
    return sorted(glob.glob(os.path.join(mods_dir, "*.jar")))


def _iter_jar_classes(path):
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.endswith(".class"):
                continue
            if name.startswith("META-INF/versions/"):
                continue  # multi-release duplicates of the Java 8 classes
            yield name[:-len(".class")], archive.read(name)


def index_mods(mods_dir, cache_path=None):
    """Parse every class header in ``mods/``; returns ``{internal_name: Entry}``."""
    jars = jar_paths(mods_dir)
    signature = [(os.path.basename(path), os.path.getsize(path), os.path.getmtime(path))
                 for path in jars]
    if cache_path and os.path.isfile(cache_path):
        try:
            with open(cache_path, "rb") as handle:
                cached = pickle.load(handle)
            if cached.get("signature") == signature:
                log("index: reusing cache (%d classes)" % len(cached["classes"]))
                return cached["classes"]
        except Exception:
            pass
    classes = {}
    total = 0
    for jar in jars:
        jar_name = os.path.basename(jar)
        try:
            with zipfile.ZipFile(jar) as archive:
                entries = [n for n in archive.namelist()
                           if n.endswith(".class") and not n.startswith("META-INF/versions/")]
                for entry in entries:
                    try:
                        parsed = classfile.parse_class(archive.read(entry), source=jar_name,
                                                       with_code=False)
                    except Exception:
                        continue
                    classes[parsed.name] = Entry(
                        parsed.name,
                        parsed.super_name,
                        parsed.interfaces,
                        parsed.access,
                        jar_name,
                        any(m.name in ("saveNBTData", "loadNBTData")
                            for m in parsed.method_values()),
                        META_TILE_ENTITY_IDS in parsed.referenced_classes(),
                    )
                    total += 1
        except zipfile.BadZipFile:
            log("  ! skipping unreadable jar %s" % jar_name)
    log("index: %d classes from %d jars" % (total, len(jars)))
    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "wb") as handle:
                pickle.dump({"signature": signature, "classes": classes}, handle,
                            protocol=pickle.HIGHEST_PROTOCOL)
        except OSError:
            pass
    return classes


def resolve_hierarchy(classes):
    """Return helpers to test subclass relationships."""

    def lineage(name):
        seen = []
        current = name
        while current and current not in seen:
            seen.append(current)
            entry = classes.get(current)
            if not entry:
                break
            current = entry.super_name
        return seen

    def is_sub(name, target):
        return target in lineage(name)

    def ancestors(name):
        return [item for item in lineage(name) if item != name]

    return lineage, is_sub, ancestors


def find_mte_classes(classes, is_sub):
    """Meta tile entities and meta pipe entities (cables, item/fluid pipes)."""
    return [
        name for name in classes
        if is_sub(name, MTE_BASE) or is_sub(name, PIPE_BASE)
    ]


def classify(name, is_sub, entry):
    if is_sub(name, MULTI_BASE):
        return CATEGORY_MULTIBLOCK
    if is_sub(name, PIPE_BASE) or PIPE_INTERFACE in entry.interfaces:
        return CATEGORY_PIPE
    if is_sub(name, HATCH_BASE) or "Hatch" in entry.simple_name or "Bus" in entry.simple_name:
        return CATEGORY_HATCH
    if "Tank" in entry.simple_name or "Chest" in entry.simple_name or "Barrel" in entry.simple_name:
        return CATEGORY_STORAGE
    if is_sub(name, BASIC_MACHINE) or is_sub(name, TIERED_MACHINE):
        return CATEGORY_MACHINE
    return CATEGORY_OTHER


# --------------------------------------------------------------------------- #
# MetaTileEntityIDs enum
# --------------------------------------------------------------------------- #
def parse_enum_ids(jar_path):
    """Recover ``{ENUM_CONSTANT: id}`` from the enum's static initialiser."""
    with zipfile.ZipFile(jar_path) as archive:
        name = META_TILE_ENTITY_IDS + ".class"
        if name not in archive.namelist():
            return {}
        parsed = classfile.parse_class(archive.read(name))
    method = parsed.methods.get("<clinit>()V")
    if not method or not method.code:
        return {}
    instructions = list(bytecode.decode(method.code))
    stack = []
    mapping = {}
    for index, insn in enumerate(instructions):
        fetched = None
        if insn.op in (0x12, 0x13):
            fetched = parsed.pool.constant(insn.operands[0])
        elif insn.op == 0x10:
            fetched = ("int", struct.unpack(">b", bytes([insn.operands[0]]))[0])
        elif insn.op == 0x11:
            fetched = ("int", struct.unpack(">h", struct.pack(">H", insn.operands[0]))[0])
        elif insn.op in (0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08):
            fetched = ("int", insn.op - 0x03)
        if fetched:
            stack.append(fetched)
            continue
        if insn.op == 0xB7:
            owner, name, descriptor = parsed.pool.member_ref(insn.operands[0])
            if owner == META_TILE_ENTITY_IDS and name == "<init>":
                if len(stack) >= 3 and stack[-3][0] == "string" and stack[-1][0] == "int":
                    mapping[stack[-3][1]] = stack[-1][1]
                stack = []
    return mapping


# --------------------------------------------------------------------------- #
# registration call-site scanning
# --------------------------------------------------------------------------- #
class Registration:
    __slots__ = ("cls", "ids", "name_key", "display", "site")

    def __init__(self, cls, ids, name_key, display, site):
        self.cls = cls
        self.ids = ids
        self.name_key = name_key
        self.display = display
        self.site = site


class Frame:
    __slots__ = ("cls", "start", "args", "enum_id", "computed_id")

    def __init__(self, cls, start):
        self.cls = cls
        self.start = start
        self.args = []
        self.enum_id = None
        self.computed_id = False


def scan_registrations(parsed_classes, mte_names, enum_ids, int_constants):
    """Find ``new MTEXxx(id, ...)`` sites and builder-factory calls in loaders."""
    found = defaultdict(list)
    builder_calls = []
    for parsed in parsed_classes:
        for method in parsed.method_values():
            if not method.code:
                continue
            frames = []
            last_enum = None
            last_enum_id = None
            for index, insn in enumerate(bytecode.decode(method.code)):
                op = insn.op
                if op == 0xBB:  # new
                    owner = parsed.pool.class_name(insn.operands[0])
                    frames.append(Frame(owner, index))
                    continue
                if frames and 0x60 <= op <= 0x83:  # arithmetic and bitwise expressions
                    # HydroEnergy uses config.blockIdOffset + delta. A literal
                    # delta in the first argument is not an absolute mID.
                    if not any(kind == "string" for kind, _ in frames[-1].args):
                        frames[-1].computed_id = True
                    continue
                if op in (0xBC, 0xBD, 0xC5):  # array allocations
                    if frames:
                        frames[-1].args.append(("array", ""))
                    continue
                if op in (0x12, 0x13):
                    constant = parsed.pool.constant(insn.operands[0])
                    if constant and frames:
                        frames[-1].args.append((constant[0], constant[1]))
                    continue
                if op in (0x10, 0x11, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08) and frames:
                    if op == 0x10:
                        value = struct.unpack(">b", bytes([insn.operands[0]]))[0]
                    elif op == 0x11:
                        value = struct.unpack(">h", struct.pack(">H", insn.operands[0]))[0]
                    else:
                        value = op - 0x03
                    frames[-1].args.append(("int", value))
                    continue
                if op == 0xB2:  # getstatic
                    owner, name, descriptor = parsed.pool.member_ref(insn.operands[0])
                    if owner == META_TILE_ENTITY_IDS:
                        last_enum = name
                    elif frames and descriptor in ("I", "J") and (owner, name) in int_constants:
                        frames[-1].args.append(("int", int_constants[(owner, name)]))
                    continue
                if op == 0xB4:  # getfield
                    owner, name, descriptor = parsed.pool.member_ref(insn.operands[0])
                    if owner == META_TILE_ENTITY_IDS and name == "ID" and last_enum:
                        value = enum_ids.get(last_enum)
                        if value is not None:
                            last_enum_id = value
                            if frames:
                                frames[-1].args.append(("int", value))
                                if frames[-1].enum_id is None:
                                    frames[-1].enum_id = value
                        last_enum = None
                    continue
                if op == 0xB8:  # invokestatic: builder factory
                    owner, name, descriptor = parsed.pool.member_ref(insn.operands[0])
                    if owner.endswith("Builder") and name == "builder":
                        if last_enum_id is not None:
                            builder_calls.append((owner, last_enum_id))
                            last_enum_id = None
                    continue
                if op == 0xB7:  # invokespecial (constructor)
                    owner, name, descriptor = parsed.pool.member_ref(insn.operands[0])
                    if name != "<init>" or not frames:
                        continue
                    frame = None
                    for position in range(len(frames) - 1, -1, -1):
                        if frames[position].cls == owner:
                            frame = frames[position]
                            del frames[position:]
                            break
                    if frame is None:
                        continue
                    if owner in mte_names and not frame.computed_id:
                        integers = [value for kind, value in frame.args if kind == "int"]
                        texts = [value for kind, value in frame.args if kind == "string"]
                        display = texts[1] if len(texts) > 1 else (texts[0] if texts else "")
                        name_key = texts[0] if texts else ""
                        # An id read from MetaTileEntityIDs is authoritative even
                        # when the constructor takes more integers (hatches pass
                        # an id *and* a tier). For literal id + tier constructors
                        # (e.g. Lanthanides beamline hatches), require exactly
                        # new, dup and four constant arguments. A computed id
                        # such as base + tier must not register the base alone.
                        if frame.enum_id is not None:
                            found[owner].append(Registration(
                                owner, [frame.enum_id], name_key, display, method.name))
                        elif descriptor == "(ILjava/lang/String;Ljava/lang/String;I)V":
                            if (index - frame.start == 6 and
                                    [kind for kind, _ in frame.args] == ["int", "string", "string", "int"]):
                                found[owner].append(Registration(
                                    owner, [integers[0]], name_key, display, method.name))
                        elif len(integers) == 1 and frame.args and frame.args[0][0] == "int":
                            found[owner].append(Registration(
                                owner, [integers[0]], name_key, display, method.name))
                    continue
    return found, builder_calls


def resolve_builder_calls(classes, mods_dir, builder_calls, mte_names):
    """Map ``SomeBuilder.builder(id)`` calls to the class the builder constructs.

    GTNH 2.9.0 registers all basic single-block machines through
    ``MTEBasicMachineWithRecipeBuilder``; the id never appears next to a
    ``new MTEBasicMachineWithRecipe`` in the loader, so the constructor has to be
    found inside the builder's own ``build()`` method.
    """
    owners = {owner for owner, _mte_id in builder_calls if owner}
    targets = {}
    for owner in owners:
        entry = classes.get(owner)
        if entry is None:
            continue
        # Fluent builders return a nested `Builder`/`…Step` class; the actual
        # `new MTEBasicMachineWithRecipe(...)` lives in `Owner$Builder.build()`.
        family = [name for name in classes
                  if name == owner or name.startswith(owner + "$")]
        path = os.path.join(mods_dir, entry.jar)
        try:
            with zipfile.ZipFile(path) as archive:
                members = set(archive.namelist())
                target = None
                for member_name in family:
                    member = member_name + ".class"
                    if member not in members:
                        continue
                    parsed = classfile.parse_class(archive.read(member), source=entry.jar)
                    for method in parsed.method_values():
                        if not method.code:
                            continue
                        for insn in bytecode.decode(method.code):
                            if insn.op != 0xBB:
                                continue
                            candidate = parsed.pool.class_name(insn.operands[0])
                            if candidate in mte_names:
                                target = candidate
                                break
                        if target:
                            break
                    if target:
                        break
        except Exception:
            continue
        if target:
            targets[owner] = target
    result = defaultdict(list)
    for owner, mte_id in builder_calls:
        target = targets.get(owner)
        if target:
            result[target].append(Registration(
                target, [mte_id], "", "", "builder:" + owner.rsplit("/", 1)[-1]))
    return result


def collect_int_constants(parsed_classes):
    """Static final int fields with a ConstantValue, for literal-id resolution."""
    mapping = {}
    for parsed in parsed_classes:
        for field in parsed.fields:
            if field.constant and field.constant[0] == "int":
                mapping[(parsed.name, field.name)] = field.constant[1]
    return mapping


# --------------------------------------------------------------------------- #
# schema assembly
# --------------------------------------------------------------------------- #
def parse_lang(text):
    """Parse both ``key=value`` .lang files and Forge ``languagefile {}`` files.

    GTNH ships ``GregTech_zh_CN.lang`` as a Forge config file where entries look
    like ``S:gt.blockmachines.x.name=中文``; the ``S:`` prefix must be stripped
    or every Chinese lookup silently falls back to English.
    """
    table = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.endswith("{"):
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if len(key) > 2 and key[0] in ("S", "I", "B", "D") and key[1] == ":":
            key = key[2:].strip()
        table[key] = value.strip()
    return table


def read_lang_from_jar(jar_path, suffixes=("en_US.lang",)):
    text = ""
    with zipfile.ZipFile(jar_path) as archive:
        for name in archive.namelist():
            if name.startswith("assets/") and name.endswith(suffixes):
                try:
                    text += archive.read(name).decode("utf-8", "replace") + "\n"
                except Exception:
                    continue
    return text


def _related_class(classes, mods_dir, simple_name, cache):
    """Parse a delegate class by simple name (first match in the mod jars)."""
    if simple_name in cache:
        return cache[simple_name]
    candidate = None
    for internal in classes:
        if internal.rsplit("/", 1)[-1] == simple_name:
            candidate = internal
            break
    parsed = None
    if candidate:
        entry = classes[candidate]
        try:
            with zipfile.ZipFile(os.path.join(mods_dir, entry.jar)) as archive:
                member = candidate + ".class"
                if member in archive.namelist():
                    parsed = classfile.parse_class(archive.read(member), source=entry.jar)
        except Exception:
            parsed = None
    cache[simple_name] = parsed
    return parsed


def expand_delegates(contract, classes, mods_dir, cache):
    """Follow helper objects that serialise into the machine's compound.

    A machine that calls ``data.serializeNBT(nbt)`` writes its fields directly
    into the tile entity tag, so the delegate's own literal keys belong to this
    machine's top-level schema (for example Forge of God's ``upgrades``).
    """
    for delegate in list(contract.delegates):
        simple, _, method_name = delegate.partition(".")
        if not simple or not method_name or method_name in ("<init>",):
            continue
        parsed = _related_class(classes, mods_dir, simple, cache)
        if parsed is None:
            continue
        method = parsed.method(method_name)
        if method is None or not method.code:
            continue
        args = bytecode.descriptor_args(method.descriptor)
        if not any("net/minecraft/nbt/NBTTagCompound" in arg for arg in args):
            continue
        helper = nbt_scan.scan_method(parsed, method)
        for write in helper.writes:
            write.delegate = delegate
        contract.merge(helper)


def build_schema(parsed, contract, chain=()):
    """Convert an :class:`NbtContract` into profile-friendly dictionaries.

    ``chain`` is the set of internal class names in this machine's inheritance
    chain. A field read from another object (``starMatter.fluidStack``) must not
    become the canonical name: it is not a field of the machine, so the live
    probe cannot read it and the NBT key is the meaningful name.
    """
    writes = []
    seen = set()
    for item in contract.writes:
        marker = (item.key, item.kind, item.container, item.dynamic)
        if marker in seen:
            continue
        seen.add(marker)
        payload = {
            "key": item.key,
            "kind": item.kind,
        }
        if item.java_field:
            payload["field"] = item.java_field
            if item.java_field_desc:
                payload["fieldDesc"] = item.java_field_desc
            payload["fieldLocal"] = (not item.field_owner) or (item.field_owner in chain)
        if item.bigint:
            payload["bigint"] = True
        if item.dynamic:
            payload["dynamic"] = item.dynamic
        if item.container:
            payload["container"] = item.container
        write_method = item.method
        if write_method in ("loadNBTData", "readFromNBT", "readCommonNBT", "readCoverNBT",
                            "loadMetaTileNBT", "func_145839_a"):
            payload["readOnly"] = True
        writes.append(payload)

    # Keys that are only *read* still prove the machine persists them (some save
    # paths are branchy); expose them as optional fields.
    known = {item["key"] for item in writes}
    NESTED_READ_KEYS = {"x", "y", "z", "id", "mID", "nbtVersion", "Inventory",
                        "IntSlot", "Count", "s"}
    for item in contract.reads:
        if item.kind == "any" or item.key in known:
            continue
        if len(item.key) <= 1 or item.key in NESTED_READ_KEYS:
            # reads from per-item compounds (cover lists, inventories) are not
            # top-level keys of the machine
            continue
        known.add(item.key)
        writes.append({
            "key": item.key,
            "kind": item.kind,
            "method": item.method,
            "readOnly": True,
        })
    return {
        "writes": writes,
        "delegates": list(contract.delegates),
        "removals": list(contract.removals),
    }


def build_profile(mods_dir, pack, version_root=None, cache_path=None):
    classes = index_mods(mods_dir, cache_path=cache_path)
    lineage, is_sub, ancestors = resolve_hierarchy(classes)
    mte_names = set(find_mte_classes(classes, is_sub))
    log("mte: %d classes in the MetaTileEntity hierarchy" % len(mte_names))

    # the gregtech jar holds the enum and the bulk of the loaders
    gt_jar = ""
    for name, entry in classes.items():
        if name == MTE_BASE:
            gt_jar = os.path.join(mods_dir, entry.jar)
            break
    if not gt_jar:
        raise SystemExit("could not locate the GregTech jar in %s" % mods_dir)
    enum_ids = parse_enum_ids(gt_jar)
    log("enum: %d MetaTileEntityIDs entries (from %s)" % (
        len(enum_ids), os.path.basename(gt_jar)))

    # Which classes could contain a registration call site?
    #   * everything in a jar that defines an MTE subclass (small mods)
    #   * classes that mention MetaTileEntityIDs (gregtech loaders)
    mte_jars = {classes[name].jar for name in mte_names}
    candidates_by_jar = defaultdict(list)
    for name, entry in classes.items():
        # The 2.8.4 Lanthanides loader uses integer literals exclusively.
        if (entry.mentions_mte_ids or name == "gtnhlanth/common/register/LanthItemList"
                or name in dynamic_ids.LOADERS
                or (entry.jar in mte_jars and entry.jar != os.path.basename(gt_jar))):
            candidates_by_jar[entry.jar].append(name)
    log("registration: scanning %d candidate classes" % sum(
        len(items) for items in candidates_by_jar.values()))

    parsed_candidates = []
    parsed_by_name = {}
    for jar_name, names in sorted(candidates_by_jar.items()):
        path = os.path.join(mods_dir, jar_name)
        try:
            with zipfile.ZipFile(path) as archive:
                for internal in names:
                    member = internal + ".class"
                    if member not in archive.namelist():
                        continue
                    try:
                        parsed = classfile.parse_class(archive.read(member), source=jar_name)
                    except Exception:
                        continue
                    # These loaders use arithmetic on constructor arguments. A
                    # bare literal such as the frame base is not a machine id.
                    if internal not in dynamic_ids.LOADERS:
                        parsed_candidates.append(parsed)
                    parsed_by_name[parsed.name] = parsed
        except zipfile.BadZipFile:
            continue

    int_constants = collect_int_constants(parsed_candidates)
    found, builder_calls = scan_registrations(
        parsed_candidates, mte_names, enum_ids, int_constants)
    built = resolve_builder_calls(classes, mods_dir, builder_calls, mte_names)
    for target, registrations in built.items():
        found[target].extend(registrations)
    for target, ids in dynamic_ids.pipe_ids(parsed_by_name, enum_ids, classes).items():
        if ids and target in mte_names:
            found[target].append(Registration(target, sorted(ids), "", "", "pipe loader"))
    for target, ids in dynamic_ids.tiered_ids(parsed_by_name, enum_ids).items():
        if ids and target in mte_names:
            found[target].append(Registration(target, sorted(ids), "", "", "tier loader"))
    log("registration: %d MTE classes have a static construction site "
        "(%d builder factories)" % (len(found), len(builder_calls)))

    # parse the MTE classes themselves (need their method bodies)
    for jar_name in sorted(mte_jars):
        path = os.path.join(mods_dir, jar_name)
        try:
            with zipfile.ZipFile(path) as archive:
                for internal in sorted(mte_names):
                    if classes[internal].jar != jar_name:
                        continue
                    if internal in parsed_by_name:
                        continue
                    member = internal + ".class"
                    if member not in archive.namelist():
                        continue
                    try:
                        parsed = classfile.parse_class(archive.read(member), source=jar_name)
                    except Exception:
                        continue
                    parsed_by_name[internal] = parsed
                    parsed_candidates.append(parsed)
        except zipfile.BadZipFile:
            continue

    # The tile entity base classes are not meta tile entities, so the MTE pass
    # above never parses them. Load them explicitly: their NBT keys (mID,
    # mActive, mStoredEnergy, shutDownReason, ...) sit at the top level of every
    # machine compound.
    for internal in TE_LEVEL_CLASSES:
        if internal in parsed_by_name:
            continue
        member = internal + ".class"
        try:
            with zipfile.ZipFile(gt_jar) as archive:
                if member not in archive.namelist():
                    continue
                parsed = classfile.parse_class(archive.read(member),
                                               source=os.path.basename(gt_jar))
        except Exception:
            continue
        parsed_by_name[internal] = parsed

    lang_en = parse_lang(read_lang_from_jar(gt_jar))
    # The jar ships the bulk of the Chinese translation; the pack root has a
    # partial user-facing overlay. Merge both, overlay last.
    lang_zh = parse_lang(read_lang_from_jar(gt_jar, suffixes=("zh_CN.lang",)))
    if version_root:
        zh_path = os.path.join(version_root, "GregTech_zh_CN.lang")
        if os.path.isfile(zh_path):
            with open(zh_path, encoding="utf-8", errors="replace") as handle:
                lang_zh.update(parse_lang(handle.read()))

    def display_name(name_key, fallback=""):
        if not name_key:
            return fallback, fallback
        for prefix in ("gt.blockmachines.%s.name", "gt.blockmachines.%s"):
            key = prefix % name_key
            if key in lang_en:
                english = lang_en[key]
                chinese = lang_zh.get(key, english)
                return english, chinese
        return fallback, fallback

    related_cache = {}
    profile_classes = {}
    machines = {}
    id_owners = defaultdict(list)
    stats = Counter(conflicting_ids=0)
    all_own_keys = {}

    for internal in sorted(mte_names):
        entry = classes[internal]
        parsed = parsed_by_name.get(internal)
        category = classify(internal, is_sub, entry)
        own = {"writes": [], "delegates": [], "removals": []}
        if parsed is not None:
            contract = nbt_scan.scan_class(parsed)
            expand_delegates(contract, classes, mods_dir, related_cache)
            chain = set(ancestors(internal)) | {internal}
            own = build_schema(parsed, contract, chain)
        all_own_keys[internal] = {item["key"] for item in own["writes"]
                                  if not item.get("dynamic") and not item.get("container")}
        record = {
            "super": entry.super_name,
            "category": category,
            "abstract": entry.is_abstract,
            "jar": entry.jar,
        }
        if internal in GENERIC_FACTORY_CLASSES:
            record["factory"] = True
        # A machine that writes its own progress pair but is not a basic
        # machine / hatch / pipe is a multiblock controller even if it does not
        # extend MTEMultiBlockBase (the Bricked Blast Furnace does exactly this).
        if (category == CATEGORY_OTHER and not entry.is_abstract
                and any(item["key"] == "mMaxProgresstime" for item in own["writes"])):
            category = CATEGORY_MULTIBLOCK
            record["category"] = category
        if own["writes"]:
            record["nbt"] = own
        registrations = found.get(internal, [])
        if registrations:
            first = registrations[0]
            english, chinese = display_name(first.name_key, first.display)
            if english:
                record["display"] = english
            if chinese:
                record["displayZh"] = chinese
            if first.name_key:
                record["nameKey"] = first.name_key
            ids = sorted({value for item in registrations for value in item.ids
                          if isinstance(value, int) and value > 0})
            record["ids"] = ids
            for mte_id in ids:
                id_owners[mte_id].append(internal)
            stats["registered"] += 1
        if category == CATEGORY_MULTIBLOCK and not entry.is_abstract:
            stats["multiblocks"] += 1
        profile_classes[internal] = record

    # An id claimed by two different classes cannot be trusted; drop it so the
    # resolver falls back to NBT signatures rather than labelling machines
    # wrongly.
    conflicts = {mte_id: owners for mte_id, owners in id_owners.items() if len(set(owners)) > 1}
    retained = {}
    for mte_id, owners in sorted(id_owners.items()):
        if mte_id <= 0:
            stats["invalid_ids"] += 1
            continue
        if mte_id in conflicts:
            stats["conflicting_ids"] += 1
            continue
        retained[mte_id] = owners[0]
        machines[str(mte_id)] = owners[0]
    # Keep the per-class id list in sync with the retained (conflict-free) map,
    # otherwise the report/GUI would advertise ids the resolver refuses to use.
    for class_name, record in profile_classes.items():
        ids = [value for value in record.get("ids") or () if retained.get(value) == class_name]
        if ids:
            record["ids"] = ids
        else:
            record.pop("ids", None)

    # Tile-entity level NBT (written by BaseMetaTileEntity itself). Collected
    # before the signature pass because every machine inherits those keys.
    te_schema = {}
    te_keys = set()
    for internal in TE_LEVEL_CLASSES:
        parsed = parsed_by_name.get(internal)
        if parsed is None:
            continue
        contract = nbt_scan.scan_class(parsed)
        te_schema[internal] = build_schema(
            parsed, contract, set(ancestors(internal)) | {internal})
        for write in te_schema[internal]["writes"]:
            if not write.get("dynamic") and not write.get("container"):
                te_keys.add(write["key"])

    # Signature keys: keys that appear in exactly one concrete machine's
    # *flattened* schema. Using the flattened set (not the class's own writes)
    # matters: mProgresstime/mMaxProgresstime are written by a few classes but
    # inherited by hundreds, so they identify nothing.
    def flattened_keys(internal):
        keys = set(te_keys)
        current = internal
        guard = 0
        while current and guard < 32:
            record = profile_classes.get(current) or {}
            for write in ((record.get("nbt") or {}).get("writes") or ()):
                if write.get("dynamic") or write.get("container"):
                    continue
                keys.add(write["key"])
            current = record.get("super") or ""
            guard += 1
        return keys

    concrete_class_names = [name for name in profile_classes
                            if not classes[name].is_abstract]
    flattened = {name: flattened_keys(name) for name in concrete_class_names}
    owners = defaultdict(list)
    for name, keys in flattened.items():
        for key in keys:
            owners[key].append(name)
    for name in concrete_class_names:
        unique = sorted(key for key in flattened[name] if len(owners[key]) == 1)
        if unique:
            profile_classes[name]["signature"] = unique[:24]

    stats["classes"] = len(profile_classes)
    stats["ids"] = len(machines)

    id_names = {str(value): name for name, value in enum_ids.items()}
    profile = {
        "format": 1,
        "pack": pack,
        "id_names": id_names,
        "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "gt_jar": os.path.basename(gt_jar),
        "stats": dict(stats),
        "te_schema": te_schema,
        "classes": profile_classes,
        "machines": machines,
    }
    return profile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mods", required=True, help="mods directory of the GTNH instance")
    parser.add_argument("--pack", required=True, help="pack version label, e.g. 2.9.0")
    parser.add_argument("--out", required=True, help="profile JSON output path")
    parser.add_argument("--version-root", default=None,
                        help="version root containing GregTech_zh_CN.lang")
    parser.add_argument("--cache", default=None, help="optional index cache (.pickle)")
    parser.add_argument("--report", default=None, help="optional text report path")
    args = parser.parse_args(argv)

    profile = build_profile(args.mods, args.pack, args.version_root, args.cache)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(profile, handle, ensure_ascii=False, indent=1, sort_keys=True)
        handle.write("\n")
    log("wrote %s (%d bytes)" % (args.out, os.path.getsize(args.out)))

    if args.report:
        write_report(profile, args.report)
        log("wrote report %s" % args.report)
    return 0


def write_report(profile, path):
    classes = profile["classes"]
    concrete = {name: item for name, item in classes.items() if not item["abstract"]}
    with_writes = [name for name, item in concrete.items() if item.get("nbt", {}).get("writes")]
    missing_ids = sorted(name for name, item in concrete.items() if not item.get("ids"))
    lines = [
        "GTNH machine profile report",
        "pack: %s" % profile["pack"],
        "generated: %s" % profile["generated"],
        "gregtech jar: %s" % profile["gt_jar"],
        "classes: %d (concrete %d)" % (len(classes), len(concrete)),
        "registered ids: %d" % len(profile["machines"]),
        "classes with own NBT: %d" % len(with_writes),
        "concrete classes without a static id: %d" % len(missing_ids),
        "",
        "concrete classes without a static id (resolved by NBT signature):",
    ]
    for name in missing_ids:
        lines.append("  %-60s %s" % (name, classes[name]["category"]))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
