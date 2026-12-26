"""Extract the NBT contract of a GregTech ``saveNBTData``/``loadNBTData`` method.

The scanner records what it can prove from the bytecode (literal key, value
type, source Java field, dynamic key shape) and marks the rest as delegated or
nested. The build step then cross-checks the result against real save data, so a
missed field shows up as an uncovered key instead of silently disappearing.

Common bytecode shapes in GregTech:

* ``nbt.setInteger("key", this.field)`` — straight-line, field directly before
  the call.
* ``nbt.setBoolean(TAG, this.field)`` where the class initialiser assigns a
  literal string to a static field, as in the space elevator mining modules.
* keys built at runtime, either ``"mOutputItem" + i`` or (in the Java 17 build
  downgraded for 1.7.10) ``jvmdowngrader$concat$saveNBTData$2(i)`` which returns
  ``i + "itemStack"``. Those are recorded as prefix/suffix dynamic patterns.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field

from .bytecode import decode, descriptor_args

NBT_COMPOUND = "net/minecraft/nbt/NBTTagCompound"
NBT_LIST = "net/minecraft/nbt/NBTTagList"
NBT_BASE = "net/minecraft/nbt/NBTBase"

SETTERS = {
    "setBoolean": "bool", "func_74757_a": "bool",
    "setByte": "byte", "func_74774_a": "byte",
    "setShort": "short", "func_74777_a": "short",
    "setInteger": "int", "func_74768_a": "int",
    "setLong": "long", "func_74772_a": "long",
    "setFloat": "float", "func_74776_a": "float",
    "setDouble": "double", "func_74780_a": "double",
    "setString": "string", "func_74778_a": "string",
    "setByteArray": "bytes", "func_74773_a": "bytes",
    "setIntArray": "ints", "func_74783_a": "ints",
    "setTag": "tag", "func_74782_a": "tag",
}

REMOVERS = {"removeTag", "func_82580_o"}

GETTERS = {
    "getBoolean": "bool", "func_74767_n": "bool",
    "getByte": "byte", "func_74771_c": "byte",
    "getShort": "short", "func_74765_d": "short",
    "getInteger": "int", "func_74762_e": "int",
    "getLong": "long", "func_74763_f": "long",
    "getFloat": "float", "func_74760_g": "float",
    "getDouble": "double", "func_74769_h": "double",
    "getString": "string", "func_74779_i": "string",
    "getByteArray": "bytes", "func_74770_j": "bytes",
    "getIntArray": "ints", "func_74759_k": "ints",
    "getCompoundTag": "tag", "func_74775_l": "tag",
    "getTag": "tag", "func_74781_a": "tag",
    "hasKey": "any", "func_74764_b": "any",
}

#: GregTech helper methods that persist a value under a caller-supplied key.
GT_HELPERS = {
    "saveItem", "saveFluid", "saveStack", "saveItemStack", "loadItem",
    "loadFluid", "loadStack", "loadItemStack",
}

#: Methods that serialise NBT on the meta tile entity / backing tile entity.
SAVE_METHODS = (
    "saveNBTData", "loadNBTData", "func_145841_b", "func_145839_a",
    "writeToNBT", "readFromNBT", "writeCommonNBT", "readCommonNBT",
    "writeCoverNBT", "readCoverNBT", "saveMetaTileNBT", "loadMetaTileNBT",
)


@dataclass
class NbtWrite:
    key: str
    kind: str
    method: str
    java_field: str = ""
    java_field_desc: str = ""
    field_owner: str = ""
    bigint: bool = False
    dynamic: str = ""          # "", "prefix" or "suffix"
    container: str = ""
    delegate: str = ""

    def to_json(self):
        payload = {"key": self.key, "kind": self.kind, "method": self.method}
        if self.java_field:
            payload["field"] = self.java_field
            if self.java_field_desc:
                payload["fieldDesc"] = self.java_field_desc
        if self.bigint:
            payload["bigint"] = True
        if self.dynamic:
            payload["dynamic"] = self.dynamic
        if self.container:
            payload["container"] = self.container
        if self.delegate:
            payload["delegate"] = self.delegate
        return payload


@dataclass
class NbtContract:
    writes: list = dataclass_field(default_factory=list)
    reads: list = dataclass_field(default_factory=list)
    delegates: list = dataclass_field(default_factory=list)
    removals: list = dataclass_field(default_factory=list)

    def merge(self, other):
        seen = {(item.key, item.kind, item.method, item.container, item.dynamic)
                for item in self.writes}
        for item in other.writes:
            marker = (item.key, item.kind, item.method, item.container, item.dynamic)
            if marker not in seen:
                seen.add(marker)
                self.writes.append(item)
        seen_reads = {(item.key, item.kind) for item in self.reads}
        for item in other.reads:
            marker = (item.key, item.kind)
            if marker not in seen_reads:
                seen_reads.add(marker)
                self.reads.append(item)
        for name in other.delegates:
            if name not in self.delegates:
                self.delegates.append(name)
        for key in other.removals:
            if key not in self.removals:
                self.removals.append(key)
        return self


# --------------------------------------------------------------------------- #
# small instruction helpers
# --------------------------------------------------------------------------- #
def _local_index(insn):
    op = insn.op
    if 0x1A <= op <= 0x2D:
        return op - 0x1A
    if 0x3B <= op <= 0x4E:
        return op - 0x3B
    if op in (0x15, 0x16, 0x17, 0x18, 0x19, 0x36, 0x37, 0x38, 0x39, 0x3A):
        return insn.operands[0]
    if op == 0xC4 and insn.operands and insn.operands[0] != 0x84:
        return insn.operands[1]
    return None


def _is_load(insn):
    op = insn.op
    return (0x1A <= op <= 0x2D) or op in (0x15, 0x16, 0x17, 0x18, 0x19)


def _is_store(insn):
    op = insn.op
    return (0x3B <= op <= 0x4E) or op in (0x36, 0x37, 0x38, 0x39, 0x3A)


def _literal_string(cls, insn):
    if insn.op in (0x12, 0x13):
        constant = cls.pool.constant(insn.operands[0])
        if constant and constant[0] == "string":
            return constant[1]
    return None


def _static_string(cls, insn):
    """Resolve an unambiguous, same-class string without running mod code."""
    ref = cls.pool.member_ref(insn.operands[0])
    owner, name, desc = ref
    if owner != cls.name or desc != "Ljava/lang/String;":
        return None
    field = cls.field_map().get(name)
    if not field or not field.is_static or field.descriptor != desc:
        return None
    value = field.constant[1] if field.constant and field.constant[0] == "string" else None
    for method in cls.method_values():
        if not method.code or b"\xb3" not in method.code:
            continue
        straight_line = method.name == "<clinit>"
        previous = None
        for item in decode(method.code):
            # Never infer the last arm of a conditional assignment as a constant.
            if 0x99 <= item.op <= 0xAB or 0xC6 <= item.op <= 0xC9:
                straight_line = False
            if item.op == 0xB3 and cls.pool.member_ref(item.operands[0]) == ref:
                if not straight_line or previous is None or value is not None:
                    return None
                value = _literal_string(cls, previous)
                if value is None:
                    return None
            previous = item
    return value


def _nbt_param_slot(method):
    args = descriptor_args(method.descriptor)
    slot = 0 if method.is_static else 1
    for descriptor in args:
        if descriptor == "L" + NBT_COMPOUND + ";":
            return slot
        slot += 2 if descriptor in ("J", "D") else 1
    return -1


def _call(cls, insn):
    if insn.op == 0xBA:
        return None
    if insn.op not in (0xB6, 0xB7, 0xB8, 0xB9):
        return None
    return cls.pool.member_ref(insn.operands[0])


def _stop_at_setter(cls, insn):
    call = _call(cls, insn)
    if not call:
        return False
    owner, name, _ = call
    return owner == NBT_COMPOUND and (
        name in SETTERS or name in REMOVERS or name in GETTERS)


def _helper_literal(cls, method_name):
    """Key shape produced by a ``jvmdowngrader$concat$…`` helper.

    Those helpers are emitted as ``new StringBuilder; <int>; append(int);
    ldc "suffix"; append(String); toString`` — so the literal is a *suffix*.
    """
    method = cls.method(method_name)
    if method is None or not method.code:
        return None, "prefix"
    instructions = list(decode(method.code))
    literals = [value for value in (_literal_string(cls, item) for item in instructions)
                if value is not None]
    if not literals:
        return None, "prefix"
    shape = "prefix"
    for position, insn in enumerate(instructions):
        call = _call(cls, insn)
        if not call:
            continue
        owner, name, descriptor = call
        if owner == "java/lang/StringBuilder" and name == "append":
            args = descriptor_args(descriptor)
            if args and args[0] in ("I", "J", "S", "B"):
                # int appended before the literal => literal is a suffix
                if any(_literal_string(cls, later) for later in instructions[position:position + 6]):
                    shape = "suffix"
            break
    return literals[0], shape


def _static_keys(cls, instructions, param_slot):
    """Find getstatic strings immediately following the NBT receiver load."""
    result = {}
    if param_slot < 0:
        return result
    for position, insn in enumerate(instructions):
        if not position or insn.op != 0xB2:
            continue
        receiver = instructions[position - 1]
        if ((receiver.op == 0x19 and receiver.operands[0] == param_slot)
                or (param_slot < 4 and receiver.op == 0x2A + param_slot)):
            if cls.pool.member_ref(insn.operands[0])[2] == "Ljava/lang/String;":
                result[position] = _static_string(cls, insn)
    return result


def _nearest_key(cls, instructions, index, window=96, static_keys=None):
    """Return ``(key, dynamic, key_index)`` for an NBT call at *index*.

    The search stops at the previous NBT accessor so a value expression cannot
    contribute its own literal. Keys are allowed to come from a same-class
    concat helper (Java 17 downgraded builds).
    """
    start = max(0, index - window)
    # A literal value in setString(TAG, "value") comes after the key. Prefer
    # the receiver's first argument, even if the tag cannot be resolved.
    if static_keys:
        for position in range(index - 1, start - 1, -1):
            if _stop_at_setter(cls, instructions[position]):
                break
            if position in static_keys:
                return static_keys[position], "", position
    for position in range(index - 1, start - 1, -1):
        insn = instructions[position]
        if _stop_at_setter(cls, insn):
            break
        call = _call(cls, insn)
        if call:
            owner, name, _descriptor = call
            if owner == cls.name and ("concat" in name or "$concat" in name):
                literal, shape = _helper_literal(cls, name)
                if literal:
                    return literal, shape, -1
            continue
        fetched = _literal_string(cls, insn)
        if fetched is not None and fetched != "":
            is_dynamic = _is_concat(cls, instructions[position + 1:index])
            if not is_dynamic:
                return fetched, "", position
            shape = "suffix" if _literal_after_int(
                cls, instructions, position, index) else "prefix"
            return fetched, shape, position
    return None, "", -1


def _literal_after_int(cls, instructions, start, end):
    """True when a literal is concatenated *after* a number (``i + "item"``)."""
    first_literal = None
    for position in range(start, end):
        fetched = _literal_string(cls, instructions[position])
        if fetched is not None:
            first_literal = position
            break
    if first_literal is None:
        return False
    # The index may be pushed just before the literal (``iload; ldc``) or in a
    # StringBuilder built earlier; look a few instructions back as well.
    for position in range(max(0, first_literal - 6), first_literal):
        insn = instructions[position]
        if insn.op in (0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x10, 0x11,
                       0x1A, 0x1B, 0x1C, 0x1D, 0x15, 0x16):
            return True
    return False


def _is_concat(cls, instructions):
    for insn in instructions:
        call = _call(cls, insn)
        if not call:
            if insn.op == 0xBA:
                return True
            continue
        owner, name, _ = call
        if "concat" in name:
            return True
        if owner == "java/lang/StringBuilder" and name in ("toString", "append"):
            return True
    return False


def _nearest_field(cls, instructions, start, end, max_gap=4):
    """Field read immediately before the setter, if the value is a plain field.

    ``nbt.setX(key, this.field)`` compiles to ``getfield`` then the setter, one
    instruction apart. Looking further back would attribute the previous
    statement's field (or a member of another object) to this key.
    """
    position = end - 1
    while position >= start and end - position <= max_gap:
        insn = instructions[position]
        if insn.op == 0xB4:  # getfield
            owner, name, desc = cls.pool.member_ref(insn.operands[0])
            return name, desc, owner
        call = _call(cls, insn)
        if call:
            owner, name, _descriptor = call
            # Conversions between the field and the NBT call keep the field
            # attributable (BigInteger.toByteArray for big integers).
            if not (owner == "java/math/BigInteger" and name == "toByteArray"):
                return None
        position -= 1
    return None


def _has_bigint_conversion(cls, instructions, start, end):
    for position in range(start, end):
        call = _call(cls, instructions[position])
        if call:
            owner, name, _ = call
            if owner == "java/math/BigInteger" and name == "toByteArray":
                return True
    return False


def _compound_locals(cls, instructions):
    locals_map = {}
    for index, insn in enumerate(instructions):
        if insn.op != 0xBB:
            continue
        owner = cls.pool.class_name(insn.operands[0])
        if owner not in (NBT_COMPOUND, NBT_LIST):
            continue
        kind = "compound" if owner == NBT_COMPOUND else "list"
        for lookahead in range(index + 1, min(index + 6, len(instructions))):
            candidate = instructions[lookahead]
            if candidate.op == 0x59:  # dup
                continue
            if _is_store(candidate):
                locals_map[_local_index(candidate)] = kind
                break
            call = _call(cls, candidate)
            if call and call[0] == owner and call[1] == "<init>":
                continue
            break
    return locals_map


def _attached_locals(cls, instructions, compound_locals):
    """Locals that are stored somewhere: setTag("key", local) or list.add(local)."""
    mapping = {}
    for index, insn in enumerate(instructions):
        call = _call(cls, insn)
        if not call:
            continue
        owner, name, _ = call
        if owner == NBT_COMPOUND and name in ("setTag", "func_74782_a"):
            if index < 2:
                continue
            value_insn = instructions[index - 1]
            key = _literal_string(cls, instructions[index - 2])
            slot = _local_index(value_insn) if _is_load(value_insn) else None
            if key and slot in compound_locals:
                mapping.setdefault(slot, key)
        elif owner.endswith("NBTTagList") and name in ("add", "appendTag",
                                                       "func_74742_a", "func_74769_a"):
            if index < 1:
                continue
            value_insn = instructions[index - 1]
            slot = _local_index(value_insn) if _is_load(value_insn) else None
            if slot in compound_locals:
                mapping.setdefault(slot, "<list>")
    return mapping


# --------------------------------------------------------------------------- #
# main scan
# --------------------------------------------------------------------------- #
def _inline_compounds(cls, instructions):
    """Indexes of ``new NBTTagCompound`` that are used inline (never astored).

    ``nbt.setTag("outer", inner)`` with an inline compound keeps the object on
    the stack while its children are written; those children are not top-level
    keys and must be attributed to ``outer``.
    """
    inline = set()
    for index, insn in enumerate(instructions):
        if insn.op != 0xBB:
            continue
        owner = cls.pool.class_name(insn.operands[0])
        if owner != NBT_COMPOUND:
            continue
        stored = False
        for lookahead in range(index + 1, min(index + 6, len(instructions))):
            candidate = instructions[lookahead]
            if candidate.op == 0x59:  # dup
                continue
            if _is_store(candidate):
                stored = True
                break
            call = _call(cls, candidate)
            if call and call[0] == owner and call[1] == "<init>":
                continue
            break
        if not stored:
            inline.add(index)
    return inline


def scan_method(cls, method):
    contract = NbtContract()
    if not method.code:
        return contract
    instructions = list(decode(method.code))
    if not instructions:
        return contract
    compound_locals = _compound_locals(cls, instructions)
    attached = _attached_locals(cls, instructions, compound_locals)
    inline_new = _inline_compounds(cls, instructions)
    param_slot = _nbt_param_slot(method)
    static_keys = _static_keys(cls, instructions, param_slot)
    method_name = method.name
    contexts = []  # open inline compound scopes: [{"key": None, "writes": []}]

    def close_context(key):
        context = contexts.pop()
        for write in context["writes"]:
            write.container = key or "<nested>"

    def record(write):
        if contexts:
            contexts[-1]["writes"].append(write)
        contract.writes.append(write)

    for index, insn in enumerate(instructions):
        if insn.op == 0xBB and index in inline_new:
            contexts.append({"key": None, "writes": []})
            continue
        if insn.op == 0xBA:
            continue
        call = _call(cls, insn)
        if not call:
            continue
        owner, name, descriptor = call
        if owner == NBT_COMPOUND and name in REMOVERS:
            key, _dynamic, _pos = _nearest_key(cls, instructions, index, static_keys=static_keys)
            if key:
                contract.removals.append(key)
            continue
        if owner == NBT_COMPOUND and name in SETTERS:
            kind = SETTERS[name]
            key, dynamic, key_index = _nearest_key(cls, instructions, index, static_keys=static_keys)
            if not key:
                continue
            # A nested inline compound is closed by the setTag call that stores
            # it; everything written before belongs to that outer key.
            value_is_local = False
            if kind == "tag" and index >= 1:
                value_insn = instructions[index - 1]
                if _is_load(value_insn) and _local_index(value_insn) in compound_locals:
                    value_is_local = True
            if contexts and not value_is_local:
                close_context(key)
            bigint = kind == "bytes" and _has_bigint_conversion(
                cls, instructions, max(key_index, 0), index)
            field_info = _nearest_field(cls, instructions, max(key_index, 0) + 1, index) \
                if not dynamic else None
            container = ""
            if key_index > 0:
                receiver = instructions[key_index - 1]
                if _is_load(receiver):
                    slot = _local_index(receiver)
                    if slot != param_slot and slot in compound_locals:
                        container = attached.get(slot, "<nested>")
            write = NbtWrite(
                key=key, kind=kind, method=method_name, bigint=bigint,
                dynamic=dynamic, container=container,
            )
            if field_info:
                write.java_field, write.java_field_desc, write.field_owner = field_info
                if write.java_field_desc.startswith("Ljava/math/BigInteger;"):
                    write.bigint = True
                    write.kind = "bigint"
            record(write)
            continue
        if owner == NBT_COMPOUND and name in GETTERS:
            key, _dynamic, _pos = _nearest_key(cls, instructions, index, static_keys=static_keys)
            if key:
                contract.reads.append(NbtWrite(key=key, kind=GETTERS[name],
                                               method=method_name))
            continue
        if owner.endswith("NBTTagList") and name in ("add", "appendTag",
                                                     "func_74742_a", "func_74769_a"):
            if contexts:
                close_context(None)
            continue
        # GregTech helper: GTUtility.saveItem(nbt, key, stack)
        if owner.endswith("/GTUtility") and name in GT_HELPERS and NBT_COMPOUND in descriptor:
            key, dynamic, key_index = _nearest_key(cls, instructions, index, static_keys=static_keys)
            if not key:
                continue
            field_info = _nearest_field(cls, instructions, max(key_index, 0) + 1, index) \
                if not dynamic else None
            write = NbtWrite(key=key, kind="tag", method=method_name, dynamic=dynamic)
            if field_info:
                write.java_field, write.java_field_desc, write.field_owner = field_info
            record(write)
            continue
        if owner in (NBT_COMPOUND, NBT_LIST, NBT_BASE):
            continue
        args = descriptor_args(descriptor)
        if any(NBT_COMPOUND in arg for arg in args) and not _is_save_method(name):
            simple = owner.rsplit("/", 1)[-1]
            delegate = "%s.%s" % (simple, name)
            if delegate not in contract.delegates:
                contract.delegates.append(delegate)
    # An inline compound that was stored somewhere we could not follow is a
    # nested payload, never a top-level key.
    while contexts:
        close_context(None)
    return contract


def _is_save_method(name):
    return name in SAVE_METHODS or name in ("<init>", "saveNBTData", "loadNBTData")


def scan_class(cls):
    """Scan the NBT serialisation methods *and* the helpers they call."""
    merged = NbtContract()
    queue = [method for method in cls.method_values() if method.name in SAVE_METHODS]
    seen = set()
    while queue:
        method = queue.pop(0)
        marker = (method.name, method.descriptor)
        if marker in seen:
            continue
        seen.add(marker)
        merged.merge(scan_method(cls, method))
        if not method.code:
            continue
        for insn in decode(method.code):
            call = _call(cls, insn)
            if not call:
                continue
            owner, name, descriptor = call
            if owner != cls.name or name in SAVE_METHODS:
                continue
            args = descriptor_args(descriptor)
            if not any(NBT_COMPOUND in arg for arg in args):
                continue
            helper = cls.method(name, descriptor)
            if helper is not None and helper.code:
                queue.append(helper)
    return merged


def scan_named_methods(cls, names):
    merged = NbtContract()
    for method in cls.method_values():
        if method.name in names:
            merged.merge(scan_method(cls, method))
    return merged
