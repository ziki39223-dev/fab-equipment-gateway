"""网关端到端测试：联机、报警采集、Recipe 下发、断线重连与数据补传、REST 冒烟。"""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app.device.virtual_device import VirtualDevice
from app.gateway.collector import GatewayService
from app.main import Settings, create_app
from app.store.store import Store


async def wait_for(condition, timeout: float = 5.0, interval: float = 0.02) -> None:
    """条件可为同步 bool 返回函数或协程函数。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = condition()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError("等待条件超时")


async def _setup(tmp_path):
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
    )
    await gateway.start()
    return store, device, gateway, broadcasts


async def _teardown(gateway, device, store):
    await gateway.stop()
    await device.stop()
    await store.close()


@pytest.mark.asyncio
async def test_handshake_alarm_ack_and_recipe(tmp_path):
    store, device, gateway, broadcasts = await _setup(tmp_path)
    try:
        await wait_for(lambda: gateway.connected)
        states = await store.get_states()
        assert states["connection"] == "ONLINE"
        assert states["device_model"] == "VIRTUAL-ETCH-01"
        assert states["software_rev"] == "SIM-1.0"

        # 联机后设备同步当前状态（S6F11 CEID=1002）
        device.set_state("RUN")

        async def state_is_run():
            return (await store.get_state("device_state")) == "RUN"

        await wait_for(state_is_run)

        # 报警上报（S6F11 CEID=1001）
        device.raise_alarm("TEMP_OVERTEMP")

        async def has_alarm():
            return len(await store.list_alarms()) > 0

        await wait_for(has_alarm)
        alarms = await store.list_alarms()
        assert len(alarms) == 1
        alarm = alarms[0]
        assert alarm["code"] == "TEMP_OVERTEMP"
        assert alarm["severity"] == "CRITICAL"
        assert alarm["status"] == "ACTIVE"

        # 告警闭环：ACTIVE -> ACKNOWLEDGED -> RESOLVED
        with pytest.raises(ValueError):
            await store.update_alarm_status(alarm["alarm_id"], "RESOLVED")
        acked = await store.update_alarm_status(alarm["alarm_id"], "ACKNOWLEDGED")
        assert acked["status"] == "ACKNOWLEDGED" and acked["acked_at"]
        resolved = await store.update_alarm_status(alarm["alarm_id"], "RESOLVED")
        assert resolved["status"] == "RESOLVED" and resolved["resolved_at"]

        # Recipe 下发（S3F17 -> S3F18）
        recipe = await gateway.download_recipe(
            "RCP-ETCH-001", {"time": "60", "temp": "350"}
        )
        assert recipe["status"] == "ACCEPTED"
        assert recipe["ack_code"] == 0
        assert device.recipes["RCP-ETCH-001"]["params"] == {"time": "60", "temp": "350"}
        assert (await store.list_recipes())[0]["recipe_id"] == "RCP-ETCH-001"

        # 广播里应包含连接、状态、告警与 Recipe 消息
        types = {b["type"] for b in broadcasts}
        assert {"connection", "device_state", "alarm", "recipe"} <= types
    finally:
        await _teardown(gateway, device, store)


@pytest.mark.asyncio
async def test_reconnect_and_backfill(tmp_path):
    store, device, gateway, _ = await _setup(tmp_path)
    try:
        await wait_for(lambda: gateway.connected)
        assert len(await store.list_alarms()) == 0

        # 模拟通讯中断：先暂停监听再断开现有连接，保证离线阶段确定可控
        await device.pause_listening()
        await device.disconnect_clients()
        await wait_for(lambda: not gateway.connected)

        # 断线期间设备侧产生报警（进入 outbox 缓冲）
        device.raise_alarm("GAS_FLOW_FAULT")
        await asyncio.sleep(0.15)
        assert len(await store.list_alarms()) == 0  # 断线期间网关收不到

        # 恢复链路：网关自动重连并补传
        await device.resume_listening()
        await wait_for(lambda: gateway.connected, timeout=5.0)

        async def has_alarm():
            alarms = await store.list_alarms()
            return any(a["code"] == "GAS_FLOW_FAULT" for a in alarms)

        await wait_for(has_alarm, timeout=5.0)
        alarms = await store.list_alarms()
        assert sum(1 for a in alarms if a["code"] == "GAS_FLOW_FAULT") == 1

        # 补传事件不重复入库（event_id 幂等）
        events = await store.list_events(limit=200)
        ids = [e["event_id"] for e in events]
        assert len(ids) == len(set(ids))
    finally:
        await _teardown(gateway, device, store)


def test_rest_api_smoke(tmp_path):
    settings = Settings(
        device_host="127.0.0.1",
        device_port=0,
        db_path=str(tmp_path / "api.db"),
        event_interval=0,
        reconnect_delay=0.05,
        request_timeout=2.0,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["status"] == "ok"

        status = {}
        for _ in range(100):
            status = client.get("/api/device/status").json()
            if status["connected"]:
                break
            time.sleep(0.05)
        assert status["connected"] is True
        assert status["connection"] == "ONLINE"
        assert status["device_model"] == "VIRTUAL-ETCH-01"

        # 模拟报警 -> 告警列表
        resp = client.post("/api/simulate/alarm", json={"code": "PRESSURE_LOW"})
        assert resp.status_code == 200
        alarms = []
        for _ in range(100):
            alarms = client.get("/api/alarms").json()
            if alarms:
                break
            time.sleep(0.05)
        assert alarms and alarms[0]["code"] == "PRESSURE_LOW"
        alarm_id = alarms[0]["alarm_id"]

        # 未确认直接解决 -> 409
        resp = client.post(f"/api/alarms/{alarm_id}/resolve")
        assert resp.status_code == 409
        resp = client.post(f"/api/alarms/{alarm_id}/ack")
        assert resp.status_code == 200 and resp.json()["status"] == "ACKNOWLEDGED"
        resp = client.post(f"/api/alarms/{alarm_id}/resolve")
        assert resp.status_code == 200 and resp.json()["status"] == "RESOLVED"

        # Recipe 下发接口
        resp = client.post(
            "/api/recipes/download",
            json={"recipe_id": "RCP-001", "params": {"time": "30"}},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ACCEPTED"
        assert client.get("/api/recipes").json()[0]["recipe_id"] == "RCP-001"

        # 状态切换与事件接口
        resp = client.post("/api/simulate/state", json={"state": "RUN"})
        assert resp.status_code == 200
        events = []
        for _ in range(100):
            events = client.get("/api/events", params={"category": "state"}).json()
            if any(e["fields"].get("STATE") == "RUN" for e in events):
                break
            time.sleep(0.05)
        assert any(e["fields"].get("STATE") == "RUN" for e in events)

        # 看板首页
        assert client.get("/").status_code == 200
