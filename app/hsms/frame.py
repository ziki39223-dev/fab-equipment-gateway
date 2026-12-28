"""HSMS 帧编解码（SEMI E37）：4 字节长度 + 10 字节头 + 数据体。"""

from __future__ import annotations

import struct
from dataclasses import dataclass

STYPE_DATA = 0
STYPE_SELECT_REQ = 1
STYPE_SELECT_RSP = 2
STYPE_DESELECT_REQ = 3
STYPE_DESELECT_RSP = 4
STYPE_LINKTEST_REQ = 5
STYPE_LINKTEST_RSP = 6
STYPE_REJECT_REQ = 7
STYPE_SEPARATE_REQ = 9

MAX_FRAME_LENGTH = 1024 * 1024


@dataclass
class HsmsHeader:
    session_id: int = 0
    stream: int = 0
    function: int = 0
    p_bit: bool = False
    w_bit: bool = False
    stype: int = STYPE_DATA
    system_bytes: int = 0

    def encode(self) -> bytes:
        return struct.pack(
            ">HBBBBI",
            self.session_id & 0xFFFF,
            (self.stream & 0x7F) | (0x80 if self.w_bit else 0),
            self.function & 0xFF,
            0x80 if self.p_bit else 0,
            self.stype & 0xFF,
            self.system_bytes & 0xFFFFFFFF,
        )

    @classmethod
    def decode(cls, data: bytes) -> "HsmsHeader":
        if len(data) != 10:
            raise ValueError("HSMS 头必须为 10 字节")
        session_id, stream_w, function, p_byte, stype, system_bytes = struct.unpack(
            ">HBBBBI", data
        )
        return cls(
            session_id=session_id,
            stream=stream_w & 0x7F,
            function=function,
            p_bit=bool(p_byte & 0x80),
            w_bit=bool(stream_w & 0x80),
            stype=stype,
            system_bytes=system_bytes,
        )


@dataclass
class HsmsFrame:
    header: HsmsHeader
    body: bytes = b""

    def encode(self) -> bytes:
        payload = self.header.encode() + self.body
        return struct.pack(">I", len(payload)) + payload

    @classmethod
    def decode(cls, payload: bytes) -> "HsmsFrame":
        """payload 为去掉 4 字节长度前缀后的 10 字节头 + 数据体。"""
        if len(payload) < 10:
            raise ValueError("HSMS 帧长度不足 10 字节")
        return cls(header=HsmsHeader.decode(payload[:10]), body=payload[10:])
