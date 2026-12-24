from __future__ import annotations

from io import BytesIO
from struct import Struct


class Int(int):
    BIT_SIZE = 32
    SIZE = BIT_SIZE // 8
    STRUCT_FMT_I = Struct("<i")
    STRUCT_FMT_U = Struct("<I")
    PACK_I = STRUCT_FMT_I.pack
    PACK_U = STRUCT_FMT_U.pack
    UNPACK_I = STRUCT_FMT_I.unpack
    UNPACK_U = STRUCT_FMT_U.unpack

    @classmethod
    def read_bytes(cls, data: bytes, signed: bool = True) -> int:
        if signed:
            return cls.UNPACK_I(data)[0]
        return cls.UNPACK_U(data)[0]

    @classmethod
    def read(cls, stream: BytesIO, signed: bool = True) -> int:
        if signed:
            return cls.UNPACK_I(stream.read(cls.SIZE))[0]
        return cls.UNPACK_U(stream.read(cls.SIZE))[0]

    @classmethod
    def write(cls, value: int, signed: bool = True) -> bytes:
        if signed:
            return cls.PACK_I(value)
        return cls.PACK_U(value)


class Long(Int):
    BIT_SIZE = 64
    SIZE = BIT_SIZE // 8
    STRUCT_FMT_I = Struct("<q")
    STRUCT_FMT_U = Struct("<Q")
    PACK_I = STRUCT_FMT_I.pack
    PACK_U = STRUCT_FMT_U.pack
    UNPACK_I = STRUCT_FMT_I.unpack
    UNPACK_U = STRUCT_FMT_U.unpack


class BigInt(Int):
    BIT_SIZE = 0
    SIZE = 0
    STRUCT_FMT_I = STRUCT_FMT_U = None

    @classmethod
    def read_bytes(cls, data: bytes, signed: bool = True) -> int:
        return int.from_bytes(data[:cls.SIZE], "little", signed=signed)

    @classmethod
    def read(cls, stream: BytesIO, signed: bool = True) -> int:
        return cls.read_bytes(stream.read(cls.SIZE), signed)

    @classmethod
    def write(cls, value: int, signed: bool = True) -> bytes:
        return value.to_bytes(cls.SIZE, "little", signed=signed)


class Int128(BigInt):
    BIT_SIZE = 128
    SIZE = BIT_SIZE // 8
    STRUCT_FMT_I = STRUCT_FMT_U = None


class Int256(BigInt):
    BIT_SIZE = 256
    SIZE = BIT_SIZE // 8
    STRUCT_FMT_I = STRUCT_FMT_U = None
