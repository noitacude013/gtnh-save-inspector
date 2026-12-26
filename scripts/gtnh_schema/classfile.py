"""Minimal, dependency-free JVM class-file reader.

Only the pieces needed to understand GregTech tile entities are implemented:
the constant pool, class/field/method tables and the ``Code`` attribute.
Annotations, debug tables and stack-map frames are skipped (their length is
known from the attribute header, so skipping is exact).

The parser is deliberately strict: anything malformed raises
:class:`ClassFormatError` instead of returning half-parsed data, because a
silent mismatch would produce a wrong machine schema.
"""

from __future__ import annotations

import struct

MAGIC = 0xCAFEBABE

ACC_PUBLIC = 0x0001
ACC_PRIVATE = 0x0002
ACC_PROTECTED = 0x0004
ACC_STATIC = 0x0008
ACC_FINAL = 0x0010
ACC_SUPER = 0x0020
ACC_SYNCHRONIZED = 0x0020
ACC_VOLATILE = 0x0040
ACC_BRIDGE = 0x0040
ACC_TRANSIENT = 0x0080
ACC_VARARGS = 0x0080
ACC_INTERFACE = 0x0200
ACC_ABSTRACT = 0x0400
ACC_SYNTHETIC = 0x1000
ACC_ANNOTATION = 0x2000
ACC_ENUM = 0x4000

# constant-pool tags
CP_UTF8 = 1
CP_INTEGER = 3
CP_FLOAT = 4
CP_LONG = 5
CP_DOUBLE = 6
CP_CLASS = 7
CP_STRING = 8
CP_FIELDREF = 9
CP_METHODREF = 10
CP_INTERFACE_METHODREF = 11
CP_NAME_AND_TYPE = 12
CP_METHOD_HANDLE = 15
CP_METHOD_TYPE = 16
CP_DYNAMIC = 17
CP_INVOKE_DYNAMIC = 18
CP_MODULE = 19
CP_PACKAGE = 20


class ClassFormatError(ValueError):
    """Raised when a class file cannot be parsed."""


class ConstantPool:
    """Constant pool with convenient typed accessors."""

    __slots__ = ("entries",)

    def __init__(self, entries):
        self.entries = entries

    def __len__(self):
        return len(self.entries)

    def _entry(self, index):
        if not isinstance(index, int) or index <= 0 or index >= len(self.entries):
            return None
        return self.entries[index]

    def utf8(self, index):
        entry = self._entry(index)
        if entry and entry[0] == CP_UTF8:
            return entry[1]
        return ""

    def class_name(self, index):
        """Internal (slash separated) name for a CONSTANT_Class index."""
        entry = self._entry(index)
        if entry and entry[0] == CP_CLASS:
            return self.utf8(entry[1])
        return ""

    def string(self, index):
        entry = self._entry(index)
        if entry and entry[0] == CP_STRING:
            return self.utf8(entry[1])
        return None

    def name_and_type(self, index):
        entry = self._entry(index)
        if entry and entry[0] == CP_NAME_AND_TYPE:
            return self.utf8(entry[1]), self.utf8(entry[2])
        return "", ""

    def member_ref(self, index):
        """``(owner, name, descriptor)`` for a field/method reference index."""
        entry = self._entry(index)
        if entry and entry[0] in (CP_FIELDREF, CP_METHODREF, CP_INTERFACE_METHODREF):
            owner = self.class_name(entry[1])
            name, desc = self.name_and_type(entry[2])
            return owner, name, desc
        return "", "", ""

    def constant(self, index):
        """Decode a loadable constant: ``(kind, value)`` or ``None``.

        ``kind`` is one of ``int``, ``float``, ``long``, ``double``, ``string``.
        """
        entry = self._entry(index)
        if not entry:
            return None
        tag = entry[0]
        if tag == CP_INTEGER:
            return "int", entry[1]
        if tag == CP_FLOAT:
            return "float", entry[1]
        if tag == CP_LONG:
            return "long", entry[1]
        if tag == CP_DOUBLE:
            return "double", entry[1]
        if tag == CP_STRING:
            return "string", self.utf8(entry[1])
        return None

    def method_handle(self, index):
        """``(reference_kind, owner, name, descriptor)`` for a method handle."""
        entry = self._entry(index)
        if entry and entry[0] == CP_METHOD_HANDLE:
            owner, name, desc = self.member_ref(entry[2])
            return entry[1], owner, name, desc
        return None


class Field:
    __slots__ = ("access", "name", "descriptor", "constant")

    def __init__(self, access, name, descriptor, constant=None):
        self.access = access
        self.name = name
        self.descriptor = descriptor
        self.constant = constant

    @property
    def is_static(self):
        return bool(self.access & ACC_STATIC)

    def __repr__(self):
        return "Field(%r, %r)" % (self.name, self.descriptor)


