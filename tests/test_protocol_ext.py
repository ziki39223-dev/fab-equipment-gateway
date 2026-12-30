"""M6 协议扩展测试：S1F1/S1F2 探活、S2F17/S2F18 时钟同步、S5F1/S5F2 报警通道、Linktest 保活与指标接口。"""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app.device.virtual_device import VirtualDevice
from app.gateway.collector import GatewayService
from app.main import Settings, create_app
from app.secs.messages import (
    ALCD_ALARM_SET,
    ALCD_SEVERITY_CODES,
    parse_s1f2,
    parse_s2f18,
    parse_s5f1,
    parse_s5f2,
    s1f2_body,
    s2f18_body,
    s5f1_body,
    s5f2_body,
)
from app.store.store import Store


async def wait_for(condition, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = condition()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")


def test_s1f2_roundtrip():
    body = s1f2_body("VIRTUAL-ETCH-01", "SIM-1.0")
    assert parse_s1f2(body) == ("VIRTUAL-ETCH-01", "SIM-1.0")
    with pytest.raises(ValueError):
        parse_s1f2(None)


def test_s2f18_roundtrip():
    ts = "2026-12-30T08:00:00+00:00"
    assert parse_s2f18(s2f18_body(ts)) == ts
    with pytest.raises(ValueError):
        parse_s2f18(None)


def test_s5f1_roundtrip_and_severity():
    alcd = ALCD_ALARM_SET | ALCD_SEVERITY_CODES["CRITICAL"]
    body = s5f1_body(alcd, 7, "TEMP_OVERTEMP | Chamber temp over limit")
    parsed = parse_s5f1(body)
    assert parsed["alarm_set"] is True
    assert parsed["severity"] == "CRITICAL"
    assert parsed["alid"] == 7
    assert parsed["altx"] == "TEMP_OVERTEMP | Chamber temp over limit"
    assert parse_s5f2(s5f2_body(0)) == 0
    assert parse_s5f2(s5f2_body(1)) == 1
    with pytest.raises(ValueError):
        parse_s5f1(None)


async def _setup(tmp_path, *, linktest_interval: float = 0.0, heartbeat_interval: float = 0.0):
    store = Store(str(tmp_path / "gw.db"))
    await store.init()
    broadcasts = []

    async def broadcast(payload):
        broadcasts.append(payload)

    device = VirtualDevice("127.0.0.1", 0, event_interval=0)
    port = await device.start()
    gateway = GatewayService(
        store,
        broadcast,
        host="127.0.0.1",
        port=port,
        reconnect_delay=0.05,
        request_timeout=2.0,
        linktest_interval=linktest_interval,
        heartbeat_interval=heartbeat_interval,
    )
    await gateway.start()
    return store, device, gateway, broadcasts


async def _teardown(gateway, device, store):
    await gateway.stop()
    await device.stop()
    await store.close()


@pytest.mark.asyncio
async def test_ping_and_time_sync(tmp_path):
    store, device, gateway, _ = await _setup(tmp_path)
    try:
        await wait_for(lambda: gateway.connected)

        ping = await gateway.ping()
        assert ping["ok"] is True
        assert ping["mdln"] == "VIRTUAL-ETCH-01"
        assert ping["softrev"] == "SIM-1.0"
        assert ping["latency_ms"] >= 0

        device.clock_offset_seconds = 120.0
        synced = await gateway.sync_time()
        assert synced["offset_seconds"] is not None
        assert 118.0 <= synced["offset_seconds"] <= 122.0
        states = await store.get_states()
        assert states["device_time"] == synced["device_time"]
        assert states["last_time_sync"] == synced["host_time"]
        assert abs(float(states["clock_offset_seconds"]) - 120.0) <= 2.0
    finally:
        await _teardown(gateway, device, store)


@pytest.mark.asyncio
async def test_s5f1_alarm_channel_and_backfill(tmp_path):
    store, device, gateway, broadcasts = await _setup(tmp_path)
    try:
        await wait_for(lambda: gateway.connected)

        # SECS-II 的 A 项按 ASCII 传输，S5F1 ALTX 使用 ASCII 描述
        device.raise_alarm(
            "TEMP_OVERTEMP", description="Chamber temp over limit", channel="s5f1"
        )

        async def has_alarm():
            return len(await store.list_alarms()) == 1

        await wait_for(has_alarm)
        alarm = (await store.list_alarms())[0]
        assert alarm["alarm_id"] == "ALM-0001"
        assert alarm["code"] == "TEMP_OVERTEMP"
        assert alarm["severity"] == "CRITICAL"
        assert alarm["description"] == "Chamber temp over limit"

        events = await store.list_events(category="alarm")
        assert events[0]["event_id"] == "S5F1-ALM-0001"
        assert events[0]["fields"]["CHANNEL"] == "S5F1"
        await wait_for(lambda: device.outbox_size == 0)
        assert any(b["type"] == "alarm" for b in broadcasts)

        # 断线期间 S5F1 进入 outbox，重连后补传
        await device.pause_listening()
        await device.disconnect_clients()
        await wait_for(lambda: not gateway.connected)
        device.raise_alarm("PRESSURE_LOW", description="Chamber vac low", channel="s5f1")
        await asyncio.sleep(0.15)
        assert device.outbox_size == 1
        assert len(await store.list_alarms()) == 1

        await device.resume_listening()
        await wait_for(lambda: gateway.connected)

        async def second_alarm():
            return len(await store.list_alarms()) == 2

        await wait_for(second_alarm)
        codes = {a["code"] for a in await store.list_alarms()}
        assert codes == {"TEMP_OVERTEMP", "PRESSURE_LOW"}
        await wait_for(lambda: device.outbox_size == 0)
    finally:
        await _teardown(gateway, device, store)


@pytest.mark.asyncio
async def test_linktest_keepalive_and_metrics(tmp_path):
    store, device, gateway, _ = await _setup(tmp_path, linktest_interval=0.05)
    try:
        await wait_for(lambda: gateway.connected)

        async def linktest_ran():
            return (await gateway.metrics())["linktest_count"] >= 2

        await wait_for(linktest_ran)
        metrics = await gateway.metrics()
        assert metrics["linktest_failures"] == 0
        assert metrics["reconnect_count"] == 0
        assert metrics["link"]["tx_frames"] > 0
        assert metrics["link"]["rx_frames"] > 0

        device.raise_alarm("RF_POWER_DEV")
        await wait_for(lambda: metrics_alarm_count(gateway))
        current = await gateway.metrics()
        assert current["alarms_created"] == 1
        assert current["events_ingested"] >= 1
    finally:
        await _teardown(gateway, device, store)


async def metrics_alarm_count(gateway) -> bool:
    return (await gateway.metrics())["alarms_created"] >= 1


def test_rest_ping_time_sync_s5f1_and_metrics(tmp_path):
    settings = Settings(
        device_host="127.0.0.1",
        device_port=0,
        db_path=str(tmp_path / "api.db"),
        event_interval=0,
        reconnect_delay=0.05,
        request_timeout=2.0,
        linktest_interval=0.05,
        heartbeat_interval=0.05,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        for _ in range(100):
            if client.get("/api/device/status").json()["connected"]:
                break
            time.sleep(0.05)

        ping = client.post("/api/device/ping")
        assert ping.status_code == 200
        assert ping.json()["mdln"] == "VIRTUAL-ETCH-01"

        sync = client.post("/api/device/time-sync")
        assert sync.status_code == 200
        assert sync.json()["offset_seconds"] is not None

        # 非法通道拒绝
        bad = client.post("/api/simulate/alarm", json={"code": "PRESSURE_LOW", "channel": "s9f9"})
        assert bad.status_code == 400

        resp = client.post("/api/simulate/alarm", json={"code": "PRESSURE_LOW", "channel": "s5f1"})
        assert resp.status_code == 200 and resp.json()["channel"] == "s5f1"

        alarms = []
        for _ in range(100):
            alarms = client.get("/api/alarms").json()
            if alarms:
                break
            time.sleep(0.05)
        assert alarms and alarms[0]["code"] == "PRESSURE_LOW"

        metrics = {}
        for _ in range(100):
            metrics = client.get("/api/metrics").json()
            if metrics.get("linktest_count", 0) >= 1 and metrics.get("heartbeat_count", 0) >= 1:
                break
            time.sleep(0.05)
        assert metrics["connected"] is True
        assert metrics["linktest_count"] >= 1
        assert metrics["heartbeat_failures"] == 0
        assert metrics["alarms_created"] == 1
        assert metrics["simulated"] is True
        assert "outbox_pending" in metrics

        status = client.get("/api/device/status").json()
        assert status["last_ping_at"]
        assert status["device_time"]
        assert status["clock_offset_seconds"] is not None
