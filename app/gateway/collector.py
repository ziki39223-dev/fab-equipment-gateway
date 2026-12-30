"""网关主机侧（HSMS Active）：Select + S1F13 联机、断线重连、S6F11/S5F1 采集、S3F17 下发、Linktest 保活。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from app.hsms.connection import HsmsLink
from app.secs.messages import (
    CEID_ALARM,
    CEID_STATE,
    SecsMessage,
    parse_s1f14,
    parse_s1f2,
    parse_s2f18,
    parse_s3f18,
    parse_s5f1,
    parse_s6f11,
    s1f13_body,
    s1f1_body,
    s2f17_body,
    s3f17_body,
    s5f2_body,
    s6f12_body,
)
from app.store.store import Store, utc_now

logger = logging.getLogger(__name__)

Broadcaster = Callable[[dict[str, Any]], Awaitable[None]]

EMPTY_LINK_STATS = {"tx_frames": 0, "rx_frames": 0, "tx_data": 0, "rx_data": 0, "timeouts": 0}


def _parse_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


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
        linktest_interval: float = 15.0,
        heartbeat_interval: float = 30.0,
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
        self._linktest_interval = linktest_interval
        self._heartbeat_interval = heartbeat_interval
        self._link: Optional[HsmsLink] = None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self._data_id_seq = 0

        # 链路与业务指标（进程内累计）
        self._ever_connected = False
        self._connection_attempts = 0
        self._reconnect_count = 0
        self._linktest_count = 0
        self._linktest_failures = 0
        self._heartbeat_count = 0
        self._heartbeat_failures = 0
        self._backfill_duplicates = 0
        self._events_ingested = 0
        self._alarms_created = 0
        self._last_error: Optional[str] = None
        self._last_ping_at: Optional[str] = None
        self._last_ping_latency_ms: Optional[float] = None
        self._stats_total: dict[str, int] = dict(EMPTY_LINK_STATS)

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
        while not self._stop.is_set():
            self._connection_attempts += 1
            link: Optional[HsmsLink] = None
            keepalive_tasks: list[asyncio.Task] = []
            try:
                link = await self._connect_and_handshake()
                self._link = link
                self.connected = True
                if self._ever_connected:
                    self._reconnect_count += 1
                self._ever_connected = True
                delay = self._reconnect_delay
                await self._mark_online()
                keepalive_tasks = self._start_keepalive(link)
                await link.wait_closed()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"连接/联机失败：{exc}"
                logger.warning("设备连接失败（第 %d 次）：%s", self._connection_attempts, exc)
            finally:
                for task in keepalive_tasks:
                    task.cancel()
                for task in keepalive_tasks:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                if link is not None:
                    await link.close()
                    self._collect_link_stats(link)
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

    # ---------- 保活与链路统计 ----------

    def _collect_link_stats(self, link: HsmsLink) -> None:
        for key, value in link.stats.items():
            self._stats_total[key] = self._stats_total.get(key, 0) + value

    def _start_keepalive(self, link: HsmsLink) -> list[asyncio.Task]:
        tasks: list[asyncio.Task] = []
        if self._linktest_interval > 0:
            tasks.append(asyncio.create_task(self._linktest_loop(link), name="gateway-linktest"))
        if self._heartbeat_interval > 0:
            tasks.append(asyncio.create_task(self._heartbeat_loop(link), name="gateway-heartbeat"))
        return tasks

    async def _linktest_loop(self, link: HsmsLink) -> None:
        """HSMS 链路层保活：周期发送 Linktest.req；失败即判定链路异常并触发重连。"""
        while not self._stop.is_set() and not link.closed:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._linktest_interval)
                return
            except asyncio.TimeoutError:
                pass
            if link.closed or not self.connected:
                return
            self._linktest_count += 1
            try:
                await link.linktest(timeout=self._request_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._linktest_failures += 1
                self._last_error = f"Linktest 失败：{exc}"
                logger.warning("HSMS Linktest 失败，关闭链路触发重连：%s", exc)
                await link.close()
                return

    async def _heartbeat_loop(self, link: HsmsLink) -> None:
        """应用层心跳：周期 S1F1 探活 + S2F17 设备时钟同步（失败只记录，不断链）。"""
        while not self._stop.is_set() and not link.closed:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._heartbeat_interval)
                return
            except asyncio.TimeoutError:
                pass
            if link.closed or not self.connected:
                return
            try:
                await self.ping()
                await self.sync_time()
                self._heartbeat_count += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._heartbeat_failures += 1
                self._last_error = f"心跳探活/时间同步失败：{exc}"
                logger.warning("心跳探活/时间同步失败：%s", exc)

    def _require_link(self) -> HsmsLink:
        link = self._link
        if link is None or not self.connected or link.closed:
            raise ConnectionError("设备未联机")
        return link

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
        elif msg.stream == 5 and msg.function == 1:
            await self._handle_alarm_report(link, msg)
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
            self._backfill_duplicates += 1
            return
        self._events_ingested += 1
        if category == "alarm":
            alarm_id = fields.get("ALARM_ID", event_id)
            created = await self.store.upsert_alarm(
                alarm_id,
                fields.get("CODE", "UNKNOWN"),
                fields.get("DESCRIPTION", ""),
                fields.get("SEVERITY", "WARNING"),
            )
            if created:
                self._alarms_created += 1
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

    async def _handle_alarm_report(self, link: HsmsLink, msg: SecsMessage) -> None:
        """S5F1 标准报警上报：ALCD/ALID/ALTX，与 S6F11 通道统一写入 alarms 表。"""
        data = parse_s5f1(msg.body)
        alarm_id = f"ALM-{data['alid']:04d}"
        altx = data["altx"]
        code, sep, description = altx.partition(" | ")
        if not sep:
            code, description = altx, altx
        fields = {
            "ALARM_ID": alarm_id,
            "CODE": code,
            "DESCRIPTION": description,
            "SEVERITY": data["severity"],
            "CHANNEL": "S5F1",
            "ALCD": data["alcd"],
        }
        event_id = f"S5F1-{alarm_id}"
        is_new = await self.store.add_event(event_id, "alarm", CEID_ALARM, fields)
        if msg.w_bit and not link.closed:
            await link.reply(msg, 2, s5f2_body(0))
        if not is_new:
            self._backfill_duplicates += 1
            return
        self._events_ingested += 1
        if data["alarm_set"]:
            created = await self.store.upsert_alarm(
                alarm_id, fields["CODE"], fields["DESCRIPTION"], fields["SEVERITY"]
            )
            if created:
                self._alarms_created += 1
            alarm = await self.store.get_alarm(alarm_id)
            await self.broadcast({"type": "alarm", "data": alarm, "created": created})
        await self.broadcast(
            {
                "type": "event",
                "data": {
                    "event_id": event_id,
                    "category": "alarm",
                    "ceid": CEID_ALARM,
                    "fields": fields,
                },
            }
        )

    # ---------- 设备交互：探活 / 时间同步 / Recipe 下发 ----------

    async def ping(self) -> dict[str, Any]:
        """S1F1/S1F2 应用层探活。"""
        link = self._require_link()
        started = time.monotonic()
        reply = await link.request(1, 1, s1f1_body(), timeout=self._request_timeout)
        mdln, softrev = parse_s1f2(reply.body)
        latency_ms = round((time.monotonic() - started) * 1000, 2)
        at = utc_now()
        self._last_ping_at = at
        self._last_ping_latency_ms = latency_ms
        await self.store.set_state("last_ping_at", at)
        return {
            "ok": True,
            "mdln": mdln,
            "softrev": softrev,
            "latency_ms": latency_ms,
            "at": at,
        }

    async def sync_time(self) -> dict[str, Any]:
        """S2F17/S2F18 设备时间同步，并计算设备与主机的时钟偏差。"""
        link = self._require_link()
        reply = await link.request(2, 17, s2f17_body(), timeout=self._request_timeout)
        device_time = parse_s2f18(reply.body)
        host = datetime.now(timezone.utc)
        offset: Optional[float] = None
        try:
            device_dt = datetime.fromisoformat(device_time.replace("Z", "+00:00"))
            if device_dt.tzinfo is None:
                device_dt = device_dt.replace(tzinfo=timezone.utc)
            offset = round((device_dt - host).total_seconds(), 3)
        except ValueError:
            pass
        host_iso = host.isoformat(timespec="seconds")
        await self.store.set_state("device_time", device_time)
        await self.store.set_state("last_time_sync", host_iso)
        if offset is not None:
            await self.store.set_state("clock_offset_seconds", f"{offset:.3f}")
        return {
            "device_time": device_time,
            "host_time": host_iso,
            "offset_seconds": offset,
            "at": host_iso,
        }

    async def metrics(self) -> dict[str, Any]:
        link_stats = dict(self._link.stats) if self._link is not None else dict(EMPTY_LINK_STATS)
        return {
            "connected": self.connected,
            "connection_attempts": self._connection_attempts,
            "reconnect_count": self._reconnect_count,
            "linktest_count": self._linktest_count,
            "linktest_failures": self._linktest_failures,
            "heartbeat_count": self._heartbeat_count,
            "heartbeat_failures": self._heartbeat_failures,
            "backfill_duplicates": self._backfill_duplicates,
            "events_ingested": self._events_ingested,
            "alarms_created": self._alarms_created,
            "last_error": self._last_error,
            "last_ping_at": self._last_ping_at,
            "last_ping_latency_ms": self._last_ping_latency_ms,
            "last_time_sync": await self.store.get_state("last_time_sync"),
            "clock_offset_seconds": _parse_float(
                await self.store.get_state("clock_offset_seconds")
            ),
            "link": link_stats,
            "totals": dict(self._stats_total),
        }

    async def download_recipe(self, recipe_id: str, params: dict[str, Any]) -> dict[str, Any]:
        link = self._require_link()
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
