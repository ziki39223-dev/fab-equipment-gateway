"""SECS-II 消息模型，以及本项目用到的 S1F1/S1F13/S2F17/S3F17/S5F1/S6F11 报文构造与解析。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from app.secs.items import A, B, Item, L, U4

CEID_ALARM = 1001
CEID_STATE = 1002

# S5F1 ALCD：bit7=1 表示报警置位，低 7 位在仿真中编码严重级别（1=WARNING, 2=CRITICAL）
ALCD_ALARM_SET = 0x80
ALCD_SEVERITY_CODES = {"WARNING": 1, "CRITICAL": 2}
ALCD_SEVERITY_BY_CODE = {v: k for k, v in ALCD_SEVERITY_CODES.items()}


@dataclass
class SecsMessage:
    stream: int
    function: int
    body: Item | None = None
    w_bit: bool = False
    p_bit: bool = False
    device_id: int = 0
    system_bytes: int = 0


def _item_to_text(item: Item) -> str:
    if item.fmt == "A":
        return item.value
    if item.fmt == "B":
        return item.value.hex()
    if item.fmt == "BOOLEAN":
        return "true" if item.value else "false"
    if isinstance(item.value, list):
        return ",".join(str(v) for v in item.value)
    return str(item.value)


def _to_int(item: Item) -> int:
    if item.fmt == "BOOLEAN":
        return 0 if item.value else 1
    if item.fmt == "B":
        if not item.value:
            raise ValueError("二进制整数为空")
        return int.from_bytes(item.value, "big")
    if isinstance(item.value, int):
        return item.value
    raise ValueError(f"无法把 {item.fmt} 转为整数")


# ---------- S1F1 / S1F2 Are You There（应用层探活） ----------

def s1f1_body() -> Item:
    return L()


def s1f2_body(mdln: str, softrev: str) -> Item:
    return L(A(mdln), A(softrev))


def parse_s1f2(body: Item | None) -> tuple[str, str]:
    if body is None or body.fmt != "L" or len(body.value) < 2:
        raise ValueError("S1F2 报文格式错误")
    mdln_item, softrev_item = body.value[0], body.value[1]
    if mdln_item.fmt != "A" or softrev_item.fmt != "A":
        raise ValueError("S1F2 MDLN/SOFTREV 格式错误")
    return mdln_item.value, softrev_item.value


# ---------- S2F17 / S2F18 设备时间同步 ----------

def s2f17_body() -> Item:
    return L()


def s2f18_body(timestamp: str) -> Item:
    return A(timestamp)


def parse_s2f18(body: Item | None) -> str:
    if body is None or body.fmt != "A" or not body.value:
        raise ValueError("S2F18 报文格式错误")
    return body.value


# ---------- S5F1 / S5F2 标准报警上报 ----------

def s5f1_body(alcd: int, alid: int, altx: str) -> Item:
    return L(B(bytes([alcd & 0xFF])), U4(alid), A(altx))


def parse_s5f1(body: Item | None) -> dict[str, Any]:
    if body is None or body.fmt != "L" or len(body.value) < 3:
        raise ValueError("S5F1 报文格式错误")
    alcd = _to_int(body.value[0])
    alid = _to_int(body.value[1])
    altx_item = body.value[2]
    if altx_item.fmt != "A":
        raise ValueError("S5F1 ALTX 格式错误")
    return {
        "alcd": alcd,
        "alarm_set": bool(alcd & ALCD_ALARM_SET),
        "severity": ALCD_SEVERITY_BY_CODE.get(alcd & 0x7F, "WARNING"),
        "alid": alid,
        "altx": altx_item.value,
    }


def s5f2_body(ack: int = 0) -> Item:
    return B(bytes([ack & 0xFF]))


def parse_s5f2(body: Item | None) -> int:
    return parse_s6f12(body)


# ---------- S1F13 / S1F14 联机 ----------

def s1f13_body() -> Item:
    return L()


def s1f14_body(mdln: str, softrev: str, commack: int = 0) -> Item:
    return L(B(bytes([commack])), L(A(mdln), A(softrev)))


def parse_s1f14(body: Item | None) -> tuple[int, str, str]:
    if body is None or body.fmt != "L" or len(body.value) < 2:
        raise ValueError("S1F14 报文格式错误")
    commack = _to_int(body.value[0])
    mdln, softrev = "", ""
    info = body.value[1]
    if info.fmt == "L":
        if len(info.value) > 0 and info.value[0].fmt == "A":
            mdln = info.value[0].value
        if len(info.value) > 1 and info.value[1].fmt == "A":
            softrev = info.value[1].value
    return commack, mdln, softrev


# ---------- S6F11 / S6F12 事件与报警上报 ----------

def s6f11_body(event_id: str, ceid: int, reports: Iterable[Item] = ()) -> Item:
    return L(A(event_id), U4(ceid), L(*reports))


def parse_s6f11(body: Item | None) -> dict[str, Any]:
    if body is None or body.fmt != "L" or len(body.value) < 3:
        raise ValueError("S6F11 报文格式错误")
    data_id, ceid_item, reports_item = body.value[0], body.value[1], body.value[2]
    if data_id.fmt != "A":
        raise ValueError("S6F11 DATAID 格式错误")
    ceid = _to_int(ceid_item)
    reports: dict[str, str] = {}
    if reports_item.fmt == "L":
        children = reports_item.value
        if children and all(c.fmt == "L" for c in children):
            for pair in children:
                if len(pair.value) >= 2 and pair.value[0].fmt == "A":
                    reports[pair.value[0].value] = _item_to_text(pair.value[1])
        else:
            for i in range(0, len(children) - 1, 2):
                if children[i].fmt == "A":
                    reports[children[i].value] = _item_to_text(children[i + 1])
    return {"event_id": data_id.value, "ceid": ceid, "reports": reports}


def s6f12_body(ack: int = 0) -> Item:
    return B(bytes([ack]))


def parse_s6f12(body: Item | None) -> int:
    if body is None:
        return 1
    if body.fmt == "B" and body.value:
        return body.value[0]
    if body.fmt == "BOOLEAN":
        return 0 if body.value else 1
    if body.fmt in ("U1", "U2", "U4", "I1", "I2", "I4"):
        return int(body.value)
    return 1


# ---------- S3F17 / S3F18 Recipe 下发 ----------

def s3f17_body(data_id: str, ppid: str, params: dict[str, Any]) -> Item:
    pairs = [L(A(str(k)), A(str(v))) for k, v in params.items()]
    return L(A(data_id), A(ppid), L(*pairs))


def parse_s3f17(body: Item | None) -> dict[str, Any]:
    if body is None or body.fmt != "L" or len(body.value) < 3:
        raise ValueError("S3F17 报文格式错误")
    data_id_item, ppid_item, pparam = body.value[0], body.value[1], body.value[2]
    if data_id_item.fmt != "A" or ppid_item.fmt != "A" or not ppid_item.value:
        raise ValueError("S3F17 DATAID/PPID 格式错误")
    params: dict[str, str] = {}
    if pparam.fmt == "L":
        for entry in pparam.value:
            if entry.fmt == "L" and len(entry.value) >= 2 and entry.value[0].fmt == "A":
                params[entry.value[0].value] = _item_to_text(entry.value[1])
    return {"data_id": data_id_item.value, "ppid": ppid_item.value, "params": params}


def s3f18_body(ack: int = 0) -> Item:
    return B(bytes([ack]))


def parse_s3f18(body: Item | None) -> int:
    return parse_s6f12(body)
