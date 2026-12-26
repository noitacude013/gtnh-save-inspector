"""Recover generated pipe and tiered machine IDs from registration bytecode.

These loaders use builder calls, per-material flags and conditional cable
variants. A gap between two start IDs does not imply registered pipes.
"""

from __future__ import annotations

from .bytecode import decode


GT = "gregtech/loaders/preload/LoaderMetaPipeEntities"
CORE = "com/dreammaster/gthandler/GT_Loader_Wires"
CONDUITS = "gtPlusPlus/xmod/gregtech/registration/gregtech/GregtechConduits"
ADDER = "goodgenerator/util/CrackRecipeAdder"
GG_LOADER = "goodgenerator/loader/Loaders"
BW_LOADER = "bartworks/common/loaders/ItemRegistry"
BUS_LOADER = "gtPlusPlus/xmod/gregtech/registration/gregtech/GregtechCustomHatches"
GT_VALUES = "gregtech/api/enums/GTValues"
ENUM = "gregtech/api/enums/MetaTileEntityIDs"
MODS = "gregtech/api/enums/Mods"
MOD_CLASSES = {"Thaumcraft": "thaumcraft/common/Thaumcraft", "EnderIO": "crazypants/enderio/EnderIO"}
IMPL = "gregtech/api/metatileentity/implementations/"
CABLE = IMPL + "MTECable"
FLUID = IMPL + "MTEFluidPipe"
ITEM = IMPL + "MTEItemPipe"
FRAME = IMPL + "MTEFrame"
GTPP_IMPL = "gtPlusPlus/xmod/gregtech/api/metatileentity/implementations/"
GTPP_CABLE = GTPP_IMPL + "GTPPMTECable"
GTPP_FLUID = GTPP_IMPL + "GTPPMTEFluidPipe"
TIERED_CLASSES = {
    "bartworks/common/tileentities/tiered/MTEDiode",
    "bartworks/common/tileentities/tiered/MTEEnergyDistributor",
    "goodgenerator/blocks/tileEntity/GTMetaTileEntity/MTENeutronAccelerator",
    GTPP_IMPL + "MTEHatchSuperBusInput",
    GTPP_IMPL + "MTESuperBusOutput",
}
MATERIAL = "gregtech/api/enums/Materials"
MATERIAL_BUILDER = "gregtech/api/enums/MaterialBuilder"
INIT = "gregtech/loaders/materials/MaterialsInit"
SUPPORT = "gregtech/loaders/materialprocessing/ProcessingModSupport"
OLD_MATERIALS = (INIT + "1", MATERIAL, MATERIAL + "Botania", MATERIAL + "GTNH",
                 MATERIAL + "Kevlar", MATERIAL + "OreAlum", MATERIAL + "UEVplus")
LOADERS = {GT, CORE, CONDUITS, ADDER, GT_VALUES, INIT, SUPPORT, MATERIAL + "IDMap", *OLD_MATERIALS,
           GT + "$WireCableBuilder", GT + "$FluidPipeBuilder", GT + "$ItemPipeBuilder"}


def _integer(cls, insn):
    """Only literal integers, including signed bipush/sipush operands."""
    if 0x02 <= insn.op <= 0x08:
        return insn.op - 3
    if insn.op in (0x10, 0x11):
        sign = 128 if insn.op == 0x10 else 32768
        return (insn.operands[0] ^ sign) - sign
    if insn.op in (0x12, 0x13):
        constant = cls.pool.constant(insn.operands[0])
        if constant and constant[0] == "int":
            return constant[1]
    return None


def _method(cls, name):
    if cls:
        for method in cls.method_values():
            if method.name == name and method.code:
                return list(decode(method.code))
    return []


def _member(cls, insn):
    if 0xB2 <= insn.op <= 0xB9:
        return cls.pool.member_ref(insn.operands[0])[:2]
    return None, None


def _new(cls, insn, target):
    return insn.op == 0xBB and cls.pool.class_name(insn.operands[0]) == target


