"""SECS-II 数据项编解码（SEMI E5 的 6 位格式码 + 1~3 字节长度 + 数据体）。"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, List, Tuple

FORMAT_CODES = {
    "L": 0o00,
    "B": 0o10,
    "BOOLEAN": 0o11,
    "A": 0o20,
    "I8": 0o30,
    "I1": 0o31,
    "I2": 0o32,
    "I4": 0o34,
    "F8": 0o40,
    "F4": 0o44,
    "U8": 0o50,
    "U1": 0o51,
    "U2": 0o52,
    "U4": 0o54,
}
CODE_TO_FORMAT = {code: fmt for fmt, code in FORMAT_CODES.items()}

_SCALAR_STRUCT = {
    "U1": (">B", 1),
    "U2": (">H", 2),
    "U4": (">I", 4),
    "U8": (">Q", 8),
    "I1": (">b", 1),
    "I2": (">h", 2),
    "I4": (">i", 4),
    "I8": (">q", 8),
    "F4": (">f", 4),
    "F8": (">d", 8),
}


@dataclass
class Item:
    fmt: str
    value: Any

    def encode(self) -> bytes:
        fmt_code = FORMAT_CODES[self.fmt]
        if self.fmt == "L":
            body = b"".join(child.encode() for child in self.value)
        elif self.fmt == "A":
            body = self.value.encode("ascii", errors="replace")
        elif self.fmt == "B":
            body = bytes(self.value)
        elif self.fmt == "BOOLEAN":
            values = self.value if isinstance(self.value, (list, tuple)) else [self.value]
            body = bytes(1 if v else 0 for v in values)
        elif self.fmt in _SCALAR_STRUCT:
            fmt_char, _ = _SCALAR_STRUCT[self.fmt]
            values = self.value if isinstance(self.value, (list, tuple)) else [self.value]
            body = b"".join(struct.pack(fmt_char, v) for v in values)
        else:
            raise ValueError(f"不支持的 SECS-II 格式: {self.fmt}")
        if len(body) <= 0xFF:
            nlen = 1
        elif len(body) <= 0xFFFF:
            nlen = 2
        else:
            nlen = 3
        return bytes([(fmt_code << 2) | nlen]) + len(body).to_bytes(nlen, "big") + body

    @classmethod
    def decode(cls, data: bytes, offset: int = 0) -> Tuple["Item", int]:
        if offset >= len(data):
            raise ValueError("SECS-II 数据为空或不完整")
        first = data[offset]
        fmt_code = first >> 2
        nlen = first & 0x03
        if fmt_code not in CODE_TO_FORMAT or nlen == 0:
            raise ValueError(f"非法 SECS-II 项头字节: 0x{first:02X}")
        pos = offset + 1
        if pos + nlen > len(data):
            raise ValueError("SECS-II 长度字段越界")
        length = int.from_bytes(data[pos : pos + nlen], "big")
        pos += nlen
        end = pos + length
        if end > len(data):
            raise ValueError("SECS-II 数据体越界")

        fmt = CODE_TO_FORMAT[fmt_code]
        if fmt == "L":
            children: List[Item] = []
            cursor = pos
            while cursor < end:
                child, cursor = cls.decode(data, cursor)
                children.append(child)
            if cursor != end:
                raise ValueError("SECS-II List 子项长度不一致")
            return cls("L", children), end

        body = data[pos:end]
        if fmt == "A":
            return cls("A", body.decode("ascii", errors="replace")), end
        if fmt == "B":
            return cls("B", body), end
        if fmt == "BOOLEAN":
            if len(body) == 1:
                return cls("BOOLEAN", bool(body[0])), end
            return cls("BOOLEAN", [bool(b) for b in body]), end
        fmt_char, size = _SCALAR_STRUCT[fmt]
        if length % size != 0:
            raise ValueError(f"{fmt} 长度 {length} 不是 {size} 的整数倍")
        count = length // size
        values = [
            struct.unpack(fmt_char, body[i * size : (i + 1) * size])[0] for i in range(count)
        ]
        return cls(fmt, values[0] if count == 1 else values), end


def L(*items: Item) -> Item:
    return Item("L", list(items))


def A(value: str) -> Item:
    return Item("A", value)


def B(value: bytes | bytearray) -> Item:
    return Item("B", bytes(value))


def BOOL(value: bool) -> Item:
    return Item("BOOLEAN", value)


def U1(value: int) -> Item:
    return Item("U1", value)


def U2(value: int) -> Item:
    return Item("U2", value)


def U4(value: int) -> Item:
    return Item("U4", value)


def I4(value: int) -> Item:
    return Item("I4", value)
