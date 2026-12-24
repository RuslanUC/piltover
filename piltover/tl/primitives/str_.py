from __future__ import annotations

from io import BytesIO


class Bytes(bytes):
    @classmethod
    def read(cls, stream: BytesIO) -> bytes:
        count = stream.read(1)[0]
        padding = 1
        if count >= 254:
            count = int.from_bytes(stream.read(3), "little")
            padding = 4

        result = stream.read(count)
        padding += len(result)
        padding %= 4
        if padding:
            stream.read(4 - padding)

        return result

    @classmethod
    def write(cls, value: bytes) -> bytes:
        ln = len(value)
        header = b"\xfe" + ln.to_bytes(3, "little") if ln >= 0xFE else bytes([ln])

        if padding := -(ln + len(header)) % 4:
            return header + value + b"\x00" * padding
        return header + value


class String(str):
    @classmethod
    def read(cls, stream: BytesIO) -> str:
        return Bytes.read(stream).decode("utf8")

    @classmethod
    def write(cls, value: str) -> bytes:
        return Bytes.write(value.encode("utf8"))