def _local(op, regular, compact):
    """Local variable index for aload/astore/iload/istore including their _0.._3 forms."""
    if op.op == regular:
        return op.operands[0]
    return op.op - compact if compact <= op.op <= compact + 3 else None


def _voltage_count(cls):
    code = _method(cls, "<clinit>")
    for i, op in enumerate(code):
        if not i or op.op != 0xBD:  # anewarray
            continue
        count = _integer(cls, code[i - 1])
        if count and count > 0:
            end = i + 1 + 4 * count  # dup, index, label, aastore
            if end < len(code) and code[end].op == 0xB3 and _member(cls, code[end]) == (GT_VALUES, "VN"):
                return count
    return None


def _enum_array(cls, code, end, enum_ids):
    """Read an int[] literal consisting entirely of MetaTileEntityIDs.X.ID."""
    values = {}
    j = end - 1
    while j >= 4 and code[j].op == 0x4F and code[j - 4].op == 0x59:  # iastore, dup
        owner, name = _member(cls, code[j - 2])
        if (owner != ENUM or name not in enum_ids or code[j - 2].op != 0xB2
                or code[j - 1].op != 0xB4 or _member(cls, code[j - 1]) != (ENUM, "ID")):
            return ()
        values[_integer(cls, code[j - 3])] = enum_ids[name]
        j -= 5
    if (values and j > 0 and code[j].op == 0xBC and code[j].operands == (10,)
            and _integer(cls, code[j - 1]) == len(values) and set(values) == set(range(len(values)))):
        return tuple(values[index] for index in range(len(values)))
    return ()


def _tier_loops(cls, method, enum_ids, voltages):
    """Match new Machine(ids[tier], ...) in a verified zero-based unit-step loop."""
    code = _method(cls, method)
    positions = {op.pc: i for i, op in enumerate(code)}
    arrays = {}
    for i, op in enumerate(code):
        slot = _local(op, 0x3A, 0x4B)  # astore
        if slot is not None:
            arrays[slot] = _enum_array(cls, code, i, enum_ids)
        if i < 4 or op.op != 0xA2:  # if_icmpge
            continue
        start, count = i - 2, _integer(cls, code[i - 1])
        if (i >= 7 and voltages and _member(cls, code[i - 4]) == (GT_VALUES, "VN")
                and [x.op for x in code[i - 3:i]] == [0xBE, 0x04, 0x64]):
            start, count = i - 5, voltages - 1  # GTValues.VN.length - 1
        counter = _local(code[start], 0x15, 0x1A)  # iload
        end = positions.get(op.pc + op.operands[0], 0)
        if (not count or count <= 0 or counter is None or end <= i + 2
                or _local(code[start - 1], 0x36, 0x3B) != counter or code[start - 2].op != 0x03
                or code[end - 2].op != 0x84 or code[end - 2].operands != (counter * 256 + 1,)
                or code[end - 1].op != 0xA7
                or code[end - 1].pc + code[end - 1].operands[0] - 65536 != code[start].pc):
            continue
        if any(0x99 <= x.op <= 0xA7 or x.op in (0xC6, 0xC7) for x in code[i + 1:end - 2]):
            continue  # Conditional registration inside the loop is not proven.
        for j in range(i + 1, end - 5):
            if (code[j].op != 0xBB or code[j + 1].op != 0x59 or code[j + 4].op != 0x2E
                    or _local(code[j + 3], 0x15, 0x1A) != counter):
                continue
            # The next instruction must start the name argument. An arithmetic
            # adjustment to ids[tier] would invalidate the direct mapping.
            if not (_new(cls, code[j + 5], "java/lang/StringBuilder")
                    or _member(cls, code[j + 5]) == (GT_VALUES, "VN")):
                continue
            target = cls.pool.class_name(code[j].operands[0])
            values = arrays.get(_local(code[j + 2], 0x19, 0x2A), ())
            if target in TIERED_CLASSES and len(values) == count:
                yield target, values


