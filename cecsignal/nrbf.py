"""
MS-NRBF (.NET BinaryFormatter) reader/writer, written from the [MS-NRBF] spec.

.cshw files are a C# object graph (`rshwFormat`, from the RR Engine) dumped with
BinaryFormatter. Instead of deserialising into real classes (which needs .NET
and the game's assembly), we parse the *record stream* into plain Python
objects, edit the values we care about, and write the records back.

Re-serialising an unedited document gives back the same bytes, so class names,
assembly names, member order, object ids and the metadata we don't touch all
stay exactly as the game wrote them.
"""

from __future__ import annotations

import io
import struct
from array import array
from dataclasses import dataclass, field
from typing import Any, Iterator

# --------------------------------------------------------------------------
# enums
# --------------------------------------------------------------------------

class RT:  # RecordTypeEnumeration
    SerializedStreamHeader = 0
    ClassWithId = 1
    SystemClassWithMembers = 2
    ClassWithMembers = 3
    SystemClassWithMembersAndTypes = 4
    ClassWithMembersAndTypes = 5
    BinaryObjectString = 6
    BinaryArray = 7
    MemberPrimitiveTyped = 8
    MemberReference = 9
    ObjectNull = 10
    MessageEnd = 11
    BinaryLibrary = 12
    ObjectNullMultiple256 = 13
    ObjectNullMultiple = 14
    ArraySinglePrimitive = 15
    ArraySingleObject = 16
    ArraySingleString = 17
    MethodCall = 21
    MethodReturn = 22


class BT:  # BinaryTypeEnumeration
    Primitive = 0
    String = 1
    Object = 2
    SystemClass = 3
    Class = 4
    ObjectArray = 5
    StringArray = 6
    PrimitiveArray = 7


class PT:  # PrimitiveTypeEnumeration
    Boolean = 1
    Byte = 2
    Char = 3
    Decimal = 5
    Double = 6
    Int16 = 7
    Int32 = 8
    Int64 = 9
    SByte = 10
    Single = 11
    TimeSpan = 12
    DateTime = 13
    UInt16 = 14
    UInt32 = 15
    UInt64 = 16
    Null = 17
    String = 18


# fixed-size primitives: struct code. Boolean is kept as its raw byte so
# odd values (anything other than 0/1) survive a round trip.
_FIXED = {
    PT.Boolean: "B", PT.Byte: "B", PT.SByte: "b",
    PT.Int16: "h", PT.UInt16: "H",
    PT.Int32: "i", PT.UInt32: "I",
    PT.Int64: "q", PT.UInt64: "Q",
    PT.Single: "f", PT.Double: "d",
    PT.TimeSpan: "q", PT.DateTime: "Q",
}
# array module type codes with the right item size (checked at import)
_ARRAY_CODE = {
    PT.Boolean: "B", PT.Byte: "B", PT.SByte: "b",
    PT.Int16: "h", PT.UInt16: "H",
    PT.Int32: "i", PT.UInt32: "I",
    PT.Int64: "q", PT.UInt64: "Q",
    PT.Single: "f", PT.Double: "d",
    PT.TimeSpan: "q", PT.DateTime: "Q",
}
for _pt, _code in _ARRAY_CODE.items():
    assert array(_code).itemsize == struct.calcsize("<" + _FIXED[_pt]), (_pt, _code)

import sys as _sys
_BIG_ENDIAN_HOST = _sys.byteorder == "big"


class NrbfError(Exception):
    pass


# --------------------------------------------------------------------------
# record objects
# --------------------------------------------------------------------------

@dataclass
class ClassInfo:
    object_id: int
    name: str
    member_names: list[str]


@dataclass
class MemberTypeInfo:
    binary_types: list[int]
    additional: list[Any]  # per member: None | prim type int | str | (str, lib_id)


@dataclass
class Record:
    """Base class. `libs` holds BinaryLibrary records that came right before
    this record in the stream (they can appear anywhere a record can)."""
    libs: list["BinaryLibrary"] = field(default_factory=list, kw_only=True)


@dataclass
class Header(Record):
    root_id: int
    header_id: int
    major: int = 1
    minor: int = 0


@dataclass
class BinaryLibrary(Record):
    library_id: int
    name: str


