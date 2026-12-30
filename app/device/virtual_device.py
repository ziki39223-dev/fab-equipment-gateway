"""虚拟晶圆设备（HSMS 被动端）：S1F13 联机、S6F11 事件/报警上报、S3F17 Recipe 下发。

设备行为全部为软件仿真；断线期间的事件进入 outbox，重新联机后按序补传（S6F11）。
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional

from app.hsms.connection import HsmsLink
from app.secs.items import A, Item
from app.secs.messages import (
    ALCD_ALARM_SET,
    ALCD_SEVERITY_CODES,
    CEID_ALARM,
    CEID_STATE,
    SecsMessage,
    parse_s3f17,
    parse_s6f12,
    s1f14_body,
    s1f2_body,
    s2f18_body,
    s3f18_body,
    s5f1_body,
    s6f11_body,
)

logger = logging.getLogger(__name__)


class DeviceState(str, Enum):
    RUN = "RUN"
    IDLE = "IDLE"
    DOWN = "DOWN"
    PM = "PM"


ALARM_CATALOG = [
    ("TEMP_OVERTEMP", "腔体温度超上限", "CRITICAL"),
    ("PRESSURE_LOW", "腔体真空度不足", "WARNING"),
    ("RF_POWER_DEV", "RF 功率偏差超阈值", "WARNING"),
    ("GAS_FLOW_FAULT", "工艺气体流量异常", "CRITICAL"),
]


class VirtualDevice:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        device_id: int = 1,
        mdln: str = "VIRTUAL-ETCH-01",
        softrev: str = "SIM-1.0",
        event_interval: float = 3.0,
        seed: int = 42,
    ) -> None:
        self.host = host
        self.port = port
        self.actual_port = 0
        self.device_id = device_id
        self.mdln = mdln
        self.softrev = softrev
        self.event_interval = event_interval
        self.clock_offset_seconds = 0.0
        self.state = DeviceState.IDLE
        self.recipes: dict[str, dict[str, Any]] = {}
        self._links: list[HsmsLink] = []
        self._established_links: list[HsmsLink] = []
        # outbox 条目：(stream, function, body)，支持 S6F11 事件与 S5F1 报警双通道补传
        self._outbox: "OrderedDict[str, tuple[int, int, Item]]" = OrderedDict()
        self._outbox_wakeup = asyncio.Event()
        self._event_seq = 0
        self._alarm_seq = 0
        self._sender_task: Optional[asyncio.Task] = None
        self._sim_task: Optional[asyncio.Task] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._rng = random.Random(seed)

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self.actual_port = sockets[0].getsockname()[1]
            if self.port == 0:
                self.port = self.actual_port
        if (
            self.event_interval
            and self.event_interval > 0
            and (self._sim_task is None or self._sim_task.done())
        ):
            self._sim_task = asyncio.create_task(self._simulate(), name="virtual-device-sim")
        return self.actual_port

    async def pause_listening(self) -> None:
        """停止接受新连接（模拟链路中断，期间事件留在 outbox 等待补传）。

        注意：不调用 wait_closed()，Python 3.12+ 它会等待已有连接全部关闭。
        """
        if self._server is not None:
            self._server.close()
            self._server = None

    @property
    def outbox_size(self) -> int:
        return len(self._outbox)

    async def resume_listening(self) -> int:
        return await self.start()

    async def stop(self) -> None:
        if self._sim_task is not None:
            self._sim_task.cancel()
            try:
                await self._sim_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sim_task = None
        if self._sender_task is not None:
            self._sender_task.cancel()
            try:
                await self._sender_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sender_task = None
        for link in list(self._links):
            await link.close()
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    # ---------- 连接处理 ----------

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        link = HsmsLink(
            reader,
            writer,
            session_id=self.device_id,
            on_data=self._on_message,
            on_close=self._on_link_closed,
        )
        self._links.append(link)
        link.start()

    def _on_link_closed(self, link: HsmsLink) -> None:
        if link in self._links:
            self._links.remove(link)
        if link in self._established_links:
            self._established_links.remove(link)

    async def _on_message(self, link: HsmsLink, msg: SecsMessage) -> None:
        try:
            if msg.stream == 1 and msg.function == 13:
                # S1F13 建链请求 -> S1F14 应答，并联机同步当前状态事件
                await link.reply(msg, 14, s1f14_body(self.mdln, self.softrev, commack=0))
                link.established = True
                if link not in self._established_links:
                    self._established_links.append(link)
                self._emit_state(prev=None)
                self._ensure_sender()
            elif msg.stream == 1 and msg.function == 1:
                # S1F1 Are You There -> S1F2（MDLN/SOFTREV）
                await link.reply(msg, 2, s1f2_body(self.mdln, self.softrev))
            elif msg.stream == 2 and msg.function == 17:
                # S2F17 时间请求 -> S2F18（设备时间 = 主机 UTC + 仿真时钟偏差）
                device_now = datetime.now(timezone.utc) + timedelta(
                    seconds=self.clock_offset_seconds
                )
                await link.reply(msg, 18, s2f18_body(device_now.isoformat(timespec="seconds")))
            elif msg.stream == 3 and msg.function == 17:
                data = parse_s3f17(msg.body)
                self.recipes[data["ppid"]] = {
                    "data_id": data["data_id"],
                    "params": data["params"],
                }
                await link.reply(msg, 18, s3f18_body(0))
            else:
                if msg.w_bit:
                    await link.reply(msg, 0, None)
        except Exception:
            logger.exception("虚拟设备处理 S%dF%d 失败", msg.stream, msg.function)
            if msg.w_bit and not link.closed:
                try:
                    await link.reply(msg, 0, None)
                except Exception:
                    pass

    async def disconnect_clients(self) -> int:
        links = [link for link in self._links if not link.closed]
        for link in links:
            await link.close()
        return len(links)

    # ---------- 事件生成与补传 ----------

    def _ensure_sender(self) -> None:
        if self._sender_task is None or self._sender_task.done():
            self._sender_task = asyncio.create_task(self._drain_outbox(), name="device-outbox")

    def _next_event_id(self) -> str:
        self._event_seq += 1
        return f"EVT-{self._event_seq:06d}"

    def _emit(self, ceid: int, items: list[Item]) -> str:
        event_id = self._next_event_id()
        self._outbox[event_id] = (6, 11, s6f11_body(event_id, ceid, items))
        self._outbox_wakeup.set()
        self._ensure_sender()
        return event_id

    def _emit_s5f1(self, alarm_id: str, alcd: int, alid: int, altx: str) -> str:
        event_id = self._next_event_id()
        self._outbox[event_id] = (5, 1, s5f1_body(alcd, alid, altx))
        self._outbox_wakeup.set()
        self._ensure_sender()
        return event_id

    async def _drain_outbox(self) -> None:
        try:
            while True:
                link = next(
                    (l for l in self._established_links if not l.closed and l.established),
                    None,
                )
                if link is None:
                    return
                if not self._outbox:
                    self._outbox_wakeup.clear()
                    try:
                        await asyncio.wait_for(self._outbox_wakeup.wait(), timeout=0.2)
                    except asyncio.TimeoutError:
                        pass
                    continue
                event_id, (stream, function, body) = next(iter(self._outbox.items()))
                try:
                    reply = await link.request(stream, function, body, timeout=5.0)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # 断线/超时：保留 outbox，等待重连后补传
                    await asyncio.sleep(0.05)
                    continue
                # S6F11 -> S6F12，S5F1 -> S5F2，ACK 体均为单字节 B
                ack = parse_s6f12(reply.body)
                if ack == 0:
                    self._outbox.pop(event_id, None)
                else:
                    return
        finally:
            self._sender_task = None

    def raise_alarm(
        self,
        code: Optional[str] = None,
        description: Optional[str] = None,
        severity: Optional[str] = None,
        channel: str = "s6f11",
    ) -> str:
        if code is None:
            code, default_desc, default_sev = self._rng.choice(ALARM_CATALOG)
            description = description or default_desc
            severity = severity or default_sev
        else:
            entry = next((c for c in ALARM_CATALOG if c[0] == code), None)
            description = description or (entry[1] if entry else "设备报警")
            severity = severity or (entry[2] if entry else "WARNING")
        self._alarm_seq += 1
        alarm_id = f"ALM-{self._alarm_seq:04d}"
        if channel == "s5f1":
            # 标准报警上报：ALCD = 0x80 | 严重级别码，ALTX = "CODE | DESCRIPTION"
            alcd = ALCD_ALARM_SET | ALCD_SEVERITY_CODES.get(severity, 1)
            return self._emit_s5f1(alarm_id, alcd, self._alarm_seq, f"{code} | {description}")
        if channel != "s6f11":
            raise ValueError(f"不支持的报警通道：{channel}")
        items = [
            A("ALARM_ID"),
            A(alarm_id),
            A("CODE"),
            A(code),
            A("DESCRIPTION"),
            A(description),
            A("SEVERITY"),
            A(severity),
        ]
        return self._emit(CEID_ALARM, items)

    def set_state(self, state: str | DeviceState) -> str:
        new_state = DeviceState(state)
        if new_state == self.state:
            return ""
        prev = self.state
        self.state = new_state
        return self._emit_state(prev=prev)

    def _emit_state(self, prev: Optional[DeviceState]) -> str:
        items = [
            A("STATE"),
            A(self.state.value),
            A("PREV"),
            A(prev.value if prev is not None else "UNKNOWN"),
        ]
        return self._emit(CEID_STATE, items)

    async def _simulate(self) -> None:
        cycle = [
            DeviceState.RUN,
            DeviceState.IDLE,
            DeviceState.RUN,
            DeviceState.PM,
            DeviceState.RUN,
            DeviceState.DOWN,
        ]
        idx = 0
        try:
            while True:
                await asyncio.sleep(self.event_interval)
                idx = (idx + 1) % len(cycle)
                self.set_state(cycle[idx])
                if self._rng.random() < 0.35:
                    self.raise_alarm()
        except asyncio.CancelledError:
            raise