def tiered_ids(classes, enum_ids):
    """Preserve the per-tier enum identities of BartWorks, GoodGenerator and GT++."""
    ids = {}
    for loader, method in ((BW_LOADER, "run"), (GG_LOADER, "GTMetaTileRegister")):
        voltages = _voltage_count(classes.get(GT_VALUES)) if loader == BW_LOADER else None
        for target, values in _tier_loops(classes.get(loader), method, enum_ids, voltages):
            ids.setdefault(target, set()).update(values)

    # GT++ delegates the exact id, key, display name and tier to a static factory.
    cls = classes.get(BUS_LOADER)
    code = _method(cls, "run3")
    for i, op in enumerate(code):
        owner, name = _member(cls, op)
        if i < 5 or op.op != 0xB8 or owner != BUS_LOADER or name not in ("makeInputBus", "makeOutputBus"):
            continue
        owner, constant = _member(cls, code[i - 5])
        if owner != ENUM or constant not in enum_ids or _member(cls, code[i - 4]) != (ENUM, "ID"):
            continue
        if any(x.op not in (0x12, 0x13) for x in code[i - 3:i - 1]) or _integer(cls, code[i - 1]) is None:
            continue
        factory = _method(cls, name)
        if [x.op for x in factory] != [0xBB, 0x59, 0x1A, 0x2B, 0x2C, 0x1D, 0xB7, 0xB0]:
            continue
        target = cls.pool.class_name(factory[0].operands[0])
        if target in TIERED_CLASSES and _member(cls, factory[6]) == (target, "<init>"):
            ids.setdefault(target, set()).add(enum_ids[constant])
    return ids


def _builder_calls(loader, code, builder):
    """Follow javac access$... and jvmdowngrader$nest$... forwarding methods."""
    if builder is None:
        return
    aliases = {}
    for method in builder.method_values():
        if not method.name.startswith(("access$", "jvmdowngrader$nest$")):
            continue
        for insn in decode(method.code or b""):
            owner, name = _member(builder, insn)
            if owner == builder.name and insn.op in (0xB7, 0xB8):
                aliases[method.name] = name
    args = None
    for i, insn in enumerate(code):
        owner, name = _member(loader, insn)
        if owner != builder.name or insn.op not in (0xB6, 0xB7, 0xB8):
            continue
        name = aliases.get(name, name)
        if name == "builder":
            args = {}
        elif args is not None:
            if name == "build":
                yield args
                args = None
            elif name in ("startId", "multiFluidStartId") and i:
                args[name] = _integer(loader, code[i - 1])
            elif name in ("disableCable", "disableTinyAndSmall"):
                args[name] = True
            elif name == "idList":
                # Some item pipe sizes have non-contiguous, literal int[] IDs.
                values = []
                j = i - 1
                while j >= 3 and code[j].op == 0x4F and code[j - 3].op == 0x59:
                    values.append(_integer(loader, code[j - 1]))
                    j -= 4
                if (j >= 1 and code[j].op == 0xBC and code[j].operands == (10,)
                        and _integer(loader, code[j - 1]) == len(values)):
                    args["idList"] = values


def _wire_offsets(cls, method="build", target=CABLE):
    """Read the offsets of bare wires and optional insulated variants separately."""
    code = _method(cls, method)
    builder = method == "build"
    prefix_distance = 3 if builder or method == "registerWire" else 2
    bare, insulated = set(), set()
    for i, insn in enumerate(code):
        if i < prefix_distance or not _new(cls, insn, target):
            continue
        # Add-ons use a method parameter, GT uses an Integer builder field.
        delta = i + (5 if builder else 3)
        if delta + 1 >= len(code) or code[delta + 1].op != 0x60:  # iadd
            continue
        if builder:
            if _member(cls, code[i + 3]) != (cls.name, "startId"):
                continue
        elif code[i + 2].op != (0x1A if cls.name == ADDER else 0x1B):  # iload_0 / iload_1
            continue
        owner, name = _member(cls, code[i - prefix_distance])
        offset = _integer(cls, code[delta])
        if owner != "gregtech/api/enums/OrePrefixes" or offset is None:
            continue
        if name.startswith("wireGt"):
            bare.add(offset)
        elif name.startswith("cableGt"):
            insulated.add(offset)
    return bare, bare | insulated