@dataclass
class ClassRecord(Record):
    """Record types 1-5.

    For ClassWithId (1), `metadata_id` points at an earlier class record whose
    ClassInfo/MemberTypeInfo describe this one; `class_info.object_id` holds
    this record's own object id.
    """
    rtype: int
    class_info: ClassInfo
    member_types: MemberTypeInfo | None
    library_id: int | None
    values: list[Any]
    metadata_id: int | None = None

    @property
    def object_id(self) -> int:
        return self.class_info.object_id

    @property
    def name(self) -> str:
        return self.class_info.name

    def index_of(self, member: str) -> int:
        names = self.class_info.member_names
        if member in names:
            return names.index(member)
        # auto-property backing field: "<foo>k__BackingField"
        backing = f"<{member}>k__BackingField"
        if backing in names:
            return names.index(backing)
        raise KeyError(member)

    def has(self, member: str) -> bool:
        try:
            self.index_of(member)
            return True
        except KeyError:
            return False

    def get(self, member: str) -> Any:
        return self.values[self.index_of(member)]

    def set(self, member: str, value: Any) -> None:
        self.values[self.index_of(member)] = value


@dataclass
class Primitive:
    """An inline primitive member value (no record header in the stream)."""
    ptype: int
    value: Any


@dataclass
class BinaryObjectString(Record):
    object_id: int
    value: str


@dataclass
class MemberPrimitiveTyped(Record):
    ptype: int
    value: Any


@dataclass
class MemberReference(Record):
    id_ref: int


@dataclass
class ObjectNull(Record):
    pass


@dataclass
class ObjectNullMultiple(Record):
    count: int
    small: bool  # True -> ObjectNullMultiple256 (1-byte count)


@dataclass
class ArraySinglePrimitive(Record):
    object_id: int
    ptype: int
    values: Any  # bytes for Byte, array.array for fixed types, list otherwise


@dataclass
class ArraySingleObject(Record):
    object_id: int
    length: int
    elements: list[Any]
    string_array: bool = False  # True -> ArraySingleString


@dataclass
class BinaryArray(Record):
    object_id: int
    array_type: int
    rank: int
    lengths: list[int]
    lower_bounds: list[int] | None
    btype: int
    additional: Any
    elements: list[Any]


@dataclass
class MessageEnd(Record):
    pass


# --------------------------------------------------------------------------
# reader
# --------------------------------------------------------------------------

