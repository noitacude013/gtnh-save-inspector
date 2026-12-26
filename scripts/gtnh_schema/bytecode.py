"""JVM bytecode decoding helpers.

The inspector only needs to understand the straight-line, javac-generated
``saveNBTData``/``loadNBTData`` methods GregTech uses. A full verifier is not
required, but the instruction walker must never desynchronise, so every opcode
(including ``tableswitch``/``lookupswitch``/``wide``) is decoded with its exact
length.
"""

from __future__ import annotations

import struct

# operand byte counts for fixed-width opcodes (index = opcode)
_FIXED = [0] * 256
for _op in range(0x00, 0x10):
    _FIXED[_op] = 0
_FIXED[0x10] = 1                    # bipush
_FIXED[0x11] = 2                    # sipush
_FIXED[0x12] = 1                    # ldc
_FIXED[0x13] = 2                    # ldc_w
_FIXED[0x14] = 2                    # ldc2_w
for _op in range(0x15, 0x1A):
    _FIXED[_op] = 1                 # iload..aload
for _op in range(0x1A, 0x36):
    _FIXED[_op] = 0                 # iload_0..saload
for _op in range(0x36, 0x3B):
    _FIXED[_op] = 1                 # istore..astore
for _op in range(0x3B, 0x84):
    _FIXED[_op] = 0                 # stores..lxor
_FIXED[0x84] = 2                    # iinc
for _op in range(0x85, 0x99):
    _FIXED[_op] = 0                 # i2l..dcmpg
for _op in range(0x99, 0xA9):
    _FIXED[_op] = 2                 # if* + goto + jsr
_FIXED[0xA9] = 1                    # ret
for _op in range(0xAC, 0xB2):
    _FIXED[_op] = 0                 # returns
for _op in range(0xB2, 0xB9):
    _FIXED[_op] = 2                 # get/put/invokevirtual..static
_FIXED[0xB9] = 4                    # invokeinterface
_FIXED[0xBA] = 4                    # invokedynamic
_FIXED[0xBB] = 2                    # new
_FIXED[0xBC] = 1                    # newarray
_FIXED[0xBD] = 2                    # anewarray
_FIXED[0xBE] = 0                    # arraylength
_FIXED[0xBF] = 0                    # athrow
_FIXED[0xC0] = 2                    # checkcast
_FIXED[0xC1] = 2                    # instanceof
_FIXED[0xC2] = 0                    # monitorenter
_FIXED[0xC3] = 0                    # monitorexit
_FIXED[0xC5] = 3                    # multianewarray
_FIXED[0xC6] = 2                    # ifnull
_FIXED[0xC7] = 2                    # ifnonnull
_FIXED[0xC8] = 4                    # goto_w
_FIXED[0xC9] = 4                    # jsr_w

_NAMES = {
    0x00: "nop", 0x01: "aconst_null", 0x02: "iconst_m1", 0x03: "iconst_0",
    0x04: "iconst_1", 0x05: "iconst_2", 0x06: "iconst_3", 0x07: "iconst_4",
    0x08: "iconst_5", 0x09: "lconst_0", 0x0A: "lconst_1", 0x0B: "fconst_0",
    0x0C: "fconst_1", 0x0D: "fconst_2", 0x0E: "dconst_0", 0x0F: "dconst_1",
    0x10: "bipush", 0x11: "sipush", 0x12: "ldc", 0x13: "ldc_w", 0x14: "ldc2_w",
    0x15: "iload", 0x16: "lload", 0x17: "fload", 0x18: "dload", 0x19: "aload",
    0x36: "istore", 0x37: "lstore", 0x38: "fstore", 0x39: "dstore", 0x3A: "astore",
    0x57: "pop", 0x58: "pop2", 0x59: "dup", 0x5A: "dup_x1", 0x5B: "dup_x2",
    0x5C: "dup2", 0x5D: "dup2_x1", 0x5E: "dup2_x2", 0x5F: "swap",
    0x84: "iinc", 0xA7: "goto", 0xA8: "jsr", 0xA9: "ret", 0xAA: "tableswitch",
    0xAB: "lookupswitch", 0xAC: "ireturn", 0xAD: "lreturn", 0xAE: "freturn",
    0xAF: "dreturn", 0xB0: "areturn", 0xB1: "return",
    0xB2: "getstatic", 0xB3: "putstatic", 0xB4: "getfield", 0xB5: "putfield",
    0xB6: "invokevirtual", 0xB7: "invokespecial", 0xB8: "invokestatic",
    0xB9: "invokeinterface", 0xBA: "invokedynamic", 0xBB: "new", 0xBC: "newarray",
    0xBD: "anewarray", 0xBE: "arraylength", 0xBF: "athrow", 0xC0: "checkcast",
    0xC1: "instanceof", 0xC2: "monitorenter", 0xC3: "monitorexit",
    0xC4: "wide", 0xC5: "multianewarray", 0xC6: "ifnull", 0xC7: "ifnonnull",
    0xC8: "goto_w", 0xC9: "jsr_w",
}