def _core_wires(cls):
    code = _method(cls, "registerWires")
    variants = _wire_offsets(cls, "makeWires")
    for i, insn in enumerate(code):
        if i < 10 or _member(cls, insn) != (CORE, "makeWires"):
            continue
        # makeWires(Materials.X, id, loss, loss, amps, V[tier], cable, shock)
        if _member(cls, code[i - 10])[0] != MATERIAL or code[i - 3].op != 0x2F:
            continue
        start = _integer(cls, code[i - 9])
        insulated = _integer(cls, code[i - 2])
        if start is not None and insulated in (0, 1):
            yield from (start + offset for offset in variants[insulated])


def _addon_calls(cls, code, helper, installed):
    """Skip forward branches unless a matching Mods.X.isModLoaded() is verified."""
    skip_until = 0
    for i, op in enumerate(code):
        if op.pc < skip_until:
            continue
        if 0x99 <= op.op <= 0xA6 or op.op in (0xC6, 0xC7):
            owner, mod = _member(cls, code[i - 2]) if i >= 2 else (None, None)
            if not (op.op == 0x99 and owner == MODS and MOD_CLASSES.get(mod) in installed
                    and _member(cls, code[i - 1]) == (MODS, "isModLoaded")):
                skip_until = op.pc + op.operands[0]
        elif op.op == 0xB8:
            owner, method = _member(cls, op)
            if owner == helper:
                yield i, method


def _addon_pipes(classes, enum_ids, installed, ids):
    """Follow GT++ and GoodGenerator helpers to the concrete constructor."""
    def add_wires(cls, method, start, insulated):
        if start is not None and insulated in (0, 1):
            target = CABLE if cls.name == ADDER else GTPP_CABLE
            offsets = _wire_offsets(cls, method, target)[insulated]
            ids.setdefault(target, set()).update(start + offset for offset in offsets)

    def add_fluids(cls, method, start):
        if start is None:
            return
        code = _method(cls, method)
        load = 0x1A if cls.name == ADDER else 0x1B  # iload_0 / iload_1
        for i, op in enumerate(code):
            if (op.op != 0xBB or i + 4 >= len(code)
                    or code[i + 1].op != 0x59 or code[i + 2].op != load):
                continue
            target = cls.pool.class_name(op.operands[0])
            if target not in (FLUID, GTPP_FLUID):
                continue
            if code[i + 4].op == 0x60:  # id + constant
                offset = _integer(cls, code[i + 3])
            elif code[i + 3].op in (0x19, 0x2A, 0xBB):  # next argument starts with aload or new
                offset = 0
            else:
                continue
            if offset is not None:
                ids.setdefault(target, set()).add(start + offset)

    # GoodGenerator passes the enum ID as the first argument of either helper.
    loader, adder = classes.get(GG_LOADER), classes.get(ADDER)
    code = _method(loader, "GTMetaTileRegister")
    for i, name in _addon_calls(loader, code, ADDER, installed):
        if name not in ("registerPipe", "registerWire"):
            continue
        pos = i - (7 if name == "registerWire" else 6)
        if pos < 0 or _member(loader, code[pos + 1]) != (ENUM, "ID"):
            continue
        owner, constant = _member(loader, code[pos])
        if owner != ENUM or adder is None:
            continue
        start = enum_ids.get(constant)
        if name == "registerWire":
            add_wires(adder, name, start, _integer(loader, code[i - 1]))
        else:
            add_fluids(adder, name, start)

    # GT++ forwards wireFactory's third parameter and a fixed insulation flag.
    cls = classes.get(CONDUITS)
    code = _method(cls, "run1")
    for i, name in _addon_calls(cls, code, CONDUITS, installed):
        # wireFactory(String, voltage, id, long, long, long, short[]).
        if (name == "wireFactory" and i >= 8 and code[0].op in (0x12, 0x13)
                and _integer(cls, code[1]) is not None and code[7].op == 0xBC
                and all(op.op in (0x09, 0x0A, 0x14) for op in code[3:6])):
            factory = _method(cls, "wireFactory")
            for j, call in enumerate(factory):
                if (j >= 10 and factory[j - 10].op == 0x1C
                        and _member(cls, call) == (CONDUITS, "makeWires")):
                    add_wires(cls, "makeWires", _integer(cls, code[2]), _integer(cls, factory[j - 3]))
        elif (i >= 10 and name == "makeCustomWires"
              and code[i - 10].op == 0xB2 and code[i - 3].op == 0x2F):
            add_wires(cls, "makeCustomWires", _integer(cls, code[i - 9]), _integer(cls, code[i - 2]))

    code = _method(cls, "run2")
    for i, name in _addon_calls(cls, code, CONDUITS, installed):
        if name in ("generateGTFluidPipes", "generateNonGTFluidPipes"):
            pos = i - (4 if name == "generateGTFluidPipes" else 3)
            if pos > 0 and code[pos - 1].op == 0xB2:
                add_fluids(cls, name, _integer(cls, code[pos]))


