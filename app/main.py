"""FastAPI 入口：管理接口 + WebSocket 看板 + 内嵌虚拟设备与网关（虚拟设备仿真环境）。"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.device.virtual_device import DeviceState, VirtualDevice
from app.gateway.collector import GatewayService
from app.store.store import Store
from app.ws.manager import WSManager

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent


@dataclass
class Settings:
    device_host: str = "127.0.0.1"
    device_port: int = 5000
    db_path: str = str(BASE_DIR.parent / "fab_gateway.db")
    event_interval: float = 3.0
    reconnect_delay: float = 0.5
    request_timeout: float = 5.0
    linktest_interval: float = 15.0
    heartbeat_interval: float = 30.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            device_host=os.getenv("GATEWAY_DEVICE_HOST", "127.0.0.1"),
            device_port=int(os.getenv("GATEWAY_DEVICE_PORT", "5000")),
            db_path=os.getenv("GATEWAY_DB_PATH", str(BASE_DIR.parent / "fab_gateway.db")),
            event_interval=float(os.getenv("GATEWAY_EVENT_INTERVAL", "3.0")),
            reconnect_delay=float(os.getenv("GATEWAY_RECONNECT_DELAY", "0.5")),
            request_timeout=float(os.getenv("GATEWAY_REQUEST_TIMEOUT", "5.0")),
            linktest_interval=float(os.getenv("GATEWAY_LINKTEST_INTERVAL", "15.0")),
            heartbeat_interval=float(os.getenv("GATEWAY_HEARTBEAT_INTERVAL", "30.0")),
        )


class RecipeDownloadRequest(BaseModel):
    recipe_id: str
    params: dict[str, str] = {}


class SimulateAlarmRequest(BaseModel):
    code: Optional[str] = None
    description: Optional[str] = None
    severity: Optional[str] = None
    channel: str = "s6f11"  # s6f11 事件报警 / s5f1 标准报警上报


class SimulateStateRequest(BaseModel):
    state: DeviceState


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store = Store(settings.db_path)
    ws_manager = WSManager()
    device = VirtualDevice(
        settings.device_host, settings.device_port, event_interval=settings.event_interval
    )
    gateway_holder: dict[str, GatewayService] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await store.init()
        port = await device.start()
        gateway = GatewayService(
            store,
            ws_manager.broadcast,
            host=settings.device_host,
            port=port,
            reconnect_delay=settings.reconnect_delay,
            request_timeout=settings.request_timeout,
            linktest_interval=settings.linktest_interval,
            heartbeat_interval=settings.heartbeat_interval,
        )
        gateway_holder["instance"] = gateway
        await gateway.start()
        app.state.store = store
        app.state.device = device
        app.state.gateway = gateway
        app.state.ws_manager = ws_manager
        try:
            yield
        finally:
            await gateway.stop()
            await device.stop()
            await store.close()

    app = FastAPI(
        title="Fab Equipment Gateway（虚拟设备仿真环境）",
        version="0.3.0",
        lifespan=lifespan,
    )

    @app.get("/")
    async def index():
        return FileResponse(BASE_DIR / "static" / "index.html")

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "service": "fab-equipment-gateway", "simulated": True}

    @app.get("/api/device/status")
    async def device_status():
        states = await store.get_states()
        gateway = gateway_holder.get("instance")
        offset_raw = states.get("clock_offset_seconds")
        try:
            clock_offset = float(offset_raw) if offset_raw is not None else None
        except ValueError:
            clock_offset = None
        return {
            "connected": bool(gateway and gateway.connected),
            "connection": states.get("connection", "OFFLINE"),
            "state": states.get("device_state", "UNKNOWN"),
            "device_model": states.get("device_model"),
            "software_rev": states.get("software_rev"),
            "last_handshake": states.get("last_handshake"),
            "last_ping_at": states.get("last_ping_at"),
            "device_time": states.get("device_time"),
            "last_time_sync": states.get("last_time_sync"),
            "clock_offset_seconds": clock_offset,
            "outbox_pending": device.outbox_size,
            "simulated": True,
        }

    @app.post("/api/device/ping")
    async def ping_device():
        gateway = gateway_holder.get("instance")
        if gateway is None:
            raise HTTPException(status_code=503, detail="网关尚未启动")
        try:
            return await gateway.ping()
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except TimeoutError:
            raise HTTPException(status_code=504, detail="设备应答超时（S1F2）")

    @app.post("/api/device/time-sync")
    async def sync_device_time():
        gateway = gateway_holder.get("instance")
        if gateway is None:
            raise HTTPException(status_code=503, detail="网关尚未启动")
        try:
            return await gateway.sync_time()
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except TimeoutError:
            raise HTTPException(status_code=504, detail="设备应答超时（S2F18）")

    @app.get("/api/metrics")
    async def gateway_metrics():
        gateway = gateway_holder.get("instance")
        metrics = await gateway.metrics() if gateway is not None else {"connected": False}
        metrics["outbox_pending"] = device.outbox_size
        metrics["simulated"] = True
        return metrics

    @app.get("/api/events")
    async def list_events(
        limit: int = Query(100, ge=1, le=1000), category: Optional[str] = None
    ):
        return await store.list_events(limit=limit, category=category)

    @app.get("/api/alarms")
    async def list_alarms(
        status: Optional[str] = None, limit: int = Query(100, ge=1, le=1000)
    ):
        return await store.list_alarms(status=status, limit=limit)

    @app.post("/api/alarms/{alarm_id}/ack")
    async def ack_alarm(alarm_id: str):
        try:
            alarm = await store.update_alarm_status(alarm_id, "ACKNOWLEDGED")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        if alarm is None:
            raise HTTPException(status_code=404, detail="告警不存在")
        await ws_manager.broadcast({"type": "alarm", "data": alarm})
        return alarm

    @app.post("/api/alarms/{alarm_id}/resolve")
    async def resolve_alarm(alarm_id: str):
        try:
            alarm = await store.update_alarm_status(alarm_id, "RESOLVED")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        if alarm is None:
            raise HTTPException(status_code=404, detail="告警不存在")
        await ws_manager.broadcast({"type": "alarm", "data": alarm})
        return alarm

    @app.get("/api/recipes")
    async def list_recipes():
        return await store.list_recipes()

    @app.post("/api/recipes/download")
    async def download_recipe(payload: RecipeDownloadRequest):
        gateway = gateway_holder.get("instance")
        if gateway is None:
            raise HTTPException(status_code=503, detail="网关尚未启动")
        try:
            return await gateway.download_recipe(payload.recipe_id, payload.params)
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except TimeoutError:
            raise HTTPException(status_code=504, detail="设备应答超时（S3F18）")

    @app.post("/api/simulate/alarm")
    async def simulate_alarm(payload: Optional[SimulateAlarmRequest] = None):
        payload = payload or SimulateAlarmRequest()
        if payload.channel not in {"s6f11", "s5f1"}:
            raise HTTPException(status_code=400, detail="channel 仅支持 s6f11 或 s5f1")
        event_id = device.raise_alarm(
            payload.code, payload.description, payload.severity, channel=payload.channel
        )
        return {"ok": True, "event_id": event_id, "channel": payload.channel}

    @app.post("/api/simulate/state")
    async def simulate_state(payload: SimulateStateRequest):
        event_id = device.set_state(payload.state)
        return {"ok": True, "state": payload.state.value, "event_id": event_id}

    @app.post("/api/simulate/disconnect")
    async def simulate_disconnect():
        count = await device.disconnect_clients()
        return {"ok": True, "disconnected": count}

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await ws_manager.connect(websocket)
        gateway = gateway_holder.get("instance")
        try:
            states = await store.get_states()
            await ws_manager.send(
                websocket,
                {
                    "type": "snapshot",
                    "data": {
                        "connected": bool(gateway and gateway.connected),
                        "connection": states.get("connection", "OFFLINE"),
                        "state": states.get("device_state", "UNKNOWN"),
                        "device_model": states.get("device_model"),
                        "software_rev": states.get("software_rev"),
                        "alarms": await store.list_alarms(limit=50),
                        "events": await store.list_events(limit=50),
                        "recipes": await store.list_recipes(),
                    },
                },
            )
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            ws_manager.disconnect(websocket)
        except Exception:
            ws_manager.disconnect(websocket)

    return app


app = create_app()
