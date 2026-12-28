"""网关主机侧（HSMS Active）：Select + S1F13 联机、断线重连、S6F11 采集、S3F17 下发。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from app.hsms.connection import HsmsLink
from app.secs.items import B
from app.secs.messages import (
    CEID_ALARM,
    CEID_STATE,
    SecsMessage,
    parse_s1f14,
    parse_s3f18,
    parse_s6f11,
    s1f13_body,
    s3f17_body,
    s6f12_body,
)
from app.store.store import Store, utc_now

logger = logging.getLogger(__name__)

Broadcaster = Callable[[dict[str, Any]], Awaitable[None]]


class GatewayService:
    def __init__(
        self,
        store: Store,
        broadcast: Broadcaster,
        *,
        host: str = "127.0.0.1",
        port: int = 5000,
        device_id: int = 1,
        reconnect_delay: float = 0.5,
        max_reconnect_delay: float = 5.0,
        request_timeout: float = 5.0,
    ) -> None:
        self.store = store
        self.broadcast = broadcast
        self.host = host
        self.port = port
        self.device_id = device_id
        self.connected = False
        self._reconnect_delay = reconnect_delay
        self._max_reconnect_delay = max_reconnect_delay
        self._request_timeout = request_timeout
        self._link: Optional[HsmsLink] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._data_id_seq = 0

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._run_forever(), name="gateway-collector")

    async def stop(self) -> None:
        self._stop.set()
        link = self._link
        if link is not None:
            await link.close()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _run_forever(self) -> None:
        delay = self._reconnect_delay
        attempt = 0
        while not self._stop.is_set():
            attempt += 1
            link: Optional[HsmsLink] = None
            try:
                link = await self._connect_and_handshake()
                self._link = link
                self.connected = True
                delay = self._reconnect_delay
                await self._mark_online()
                await link.wait_closed()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("设备连接失败（第 %d 次）：%s", attempt, exc)
            finally:
                if link is not None:
                    await link.close()
                self._link = None
                if self.connected:
                    self.connected = False
                    try:
                        await self._mark_offline()
                    except Exception:
                        logger.exception("标记离线状态失败")
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self._max_reconnect_delay)

    async def _connect_and_handshake(self) -> HsmsLink:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        link = HsmsLink(reader, writer, session_id=self.device_id, on_data=self._on_data)
        link.start()
        try:
            await link.select(timeout=self._request_timeout)
            reply = await link.request(1, 13, s1f13_body(), timeout=self._request_timeout)
            commack, mdln, softrev = parse_s1f14(reply.body)
            if commack != 0:
                raise ConnectionError(f"S1F13 联机被拒绝，COMMACK={commack}")
            await self.store.set_state("device_model", mdln)
            await self.store.set_state("software_rev", softrev)
            await self.store.set_state("last_handshake", utc_now())
        except Exception:
            await link.close()
            raise
        return link

    async def _mark_online(self) -> None:
        await self.store.set_state("connection", "ONLINE")
        await self.store.add_event(
            f"CONN-{utc_now()}", "connection", 0, {"status": "ONLINE"}
        )
        await self.broadcast(
            {"type": "connection", "data": {"status": "ONLINE", "at": utc_now()}}
        )

    async def _mark_offline(self) -> None:
        await self.store.set_state("connection", "OFFLINE")
        await self.broadcast(
            {"type": "connection", "data": {"status": "OFFLINE", "at": utc_now()}}
        )

    async def _on_data(self, link: HsmsLink, msg: SecsMessage) -> None:
        if msg.stream == 6 and msg.function == 11:
            await self._handle_event_report(link, msg)
        elif msg.w_bit and not link.closed:
            await link.reply(msg, 0, None)

    async def _handle_event_report(self, link: HsmsLink, msg: SecsMessage) -> None:
        report = parse_s6f11(msg.body)
        event_id = report["event_id"]
        ceid = report["ceid"]
        fields = report["reports"]
        if ceid == CEID_ALARM:
            category = "alarm"
        elif ceid == CEID_STATE:
            category = "state"
        else:
            category = "event"
        is_new = await self.store.add_event(event_id, category, ceid, fields)
        # 先回 S6F12，让设备侧把事件移出 outbox
        if msg.w_bit and not link.closed:
            await link.reply(msg, 12, s6f12_body(0))
        if not is_new:
            return
        if category == "alarm":
            alarm_id = fields.get("ALARM_ID", event_id)
            created = await self.store.upsert_alarm(
                alarm_id,
                fields.get("CODE", "UNKNOWN"),
                fields.get("DESCRIPTION", ""),
                fields.get("SEVERITY", "WARNING"),
            )
            alarm = await self.store.get_alarm(alarm_id)
            await self.broadcast({"type": "alarm", "data": alarm, "created": created})
        elif category == "state":
            state = fields.get("STATE", "UNKNOWN")
            await self.store.set_state("device_state", state)
            await self.broadcast(
                {"type": "device_state", "data": {"state": state, "prev": fields.get("PREV")}}
            )
        await self.broadcast(
            {
                "type": "event",
                "data": {
                    "event_id": event_id,
                    "category": category,
                    "ceid": ceid,
                    "fields": fields,
                },
            }
        )

    async def download_recipe(self, recipe_id: str, params: dict[str, Any]) -> dict[str, Any]:
        link = self._link
        if link is None or not self.connected or link.closed:
            raise ConnectionError("设备未联机，无法下发 Recipe")
        self._data_id_seq += 1
        data_id = f"RCP-{self._data_id_seq:04d}"
        reply = await link.request(
            3, 17, s3f17_body(data_id, recipe_id, params), timeout=self._request_timeout
        )
        ack = parse_s3f18(reply.body)
        status = "ACCEPTED" if ack == 0 else "REJECTED"
        recipe = await self.store.save_recipe(recipe_id, params, ack, status)
        await self.broadcast({"type": "recipe", "data": recipe})
        return recipe