def _fluid_offsets(builder):
    """Read the separate startId and multiFluidStartId constructor expressions."""
    code = _method(builder, "build")
    offsets = {"startId": set(), "multiFluidStartId": set()}
    default_multi = None
    for i, op in enumerate(code):
        if i >= 5 and op.op == 0xB5 and _member(builder, op)[1] == "multiFluidStartId":
            # multiFluidStartId defaults to startId + 5 unless explicitly set.
            if _member(builder, code[i - 5])[1] == "startId" and code[i - 2].op == 0x60:
                default_multi = _integer(builder, code[i - 3])
        if i + 6 >= len(code) or not _new(builder, op, FLUID):
            continue
        owner, name = _member(builder, code[i + 3])
        if owner != builder.name or name not in offsets:
            continue
        if code[i + 6].op == 0x60:
            offset = _integer(builder, code[i + 5])
            if offset is not None:
                offsets[name].add(offset)
        elif code[i + 5].op in (0x2B, 0xBB):  # next argument starts with aload_1 or new
            offsets[name].add(0)
    return offsets, default_multi


def _item_counts(builder):
    # Both branches generate an IntStream.range(startId, startId + count).
    code = _method(builder, "build")
    counts = [_integer(builder, code[i - 2]) for i, op in enumerate(code)
              if i >= 4 and _member(builder, op) == ("java/util/stream/IntStream", "range")
              and code[i - 1].op == 0x60 and _member(builder, code[i - 4])[1] == "startId"]
    if len(counts) == 2 and all(count and count > 0 for count in counts):
        return max(counts), min(counts)
    return 0, 0


def _old_metals(cls):
    """2.8.4 materials carry both their ID and the metal flag in the constructor."""
    for method in cls.method_values():
        if not method.code or method.name == "<init>":
            continue
        code = list(decode(method.code))
        mid, metal = None, False
        for i, op in enumerate(code):
            if _new(cls, op, MATERIAL) or _new(cls, op, MATERIAL_BUILDER):
                if i + 3 >= len(code) or code[i + 1].op != 0x59:
                    mid = None
                    continue
                mid, metal = _integer(cls, code[i + 2]), False
                if _new(cls, op, MATERIAL):
                    # Materials(id, TextureSet, speed, durability, quality, types, ...)
                    texture = i + 3
                    if _new(cls, code[texture], "gregtech/api/enums/TextureSet"):
                        while texture < len(code) and code[texture].op != 0xB7:
                            texture += 1
                    if texture + 4 < len(code):
                        metal = bool((_integer(cls, code[texture + 4]) or 0) & 2)
            if mid is None or not 0 < mid < 1000:
                continue
            owner, name = _member(cls, op)
            if owner == MATERIAL_BUILDER and name == "addMetalItems":
                metal = True
            elif owner == MATERIAL_BUILDER and name == "setTypes":
                metal = bool((_integer(cls, code[i - 1]) or 0) & 2)
            elif op.op == 0xB3:  # putstatic
                if (metal or name == "Wood") and cls.pool.member_ref(op.operands[0])[2] == "L" + MATERIAL + ";":
                    yield mid, name
                mid = None