class _Reader:
    def __init__(self, data: bytes):
        self.buf = memoryview(data)
        self.pos = 0
        # object id of a class record -> (ClassInfo, MemberTypeInfo|None, rtype, library_id)
        self.metadata: dict[int, ClassRecord] = {}

    # -- low level ---------------------------------------------------------
    def take(self, n: int) -> memoryview:
        if n < 0 or self.pos + n > len(self.buf):
            raise NrbfError(f"unexpected end of stream at {self.pos} (wanted {n} bytes)")
        mv = self.buf[self.pos:self.pos + n]
        self.pos += n
        return mv

    def u8(self) -> int:
        return self.take(1)[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def lps(self) -> str:
        """LengthPrefixedString: 7-bit varint length, then UTF-8."""
        length = 0
        shift = 0
        for i in range(5):
            b = self.u8()
            length |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
        else:
            raise NrbfError("bad string length prefix")
        return bytes(self.take(length)).decode("utf-8", errors="surrogateescape")

    def char(self) -> str:
        first = self.buf[self.pos]
        if first < 0x80:
            n = 1
        elif first >> 5 == 0b110:
            n = 2
        elif first >> 4 == 0b1110:
            n = 3
        else:
            n = 4
        return bytes(self.take(n)).decode("utf-8", errors="surrogateescape")

    def primitive(self, ptype: int) -> Any:
        if ptype in _FIXED:
            fmt = "<" + _FIXED[ptype]
            return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]
        if ptype == PT.Char:
            return self.char()
        if ptype in (PT.Decimal, PT.String):
            return self.lps()
        if ptype == PT.Null:
            return None
        raise NrbfError(f"unknown primitive type {ptype} at {self.pos}")

    def primitive_array(self, ptype: int, count: int) -> Any:
        if ptype == PT.Byte:
            return bytes(self.take(count))
        if ptype in _ARRAY_CODE:
            arr = array(_ARRAY_CODE[ptype])
            arr.frombytes(self.take(count * arr.itemsize))
            if _BIG_ENDIAN_HOST:
                arr.byteswap()
            return arr
        return [self.primitive(ptype) for _ in range(count)]

    # -- structures ---------------------------------------------------------
    def class_info(self) -> ClassInfo:
        oid = self.i32()
        name = self.lps()
        count = self.i32()
        if count < 0 or count > 1_000_000:
            raise NrbfError(f"silly member count {count}")
        return ClassInfo(oid, name, [self.lps() for _ in range(count)])

    def additional_info(self, btype: int) -> Any:
        if btype in (BT.Primitive, BT.PrimitiveArray):
            return self.u8()
        if btype == BT.SystemClass:
            return self.lps()
        if btype == BT.Class:
            return (self.lps(), self.i32())
        return None

    def member_type_info(self, count: int) -> MemberTypeInfo:
        types = [self.u8() for _ in range(count)]
        return MemberTypeInfo(types, [self.additional_info(t) for t in types])

    # -- records -------------------------------------------------------------
    def record(self) -> Record:
        libs: list[BinaryLibrary] = []
        while True:
            start = self.pos
            rt = self.u8()
            if rt == RT.BinaryLibrary:
                libs.append(BinaryLibrary(self.i32(), self.lps()))
                continue
            rec = self._record_body(rt, start)
            rec.libs = libs
            return rec

    def _record_body(self, rt: int, start: int) -> Record:
        if rt == RT.SerializedStreamHeader:
            return Header(self.i32(), self.i32(), self.i32(), self.i32())
        if rt in (RT.ClassWithMembersAndTypes, RT.SystemClassWithMembersAndTypes,
                  RT.ClassWithMembers, RT.SystemClassWithMembers):
            ci = self.class_info()
            mti = None
            if rt in (RT.ClassWithMembersAndTypes, RT.SystemClassWithMembersAndTypes):
                mti = self.member_type_info(len(ci.member_names))
            lib = self.i32() if rt in (RT.ClassWithMembersAndTypes, RT.ClassWithMembers) else None
            rec = ClassRecord(rt, ci, mti, lib, [])
            self.metadata[ci.object_id] = rec
            rec.values = self.member_values(ci, mti)
            return rec
        if rt == RT.ClassWithId:
            oid = self.i32()
            meta_id = self.i32()
            meta = self.metadata.get(meta_id)
            if meta is None:
                raise NrbfError(f"ClassWithId refers to unknown metadata {meta_id}")
            ci = ClassInfo(oid, meta.class_info.name, meta.class_info.member_names)
            rec = ClassRecord(rt, ci, meta.member_types, meta.library_id, [], metadata_id=meta_id)
            rec.values = self.member_values(ci, meta.member_types)
            return rec
        if rt == RT.BinaryObjectString:
            return BinaryObjectString(self.i32(), self.lps())
        if rt == RT.MemberPrimitiveTyped:
            pt = self.u8()
            return MemberPrimitiveTyped(pt, self.primitive(pt))
        if rt == RT.MemberReference:
            return MemberReference(self.i32())
        if rt == RT.ObjectNull:
            return ObjectNull()
        if rt == RT.ObjectNullMultiple256:
            return ObjectNullMultiple(self.u8(), True)
        if rt == RT.ObjectNullMultiple:
            return ObjectNullMultiple(self.i32(), False)
        if rt == RT.MessageEnd:
            return MessageEnd()
        if rt == RT.ArraySinglePrimitive:
            oid = self.i32()
            n = self.i32()
            pt = self.u8()
            return ArraySinglePrimitive(oid, pt, self.primitive_array(pt, n))
        if rt in (RT.ArraySingleObject, RT.ArraySingleString):
            oid = self.i32()
            n = self.i32()
            return ArraySingleObject(oid, n, self.element_records(n), rt == RT.ArraySingleString)
        if rt == RT.BinaryArray:
            oid = self.i32()
            atype = self.u8()
            rank = self.i32()
            lengths = [self.i32() for _ in range(rank)]
            lower = [self.i32() for _ in range(rank)] if atype in (3, 4, 5) else None
            bt = self.u8()
            add = self.additional_info(bt)
            total = 1
            for n in lengths:
                total *= n
            if bt == BT.Primitive:
                elements = [Primitive(add, v) for v in self.primitive_array(add, total)]
            else:
                elements = self.element_records(total)
            return BinaryArray(oid, atype, rank, lengths, lower, bt, add, elements)
        raise NrbfError(f"unsupported record type {rt} at offset {start}")

    def element_records(self, n: int) -> list[Record]:
        out: list[Record] = []
        filled = 0
        while filled < n:
            rec = self.record()
            out.append(rec)
            filled += rec.count if isinstance(rec, ObjectNullMultiple) else 1
        if filled != n:
            raise NrbfError("null run overflows array")
        return out

    def member_values(self, ci: ClassInfo, mti: MemberTypeInfo | None) -> list[Any]:
        values = []
        for i in range(len(ci.member_names)):
            if mti is not None and mti.binary_types[i] == BT.Primitive:
                pt = mti.additional[i]
                values.append(Primitive(pt, self.primitive(pt)))
            else:
                values.append(self.record())
        return values


