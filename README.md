# fab-equipment-gateway

Fab 设备联机仿真网关 —— 用 Python asyncio 模拟 1 台虚拟晶圆设备，实现 SECS/GEM（HSMS）通讯闭环。

> **底线声明**：本项目为「虚拟设备仿真环境」，所有设备行为均为软件模拟，**不代表真实产线经历**。面试中仅用于讲解 SECS/GEM 通讯排查链路。

## 技术栈

- Python 3.11+ / asyncio（手写 HSMS 帧与 SECS-II 编解码，无外部 SECS 依赖）
- FastAPI（管理接口）+ WebSocket（看板推送）
- SQLite（aiosqlite，事件/告警/Recipe/状态持久化）
- 原生 HTML/JS 看板（`app/static/index.html`）

## 已实现（M2 + M6）

- [x] S1F13 / S1F14 联机（HSMS Select + Establish Communications）
- [x] S6F11 / S6F12 事件与报警上报（CEID=1001 报警、CEID=1002 状态）
- [x] S3F17 / S3F18 Recipe 下发
- [x] 断线重连（指数退避）+ 设备侧 outbox 缓冲 + 重连后 S6F11 / S5F1 补传（event_id 幂等去重）
- [x] S1F1 / S1F2 应用层探活、S2F17 / S2F18 设备时钟同步（记录与主机偏差）
- [x] S5F1 / S5F2 标准报警通道（ALCD/ALID/ALTX，与 S6F11 双通道统一入库去重）
- [x] HSMS Linktest 周期保活（失败自动断链重连）+ 应用层心跳（探活 + 时钟同步）
- [x] 链路/协议指标 `/api/metrics`（帧收发、超时、重连、补传去重、outbox 深度、最近错误）
- [x] FastAPI 管理接口
- [x] SQLite 事件表
- [x] WebSocket 看板（设备状态 + 告警确认/解决闭环 + 指标面板）

## 运行

```powershell
cd fab-equipment-gateway
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install fastapi "uvicorn[standard]" aiosqlite websockets pytest pytest-asyncio httpx
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

浏览器打开 http://localhost:8000 查看看板（Swagger 在 http://localhost:8000/docs）。

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_DEVICE_PORT` | `5000` | 虚拟设备 HSMS TCP 端口 |
| `GATEWAY_DB_PATH` | `fab_gateway.db` | SQLite 路径 |
| `GATEWAY_EVENT_INTERVAL` | `3.0` | 虚拟设备仿真事件间隔（秒） |
| `GATEWAY_RECONNECT_DELAY` | `0.5` | 网关重连初始退避（秒） |
| `GATEWAY_REQUEST_TIMEOUT` | `5.0` | SECS 请求应答超时（秒） |
| `GATEWAY_LINKTEST_INTERVAL` | `15.0` | HSMS Linktest 保活周期（秒），`0` 关闭 |
| `GATEWAY_HEARTBEAT_INTERVAL` | `30.0` | 应用层心跳周期（S1F1 探活 + S2F17 校时，秒），`0` 关闭 |

测试：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

## 通讯链路

```
虚拟设备（HSMS 被动端, :5000）              网关（HSMS 主动端, 内嵌于 FastAPI）
  │  ◄── TCP 连接 ─────────────────────────────  │
  │  ◄── Select.req ──────────────────────────► Select.rsp
  │  ◄── S1F13 (Establish Comms) ─────────────► S1F14 (COMMACK=0, MDLN, SOFTREV)
  │  ──► S6F11 (CEID=1001 报警 / 1002 状态) ──► S6F12
  │  ──► S5F1 (标准报警上报) ─────────────────► S5F2 (ACK=0)
  │  ◄── S3F17 (Recipe 下发) ──────────────────► S3F18 (ACK=0)
  │  ◄── S1F1 (Are You There) ─────────────────► S1F2 (MDLN/SOFTREV)
  │  ◄── S2F17 (时间请求) ─────────────────────► S2F18 (设备时间)
  │  ◄── Linktest.req / Select.req ────────────► Linktest.rsp / Select.rsp
  │  ──► 断线：事件进 outbox 缓冲                │  ──► 自动重连（退避）
  │  ──► 重连后 S6F11 / S5F1 按序补传（event_id 去重）│  ──► SQLite 持久化 + WS 广播
```

排查演示路径：看板点「模拟通讯中断」→「触发设备报警」（此时设备离线缓冲）→ 网关自动重连 → 报警经 S6F11 / S5F1 补传到看板与 SQLite。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/device/status` | 连接状态 / 设备状态 / 型号 / 最近联机 / 探活与时钟偏差 |
| POST | `/api/device/ping` | S1F1/S1F2 应用层探活（返回型号、软件版本、RTT） |
| POST | `/api/device/time-sync` | S2F17/S2F18 设备时间同步（返回设备与主机时钟偏差） |
| GET | `/api/metrics` | 链路/协议指标（帧收发、超时、重连、Linktest、心跳、补传去重、outbox） |
| GET | `/api/events?limit=&category=` | 事件列表（SQLite） |
| GET | `/api/alarms?status=&limit=` | 告警列表 |
| POST | `/api/alarms/{alarm_id}/ack` | 确认告警（ACTIVE → ACKNOWLEDGED） |
| POST | `/api/alarms/{alarm_id}/resolve` | 解决告警（ACKNOWLEDGED → RESOLVED） |
| GET | `/api/recipes` | 已下发 Recipe 列表 |
| POST | `/api/recipes/download` | 下发 Recipe（S3F17） |
| POST | `/api/simulate/alarm` | 虚拟设备触发报警（`channel`: `s6f11` 默认 / `s5f1` 标准报警） |
| POST | `/api/simulate/state` | 切换虚拟设备状态（RUN/IDLE/DOWN/PM） |
| POST | `/api/simulate/disconnect` | 模拟通讯中断 |
| WS | `/ws` | 看板实时推送（snapshot/connection/device_state/alarm/event/recipe） |

## 目录结构

```
fab-equipment-gateway/
├── README.md
├── pyproject.toml
├── app/
│   ├── main.py              # FastAPI 入口 + 路由 + 看板
│   ├── hsms/
│   │   ├── frame.py         # HSMS 10 字节头 + 帧编解码
│   │   └── connection.py    # Select/Linktest、请求应答配对、读写循环
│   ├── secs/
│   │   ├── items.py         # SECS-II Item 编解码
│   │   └── messages.py      # S1F13/S6F11/S3F17 报文构造与解析
│   ├── device/
│   │   └── virtual_device.py# 虚拟晶圆设备（outbox 补传）
│   ├── gateway/
│   │   └── collector.py     # 网关主机侧（重连、采集、Recipe 下发）
│   ├── store/
│   │   └── store.py         # SQLite 存储
│   ├── ws/
│   │   └── manager.py       # WebSocket 广播
│   └── static/index.html    # 看板
└── tests/                   # 27 个测试（编解码 + 端到端 + 协议扩展 + REST 冒烟）
```

## 文档

- 架构设计（含 HSMS 时序、连接状态机、ER 图）：[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)
- 运维与演练 SOP（启动验证、联机异常排查、断线补传、报警闭环、Recipe 下发）：[docs/SOP.md](./docs/SOP.md)

## 命中 JD

苏纳光电 / 长鑫存储 / 锐信仪器 JD 第一条：「设备联机异常、通讯中断、数据采集失败排查」。