def _metal_ids(classes):
    # These materials are disabled when their optional parent mod is absent.
    # Do not claim them without positive evidence of runtime registration.
    support = classes.get(SUPPORT)
    code = _method(support, "onMaterialsInit")
    optional = {_member(support, code[i - 2])[1] for i, op in enumerate(code)
                if i >= 2 and op.op == 0xB5 and code[i - 1].op == 0x03
                and _member(support, op) == (MATERIAL, "mHasParentMod")}
    mapping = classes.get(MATERIAL + "IDMap")
    if mapping is None:
        for name in OLD_MATERIALS:
            if name in classes:
                for mid, material in _old_metals(classes[name]):
                    if material not in optional:
                        yield mid
        return

    # 2.9.0 separates builder definitions from MaterialsIDMap.r(id, Materials.X).
    init = classes.get(INIT)
    if init is None:
        return
    metals = {"Wood"}
    for method in init.method_values():
        if method.name.startswith("load") and method.code and any(
            _member(init, op) == (MATERIAL_BUILDER, "addMetalItems") for op in decode(method.code)
        ):
            metals.add(method.name[4:])
    code = _method(mapping, "<init>")
    for i, op in enumerate(code):
        if i >= 2 and _member(mapping, op) == (mapping.name, "r"):
            owner, name = _member(mapping, code[i - 1])
            mid = _integer(mapping, code[i - 2])
            if owner == MATERIAL and name in metals and name not in optional and mid is not None:
                yield mid


def pipe_ids(classes, enum_ids=None, installed=()):
    """Expand only the variants enabled at each registration site."""
    gt = classes.get(GT)
    ids = {CABLE: set(_core_wires(classes.get(CORE))), FLUID: set(), ITEM: set(), FRAME: set()}
    _addon_pipes(classes, enum_ids or {}, installed, ids)
    if gt is None:
        return ids
    wire = classes.get(GT + "$WireCableBuilder")
    variants = _wire_offsets(wire)
    for args in _builder_calls(gt, _method(gt, "registerWiresAndCables"), wire):
        if args.get("startId") is not None:
            offsets = variants[not args.get("disableCable")]
            ids[CABLE].update(args["startId"] + offset for offset in offsets)

    fluid = classes.get(GT + "$FluidPipeBuilder")
    code = _method(gt, "registerFluidPipes")
    for i, op in enumerate(code):
        if (_new(gt, op, FLUID) and i + 3 < len(code) and code[i + 1].op == 0x59
                and code[i + 3].op in (0x12, 0x13)):
            mid = _integer(gt, code[i + 2])
            if mid is not None:
                ids[FLUID].add(mid)
    offsets, default_multi = _fluid_offsets(fluid)
    for args in _builder_calls(gt, code, fluid):
        start = args.get("startId")
        if start is not None and default_multi is not None:
            args.setdefault("multiFluidStartId", start + default_multi)
        for name, deltas in offsets.items():
            if args.get(name) is not None:
                ids[FLUID].update(args[name] + offset for offset in deltas)

    item = classes.get(GT + "$ItemPipeBuilder")
    counts = _item_counts(item)
    for args in _builder_calls(gt, _method(gt, "registerItemPipes"), item):
        if "idList" in args:
            ids[ITEM].update(value for value in args["idList"] if value is not None)
        elif args.get("startId") is not None:
            start = args["startId"]
            ids[ITEM].update(range(start, start + counts["disableTinyAndSmall" in args]))

    code = _method(gt, "registerFrames")
    for i, op in enumerate(code):
        if (_new(gt, op, FRAME) and i + 4 < len(code)
                and code[i + 3].op == 0x1A and code[i + 4].op == 0x60):
            base = _integer(gt, code[i + 2])
            if base is not None:
                ids[FRAME].update(base + mid for mid in _metal_ids(classes))
    return ids
