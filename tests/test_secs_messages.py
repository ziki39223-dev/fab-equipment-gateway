"""SECS 消息构造与解析测试。"""

import pytest

from app.secs.items import A, Item, L, U4
from app.secs.messages import (
    CEID_ALARM,
    s1f14_body,
    s3f17_body,
    s3f18_body,
    s6f11_body,
    s6f12_body,
    parse_s1f14,
    parse_s3f17,
    parse_s3f18,
    parse_s6f11,
    parse_s6f12,
)


def _roundtrip(item: Item) -> Item:
    decoded, offset = Item.decode(item.encode())
    assert offset == len(item.encode())
    return decoded


def test_s1f14_roundtrip():
    body = s1f14_body("VIRTUAL-ETCH-01", "SIM-1.0", commack=0)
    commack, mdln, softrev = parse_s1f14(_roundtrip(body))
    assert commack == 0
    assert mdln == "VIRTUAL-ETCH-01"
    assert softrev == "SIM-1.0"


def test_s6f11_alarm_report_roundtrip():
    body = s6f11_body(
        "EVT-000001",
        CEID_ALARM,
        [A("ALARM_ID"), A("ALM-0001"), A("CODE"), A("TEMP_OVERTEMP")],
    )
    parsed = parse_s6f11(_roundtrip(body))
    assert parsed["event_id"] == "EVT-000001"
    assert parsed["ceid"] == CEID_ALARM
    assert parsed["reports"] == {"ALARM_ID": "ALM-0001", "CODE": "TEMP_OVERTEMP"}


def test_s6f11_list_of_pairs_format_supported():
    body = L(
        A("EVT-000002"),
        U4(1002),
        L(L(A("STATE"), A("RUN")), L(A("PREV"), A("IDLE"))),
    )
    parsed = parse_s6f11(_roundtrip(body))
    assert parsed["reports"] == {"STATE": "RUN", "PREV": "IDLE"}


def test_s3f17_recipe_roundtrip():
    body = s3f17_body("RCP-0001", "RCP-ETCH-001", {"time": "60", "temp": "350"})
    parsed = parse_s3f17(_roundtrip(body))
    assert parsed == {
        "data_id": "RCP-0001",
        "ppid": "RCP-ETCH-001",
        "params": {"time": "60", "temp": "350"},
    }


def test_ack_bodies():
    assert parse_s3f18(_roundtrip(s3f18_body(0))) == 0
    assert parse_s6f12(_roundtrip(s6f12_body(0))) == 0
    assert parse_s6f12(_roundtrip(s6f12_body(4))) == 4


def test_malformed_s6f11_rejected():
    with pytest.raises(ValueError):
        parse_s6f11(None)
    with pytest.raises(ValueError):
        parse_s6f11(L(A("only-one")))
