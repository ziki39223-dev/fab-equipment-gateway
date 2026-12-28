"""HSMS 帧编解码测试。"""

import pytest

from app.hsms.frame import (
    STYPE_DATA,
    STYPE_SELECT_REQ,
    STYPE_SELECT_RSP,
    HsmsFrame,
    HsmsHeader,
)


def test_header_encode_layout():
    header = HsmsHeader(
        session_id=1,
        stream=1,
        function=13,
        p_bit=True,
        w_bit=True,
        stype=STYPE_DATA,
        system_bytes=0x12345678,
    )
    assert header.encode() == bytes.fromhex("0001 81 0D 80 00 12345678")
    assert HsmsHeader.decode(header.encode()) == header


def test_frame_encode_decode_roundtrip():
    frame = HsmsFrame(
        HsmsHeader(session_id=1, stream=6, function=11, p_bit=True, w_bit=True, system_bytes=42),
        body=b"\x01\x02\xab\xcd",
    )
    raw = frame.encode()
    length = int.from_bytes(raw[:4], "big")
    assert length == 10 + 4
    assert raw[4:] == frame.header.encode() + frame.body
    decoded = HsmsFrame.decode(raw[4:])
    assert decoded == frame


def test_select_frame():
    frame = HsmsFrame(
        HsmsHeader(session_id=0xFFFF, stype=STYPE_SELECT_REQ, system_bytes=7)
    )
    raw = frame.encode()
    assert len(raw) == 4 + 10
    decoded = HsmsFrame.decode(raw[4:])
    assert decoded.header.stype == STYPE_SELECT_REQ
    assert decoded.header.session_id == 0xFFFF
    assert decoded.body == b""


def test_decode_short_payload_rejected():
    with pytest.raises(ValueError):
        HsmsFrame.decode(b"\x00" * 9)
    with pytest.raises(ValueError):
        HsmsHeader.decode(b"\x00" * 9)


def test_select_rsp_status_byte():
    header = HsmsHeader(session_id=0xFFFF, stype=STYPE_SELECT_RSP, function=0, system_bytes=7)
    decoded = HsmsHeader.decode(header.encode())
    assert decoded.stype == STYPE_SELECT_RSP
    assert decoded.function == 0