# --------------------------------------------------------------------------
# writer
# --------------------------------------------------------------------------

class _Writer:
    def __init__(self):
        self.out = io.BytesIO()

    def u8(self, v: int):
        self.out.write(bytes((v & 0xFF,)))

    def i32(self, v: int):
        self.out.write(struct.pack("<i", v))

    def lps(self, s: str):
        data = s.encode("utf-8", errors="surrogateescape")
        n = len(data)
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                self.u8(b | 0x80)
            else:
                self.u8(b)
                break
        self.out.write(data)

    def primitive(self, ptype: int, value: Any):
        if ptype in _FIXED:
            self.out.write(struct.pack("<" + _FIXED[ptype], value))
        elif ptype == PT.Char:
            self.out.write(value.encode("utf-8", errors="surrogateescape"))
        elif ptype in (PT.Decimal, PT.String):
            self.lps(value)
        elif ptype == PT.Null:
            pass
        else:
            raise NrbfError(f"unknown primitive type {ptype}")

    def primitive_array(self, ptype: int, values: Any):
        if ptype == PT.Byte:
            self.out.write(bytes(values))
        elif ptype in _ARRAY_CODE:
            arr = values if isinstance(values, array) else array(_ARRAY_CODE[ptype], values)
            if _BIG_ENDIAN_HOST:
                arr = array(arr.typecode, arr)
                arr.byteswap()
            self.out.write(arr.tobytes())
        else:
            for v in values:
                self.primitive(ptype, v)

    def class_info(self, ci: ClassInfo):
        self.i32(ci.object_id)
        self.lps(ci.name)
        self.i32(len(ci.member_names))
        for n in ci.member_names:
            self.lps(n)

    def additional_info(self, btype: int, add: Any):
        if btype in (BT.Primitive, BT.PrimitiveArray):
            self.u8(add)
        elif btype == BT.SystemClass:
            self.lps(add)
        elif btype == BT.Class:
            self.lps(add[0])
            self.i32(add[1])

    def value(self, v: Any):
        if isinstance(v, Primitive):
            self.primitive(v.ptype, v.value)
        else:
            self.record(v)

    def record(self, rec: Record):
        for lib in rec.libs:
            self.u8(RT.BinaryLibrary)
            self.i32(lib.library_id)
            self.lps(lib.name)
        if isinstance(rec, Header):
            self.u8(RT.SerializedStreamHeader)
            for v in (rec.root_id, rec.header_id, rec.major, rec.minor):
                self.i32(v)
        elif isinstance(rec, BinaryLibrary):
            self.u8(RT.BinaryLibrary)
            self.i32(rec.library_id)
            self.lps(rec.name)
        elif isinstance(rec, ClassRecord):
            self.u8(rec.rtype)
            if rec.rtype == RT.ClassWithId:
                self.i32(rec.object_id)
                self.i32(rec.metadata_id)
            else:
                self.class_info(rec.class_info)
                if rec.member_types is not None:
                    for t in rec.member_types.binary_types:
                        self.u8(t)
                    for t, a in zip(rec.member_types.binary_types, rec.member_types.additional):
                        self.additional_info(t, a)
                if rec.rtype in (RT.ClassWithMembersAndTypes, RT.ClassWithMembers):
                    self.i32(rec.library_id)
            for v in rec.values:
                self.value(v)
        elif isinstance(rec, BinaryObjectString):
            self.u8(RT.BinaryObjectString)
            self.i32(rec.object_id)
            self.lps(rec.value)
        elif isinstance(rec, MemberPrimitiveTyped):
            self.u8(RT.MemberPrimitiveTyped)
            self.u8(rec.ptype)
            self.primitive(rec.ptype, rec.value)
        elif isinstance(rec, MemberReference):
            self.u8(RT.MemberReference)
            self.i32(rec.id_ref)
        elif isinstance(rec, ObjectNull):
            self.u8(RT.ObjectNull)
        elif isinstance(rec, ObjectNullMultiple):
            if rec.small:
                self.u8(RT.ObjectNullMultiple256)
                self.u8(rec.count)
            else:
                self.u8(RT.ObjectNullMultiple)
                self.i32(rec.count)
        elif isinstance(rec, MessageEnd):
            self.u8(RT.MessageEnd)
        elif isinstance(rec, ArraySinglePrimitive):
            self.u8(RT.ArraySinglePrimitive)
            self.i32(rec.object_id)
            self.i32(len(rec.values))
            self.u8(rec.ptype)
            self.primitive_array(rec.ptype, rec.values)
        elif isinstance(rec, ArraySingleObject):
            self.u8(RT.ArraySingleString if rec.string_array else RT.ArraySingleObject)
            self.i32(rec.object_id)
            self.i32(rec.length)
            for e in rec.elements:
                self.record(e)
        elif isinstance(rec, BinaryArray):
            self.u8(RT.BinaryArray)
            self.i32(rec.object_id)
            self.u8(rec.array_type)
            self.i32(rec.rank)
            for n in rec.lengths:
                self.i32(n)
            if rec.lower_bounds is not None:
                for n in rec.lower_bounds:
                    self.i32(n)
            self.u8(rec.btype)
            self.additional_info(rec.btype, rec.additional)
            if rec.btype == BT.Primitive:
                self.primitive_array(rec.additional, [e.value for e in rec.elements])
            else:
                for e in rec.elements:
                    self.record(e)
        else:
            raise NrbfError(f"can't write {type(rec).__name__}")