for _op in range(0x1A, 0x1E):
    _NAMES[_op] = "iload_%d" % (_op - 0x1A)
for _op in range(0x1E, 0x22):
    _NAMES[_op] = "lload_%d" % (_op - 0x1E)
for _op in range(0x22, 0x26):
    _NAMES[_op] = "fload_%d" % (_op - 0x22)
for _op in range(0x26, 0x2A):
    _NAMES[_op] = "dload_%d" % (_op - 0x26)
for _op in range(0x2A, 0x2E):
    _NAMES[_op] = "aload_%d" % (_op - 0x2A)
for _op in range(0x3B, 0x3F):
    _NAMES[_op] = "istore_%d" % (_op - 0x3B)
for _op in range(0x3F, 0x43):
    _NAMES[_op] = "lstore_%d" % (_op - 0x3F)
for _op in range(0x43, 0x47):
    _NAMES[_op] = "fstore_%d" % (_op - 0x43)
for _op in range(0x47, 0x4B):
    _NAMES[_op] = "dstore_%d" % (_op - 0x47)
for _op in range(0x4B, 0x4F):
    _NAMES[_op] = "astore_%d" % (_op - 0x4B)

_CONDITIONAL = {
    0x99: "ifeq", 0x9A: "ifne", 0x9B: "iflt", 0x9C: "ifge", 0x9D: "ifgt",
    0x9E: "ifle", 0x9F: "if_icmpeq", 0xA0: "if_icmpne", 0xA1: "if_icmplt",
    0xA2: "if_icmpge", 0xA3: "if_icmpgt", 0xA4: "if_icmple", 0xA5: "if_acmpeq",
    0xA6: "if_acmpne", 0xC6: "ifnull", 0xC7: "ifnonnull",
}
_NAMES.update(_CONDITIONAL)


class Insn:
    """One decoded instruction."""

    __slots__ = ("pc", "op", "operands", "size")

    def __init__(self, pc, op, operands, size):
        self.pc = pc
        self.op = op
        self.operands = operands
        self.size = size

    @property
    def name(self):
        return _NAMES.get(self.op, "op_0x%02x" % self.op)

    def __repr__(self):
        return "Insn(%d, %s, %r)" % (self.pc, self.name, self.operands)


def decode(code):
    """Yield :class:`Insn` objects for a method body."""
    pos = 0
    size_of = len(code)
    while pos < size_of:
        start = pos
        op = code[pos]
        pos += 1
        if op in (0xAA, 0xAB):  # tableswitch / lookupswitch
            pad = (4 - (pos % 4)) % 4
            pos += pad
            if op == 0xAA:
                default, low, high = struct.unpack_from(">iii", code, pos)
                pos += 12
                count = high - low + 1
                pos += 4 * count
                operands = (default, low, high)
            else:
                default, pairs = struct.unpack_from(">ii", code, pos)
                pos += 8
                pos += 8 * pairs
                operands = (default, pairs)
        elif op == 0xC4:  # wide
            modified = code[pos]
            pos += 1
            if modified == 0x84:
                index = struct.unpack_from(">H", code, pos)[0]
                pos += 2
                amount = struct.unpack_from(">h", code, pos)[0]
                pos += 2
                operands = (modified, index, amount)
            else:
                index = struct.unpack_from(">H", code, pos)[0]
                pos += 2
                operands = (modified, index)
        else:
            length = _FIXED[op]
            if length == 0:
                operands = ()
            elif length == 1:
                operands = (code[pos],)
                pos += 1
            elif length == 2:
                operands = (struct.unpack_from(">H", code, pos)[0],)
                pos += 2
            elif length == 3:
                operands = (struct.unpack_from(">H", code, pos)[0], code[pos + 2])
                pos += 3
            elif length == 4:
                operands = (struct.unpack_from(">H", code, pos)[0],
                            code[pos + 2], code[pos + 3])
                pos += 4
            else:  # pragma: no cover - defensive
                raise ValueError("bad operand length %d for opcode 0x%02x" % (length, op))
        yield Insn(start, op, operands, pos - start)


def descriptor_args(descriptor):
    """Split a method descriptor into argument descriptors."""
    if not descriptor.startswith("("):
        return []
    args = []
    index = 1
    while index < len(descriptor) and descriptor[index] != ")":
        dims = 0
        while descriptor[index] == "[":
            dims += 1
            index += 1
        char = descriptor[index]
        if char == "L":
            end = descriptor.index(";", index)
            args.append("[" * dims + descriptor[index:end + 1])
            index = end + 1
        else:
            args.append("[" * dims + char)
            index += 1
    return args


def descriptor_return(descriptor):
    close = descriptor.find(")")
    if close < 0:
        return ""
    return descriptor[close + 1:]


def is_reference(descriptor):
    return descriptor.startswith("L") or descriptor.startswith("[")
