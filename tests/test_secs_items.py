"""SECS-II Item 编解码测试。"""

import pytest

from app.secs.items import A, B, BOOL, I4, Item, L, U1, U2, U4


def test_encode_ascii_and_decode_roundtrip():
    item = A("HELLO")
    encoded = item.encode()
    # 格式码 0o20=ASCII，1 字节长度
    assert encoded == bytes([(0o20 << 2) | 1, 5]) + b"HELLO"
    decoded, offset = Item.decode(encoded)
    assert offset == len(encoded)
    assert decoded == item


def test_encode_u4_and_list_roundtrip():
    item = L(A("RCP-ETCH-001"), U4(1001), B(b"\x00"), BOOL(True), I4(-5), U1(7), U2(300))
    encoded = item.encode()
    decoded, offset = Item.decode(encoded)
    assert offset == len(encoded)
    assert decoded == item


def test_empty_list_encoding():
    assert L().encode() == b"\x01\x00"
    decoded, _ = Item.decode(b"\x01\x00")
    assert decoded == L()


def test_long_ascii_uses_two_length_bytes():
    item = A("x" * 300)
    encoded = item.encode()
    assert encoded[0] == (0o20 << 2) | 2
    decoded, offset = Item.decode(encoded)
    assert offset == len(encoded)
    assert decoded.value == "x" * 300


def test_decode_nested_with_offset():
    stream = A("prefix").encode() + L(U1(1), L(A("inner"))).encode()
    offset = len(A("prefix").encode())
    decoded, end = Item.decode(stream, offset)
    assert end == len(stream)
    assert decoded == L(U1(1), L(A("inner")))


def test_decode_invalid_header_rejected():
    with pytest.raises(ValueError):
        Item.decode(b"\x00\x00")  # nlen == 0 非法
    with pytest.raises(ValueError):
        Item.decode(b"")
    with pytest.raises(ValueError):
        Item.decode(bytes([(0o20 << 2) | 1, 5]) + b"AB")  # 长度越界