class Method:
    __slots__ = ("access", "name", "descriptor", "code", "max_stack", "max_locals", "exceptions")

    def __init__(self, access, name, descriptor, code=None, max_stack=0, max_locals=0,
                 exceptions=()):
        self.access = access
        self.name = name
        self.descriptor = descriptor
        self.code = code
        self.max_stack = max_stack
        self.max_locals = max_locals
        self.exceptions = tuple(exceptions)

    @property
    def is_static(self):
        return bool(self.access & ACC_STATIC)

    def __repr__(self):
        return "Method(%r, %r, code=%s)" % (
            self.name, self.descriptor, "yes" if self.code else "no")

    @property
    def key(self):
        return self.name + self.descriptor


class JavaClass:
    __slots__ = ("name", "super_name", "interfaces", "access", "major", "minor",
                 "fields", "methods", "pool", "source")

    def __init__(self, name, super_name, interfaces, access, major, minor, fields,
                 methods, pool, source=""):
        self.name = name
        self.super_name = super_name
        self.interfaces = tuple(interfaces)
        self.access = access
        self.major = major
        self.minor = minor
        self.fields = fields
        self.methods = methods
        self.pool = pool
        self.source = source

    @property
    def package(self):
        return self.name.rsplit("/", 1)[0] if "/" in self.name else ""

    @property
    def simple_name(self):
        return self.name.rsplit("/", 1)[-1]

    @property
    def is_abstract(self):
        return bool(self.access & ACC_ABSTRACT)

    @property
    def is_interface(self):
        return bool(self.access & ACC_INTERFACE)

    def method(self, name, descriptor=None):
        if descriptor is not None:
            return self.methods.get(name + descriptor)
        for key, value in self.methods.items():
            if value.name == name:
                return value
        return None

    def method_values(self):
        return self.methods.values()

    def instance_fields(self):
        return [field for field in self.fields if not field.is_static]

    def field_map(self):
        return {field.name: field for field in self.fields}

    def string_constants(self):
        """Every UTF-8 constant referenced through a CONSTANT_String entry."""
        found = []
        for entry in self.pool.entries:
            if entry and entry[0] == CP_STRING:
                text = self.pool.utf8(entry[1])
                if text:
                    found.append(text)
        return found

    def referenced_classes(self):
        """Internal names of every class referenced from the constant pool."""
        found = set()
        for entry in self.pool.entries:
            if entry and entry[0] == CP_CLASS:
                name = self.pool.utf8(entry[1])
                if name:
                    found.add(name)
        return found

    def __repr__(self):
        return "JavaClass(%r)" % (self.name,)


def _read_u1(data, pos):
    return data[pos], pos + 1


def _read_u2(data, pos):
    return struct.unpack_from(">H", data, pos)[0], pos + 2


def _read_u4(data, pos):
    return struct.unpack_from(">I", data, pos)[0], pos + 4


def _parse_pool(data, pos):
    count, pos = _read_u2(data, pos)
    entries = [None] * count
    index = 1
    while index < count:
        tag, pos = _read_u1(data, pos)
        if tag == CP_UTF8:
            length, pos = _read_u2(data, pos)
            entries[index] = (CP_UTF8, data[pos:pos + length].decode("utf-8", "replace"))
            pos += length
        elif tag == CP_INTEGER:
            value, pos = struct.unpack_from(">i", data, pos)[0], pos + 4
            entries[index] = (CP_INTEGER, value)
        elif tag == CP_FLOAT:
            value, pos = struct.unpack_from(">f", data, pos)[0], pos + 4
            entries[index] = (CP_FLOAT, value)
        elif tag == CP_LONG:
            value, pos = struct.unpack_from(">q", data, pos)[0], pos + 8
            entries[index] = (CP_LONG, value)
            index += 1
        elif tag == CP_DOUBLE:
            value, pos = struct.unpack_from(">d", data, pos)[0], pos + 8
            entries[index] = (CP_DOUBLE, value)
            index += 1
        elif tag in (CP_CLASS, CP_STRING, CP_METHOD_TYPE, CP_MODULE, CP_PACKAGE):
            value, pos = _read_u2(data, pos)
            entries[index] = (tag, value)
        elif tag in (CP_FIELDREF, CP_METHODREF, CP_INTERFACE_METHODREF,
                     CP_NAME_AND_TYPE, CP_DYNAMIC, CP_INVOKE_DYNAMIC):
            first, pos = _read_u2(data, pos)
            second, pos = _read_u2(data, pos)
            entries[index] = (tag, first, second)
        elif tag == CP_METHOD_HANDLE:
            kind, pos = _read_u1(data, pos)
            value, pos = _read_u2(data, pos)
            entries[index] = (CP_METHOD_HANDLE, kind, value)
        else:
            raise ClassFormatError("unknown constant-pool tag %d at index %d" % (tag, index))
        index += 1
    return entries, pos