# --------------------------------------------------------------------------
# document
# --------------------------------------------------------------------------

@dataclass
class Document:
    records: list[Record]  # top level: Header, ..., MessageEnd
    trailing: bytes = b""  # anything after MessageEnd (kept verbatim)

    # -- io -----------------------------------------------------------------
    @classmethod
    def parse(cls, data: bytes) -> "Document":
        r = _Reader(data)
        first = r.record()
        if not isinstance(first, Header):
            raise NrbfError("not a BinaryFormatter stream (no SerializedStreamHeader)")
        if first.major != 1 or first.minor != 0:
            raise NrbfError(f"unexpected NRBF version {first.major}.{first.minor}")
        records: list[Record] = [first]
        while True:
            rec = r.record()
            records.append(rec)
            if isinstance(rec, MessageEnd):
                break
        return cls(records, bytes(r.buf[r.pos:]))

    @classmethod
    def load(cls, path) -> "Document":
        with open(path, "rb") as f:
            return cls.parse(f.read())

    def to_bytes(self) -> bytes:
        w = _Writer()
        for rec in self.records:
            w.record(rec)
        return w.out.getvalue() + self.trailing

    def save(self, path) -> None:
        with open(path, "wb") as f:
            f.write(self.to_bytes())

    # -- navigation -----------------------------------------------------------
    @property
    def header(self) -> Header:
        return self.records[0]  # type: ignore[return-value]

    def walk(self) -> Iterator[Record]:
        def rec_walk(rec):
            yield rec
            if isinstance(rec, ClassRecord):
                for v in rec.values:
                    if isinstance(v, Record):
                        yield from rec_walk(v)
            elif isinstance(rec, (ArraySingleObject, BinaryArray)):
                for e in rec.elements:
                    if isinstance(e, Record):
                        yield from rec_walk(e)
        for top in self.records:
            yield from rec_walk(top)

    def objects(self) -> dict[int, Record]:
        out = {}
        for rec in self.walk():
            oid = getattr(rec, "object_id", None)
            if oid is not None:
                out[oid] = rec
        return out

    def resolve(self, value: Any, objects: dict[int, Record] | None = None) -> Any:
        """Follow MemberReference records; returns the target record (or the value)."""
        if isinstance(value, MemberReference):
            objs = objects if objects is not None else self.objects()
            try:
                return objs[value.id_ref]
            except KeyError:
                raise NrbfError(f"dangling reference to object {value.id_ref}") from None
        return value

    def root(self) -> Record:
        return self.resolve(MemberReference(self.header.root_id))

    def libraries(self) -> dict[int, str]:
        libs = {}
        for rec in self.walk():
            for lib in rec.libs:
                libs[lib.library_id] = lib.name
        return libs

    def next_object_id(self) -> int:
        ids = [oid for oid in self.objects() if oid > 0]
        return (max(ids) if ids else 0) + 1

    def add_top_level(self, rec: Record) -> None:
        """Insert a record just before MessageEnd (where BinaryFormatter puts
        queued objects)."""
        assert isinstance(self.records[-1], MessageEnd)
        self.records.insert(len(self.records) - 1, rec)