def _skip_attributes(data, pos, count):
    """Return ``(attributes, new_pos)`` where attributes are ``(name, bytes)``."""
    attributes = []
    for _ in range(count):
        name_index, pos = _read_u2(data, pos)
        length, pos = _read_u4(data, pos)
        payload = data[pos:pos + length]
        if len(payload) != length:
            raise ClassFormatError("truncated attribute payload")
        attributes.append((name_index, payload))
        pos += length
    return attributes, pos


def parse_class(data, source="", with_code=True):
    """Parse a class file into a :class:`JavaClass`.

    ``with_code=False`` still walks every attribute (so lengths stay exact) but
    drops the instruction bytes; used by the first indexing pass where only the
    hierarchy matters.
    """
    if len(data) < 12 or struct.unpack_from(">I", data, 0)[0] != MAGIC:
        raise ClassFormatError("not a class file")
    minor, major = struct.unpack_from(">HH", data, 4)
    pos = 8
    pool_entries, pos = _parse_pool(data, pos)
    pool = ConstantPool(pool_entries)

    access, pos = _read_u2(data, pos)
    this_index, pos = _read_u2(data, pos)
    super_index, pos = _read_u2(data, pos)
    interfaces_count, pos = _read_u2(data, pos)
    interfaces = []
    for _ in range(interfaces_count):
        value, pos = _read_u2(data, pos)
        interfaces.append(pool.class_name(value))

    fields = []
    fields_count, pos = _read_u2(data, pos)
    for _ in range(fields_count):
        field_access, pos = _read_u2(data, pos)
        name_index, pos = _read_u2(data, pos)
        descriptor_index, pos = _read_u2(data, pos)
        attributes_count, pos = _read_u2(data, pos)
        attributes, pos = _skip_attributes(data, pos, attributes_count)
        constant = None
        for attr_name, payload in attributes:
            if pool.utf8(attr_name) == "ConstantValue" and len(payload) >= 2:
                value_index = struct.unpack_from(">H", payload, 0)[0]
                constant = pool.constant(value_index)
                break
        fields.append(Field(field_access, pool.utf8(name_index),
                            pool.utf8(descriptor_index), constant))

    methods = {}
    methods_count, pos = _read_u2(data, pos)
    for _ in range(methods_count):
        method_access, pos = _read_u2(data, pos)
        name_index, pos = _read_u2(data, pos)
        descriptor_index, pos = _read_u2(data, pos)
        attributes_count, pos = _read_u2(data, pos)
        attributes, pos = _skip_attributes(data, pos, attributes_count)
        name = pool.utf8(name_index)
        descriptor = pool.utf8(descriptor_index)
        code = None
        max_stack = 0
        max_locals = 0
        exceptions = []
        for attr_name, payload in attributes:
            if pool.utf8(attr_name) != "Code":
                continue
            cursor = 0
            max_stack = struct.unpack_from(">H", payload, cursor)[0]
            cursor += 2
            max_locals = struct.unpack_from(">H", payload, cursor)[0]
            cursor += 2
            code_length = struct.unpack_from(">I", payload, cursor)[0]
            cursor += 4
            if with_code:
                code = payload[cursor:cursor + code_length]
            cursor += code_length
            exception_count = struct.unpack_from(">H", payload, cursor)[0]
            cursor += 2
            for _ in range(exception_count):
                start, end, handler, catch_type = struct.unpack_from(">HHHH", payload, cursor)
                cursor += 8
                exceptions.append((start, end, handler, pool.class_name(catch_type)))
            break
        method = Method(method_access, name, descriptor, code, max_stack, max_locals, exceptions)
        methods[method.key] = method

    result = JavaClass(
        pool.class_name(this_index),
        pool.class_name(super_index),
        interfaces,
        access,
        major,
        minor,
        fields,
        methods,
        pool,
        source,
    )
    return result


def parse_header(data):
    """Cheaply read ``(name, super, interfaces, access)`` without method bodies.

    Used for the first indexing pass, where keeping every parsed class would
    cost hundreds of megabytes.
    """
    if len(data) < 12 or struct.unpack_from(">I", data, 0)[0] != MAGIC:
        raise ClassFormatError("not a class file")
    pos = 8
    pool_entries, pos = _parse_pool(data, pos)
    pool = ConstantPool(pool_entries)
    access, pos = _read_u2(data, pos)
    this_index, pos = _read_u2(data, pos)
    super_index, pos = _read_u2(data, pos)
    interfaces_count, pos = _read_u2(data, pos)
    interfaces = []
    for _ in range(interfaces_count):
        value, pos = _read_u2(data, pos)
        interfaces.append(pool.class_name(value))
    return pool.class_name(this_index), pool.class_name(super_index), interfaces, access


def internal_to_dotted(name):
    return name.replace("/", ".")


def dotted_to_internal(name):
    return name.replace(".", "/")


def package_of(dotted_name):
    return dotted_name.rsplit(".", 1)[0] if "." in dotted_name else ""
