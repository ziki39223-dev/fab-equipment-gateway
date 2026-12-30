# fab-equipment-gateway 架构设计

> 虚拟设备仿真环境说明：本项目的设备行为均为软件模拟，用于演示与讲解 SECS/GEM（HSMS）通讯排查链路，不代表真实产线经历。

## 1. 定位与边界

| 项 | 说明 |
|---|---|
| 解决的问题 | 模拟 1 台虚拟晶圆设备的 HSMS/SECS 通讯：S1F13 联机、S6F11 事件/报警上报、S5F1 标准报警上报、S3F17 Recipe 下发、S1F1 探活、S2F17 校时、Linktest 保活、断线重连与数据补传 |
| 运行形态 | 单进程：FastAPI（`:8000`）内嵌虚拟设备 TCP 服务（`:5000`）与网关采集器 |
| 不做的事 | 不连接真实机台、不实现完整 GEM 场景（不覆盖全部 S/F 消息）、不做多设备并发编排 |
| 数据存储 | SQLite（`fab_gateway.db`）：事件 / 告警 / Recipe / 键值状态 |
| 对外展示 | 原生 HTML 看板（`app/static/index.html`，WebSocket `/ws` 实时推送 + `/api/metrics` 轮询）+ Swagger `/docs` |

## 2. 总体架构

```mermaid
flowchart LR
    subgraph DEV["虚拟晶圆设备（HSMS 被动端 TCP :5000）"]
        SIM["仿真循环 _simulate"] --> VD["VirtualDevice 状态机"]
        VD --> OUT["outbox 事件队列"]
        VD -- "S3F17 Recipe" --> RCP["recipes 内存快照"]
    end

    subgraph GW["网关主机侧（HSMS 主动端）"]
        COL["GatewayService<br/>Select + S1F13 + 指数退避重连"]
    end

    subgraph APP["FastAPI 应用 :8000"]
        API["REST API /api/*"]
        WSM["WSManager /ws 广播"]
        STORE["Store aiosqlite"]
        UI["看板 app/static/index.html"]
    end

    COL -- "HSMS/TCP 帧（含 Linktest 保活）" --> DEV
    OUT -- "S6F11 事件/报警、S5F1 报警" --> COL
    COL -- "S6F12 / S5F2 ACK" --> OUT
    COL -- "S3F17 Recipe 下发 / S1F1 探活 / S2F17 校时" --> VD

    COL --> STORE
    COL --> WSM
    API --> STORE
    API -- "download_recipe / ping / sync_time / simulate_*" --> COL
    API -- "GET /api/metrics" --> COL
    API --> VD
    WSM --> UI
    UI -- "轮询 /api/metrics" --> API
```

### 分层与职责

| 层 | 模块 | 职责 |
|---|---|---|
| 协议帧层 | `app/hsms/frame.py` | HSMS 10 字节头（session/stream/function/P/W/SType/system bytes）编解码、4 字节长度前缀 |
| 会话层 | `app/hsms/connection.py` | `HsmsLink`：读写循环、Select / Linktest 控制消息、按 `system_bytes` 的请求/应答配对、`stats` 帧/超时计数、断线收尾 |
| 消息层 | `app/secs/items.py`、`app/secs/messages.py` | SECS-II Item 编解码（L/A/B/BOOLEAN/U1/U2/U4/I1/I2/I4/F4/F8…）；S1F13/S1F14、S6F11/S6F12、S3F17/S3F18、S1F1/S1F2、S2F17/S2F18、S5F1/S5F2 构造与解析 |
| 设备侧 | `app/device/virtual_device.py` | 被动端：联机/探活/校时应答、状态机、报警/状态事件、S5F1 标准报警、outbox 双通道缓冲与补传、Recipe 接收、可注入仿真时钟偏差 |
| 网关侧 | `app/gateway/collector.py` | 主动端：连接、Select、S1F13 联机、重连退避、S6F11/S5F1 双通道入库与广播、S3F17 下发、S1F1/S2F17 主动请求、Linktest 与应用层心跳保活、指标统计 |
| 存储层 | `app/store/store.py` | SQLite 事件幂等写入（`event_id` 唯一）、告警状态流转、Recipe 记录、状态键值 |
| 接口与展示 | `app/main.py`、`app/ws/manager.py`、`app/static/index.html` | REST 管理接口（含 `/api/device/ping`、`/api/device/time-sync`、`/api/metrics`）、WebSocket 快照/增量推送、看板（仿真操作 + 告警闭环 + 指标面板） |

## 3. 通讯时序

```mermaid
sequenceDiagram
    autonumber
    participant D as 虚拟设备（HSMS 被动端）
    participant G as GatewayService（主动端）
    participant S as Store（SQLite）
    participant W as WSManager
    participant U as 看板页面

    Note over G,D: 1. 建链与联机
    G->>D: TCP 连接
    G->>D: Select.req（SType=1, session=0xFFFF）
    D-->>G: Select.rsp（status=0）
    G->>D: S1F13（W=1, system_bytes=N）
    D-->>G: S1F14（COMMACK=0, MDLN, SOFTREV）
    D->>G: S6F11（CEID=1002, STATE=IDLE）
    G->>S: upsert device_state / add_event
    G-->>D: S6F12（ACKC5=0）
    G->>W: broadcast device_state / event

    Note over G,D: 2. 报警上报与告警闭环
    D->>G: S6F11（CEID=1001, ALARM_ID/CODE/DESC/SEVERITY）
    G->>S: INSERT OR IGNORE events（event_id 幂等）
    G-->>D: S6F12（ACKC5=0）
    G->>S: upsert alarms（ACTIVE）
    G->>W: broadcast alarm
    U->>G: POST /api/alarms/{id}/ack
    G->>S: ACTIVE → ACKNOWLEDGED
    G->>W: broadcast alarm
    U->>G: POST /api/alarms/{id}/resolve
    G->>S: ACKNOWLEDGED → RESOLVED
    G->>W: broadcast alarm

    Note over G,D: 3. Recipe 下发
    G->>D: S3F17（DATAID, PPID, PPBODY 参数列表, W=1）
    D->>D: 保存 recipes[PPID]
    D-->>G: S3F18（ACKC7=0）
    G->>S: save recipes（ACCEPTED / REJECTED）
    G->>W: broadcast recipe

    Note over G,D: 4. 探活 / 校时 / 保活（M6）
    G->>D: S1F1（W=1, Are You There）
    D-->>G: S1F2（MDLN, SOFTREV）
    G->>S: set_state last_ping_at
    G->>D: S2F17（W=1, 时间请求）
    D-->>G: S2F18（设备时间 ISO8601）
    G->>S: set_state device_time / clock_offset_seconds
    G->>D: Linktest.req（SType=5，周期保活）
    D-->>G: Linktest.rsp（超时/失败则断链重连）
```

### 3.1 报警双通道说明

| 通道 | 报文 | 语义 | 网关处理 |
|---|---|---|---|
| GEM 事件上报 | `S6F11`（CEID=1001）| 事件报告携带 ALARM_ID / CODE / DESCRIPTION / SEVERITY | 回 `S6F12`，event_id 幂等入库，`upsert_alarm` 建告警 |
| 标准报警上报 | `S5F1`（ALCD, ALID, ALTX）| ALCD bit7=1 报警置位，低 7 位编码严重级别（1=WARNING，2=CRITICAL），ALTX=`CODE \| DESCRIPTION` | 回 `S5F2(ACK=0)`，event_id=`S5F1-ALM-xxxx` 幂等入库，按 `ALM-{ALID:04d}` 与 S6F11 共用 alarms 表去重 |

> 说明：SECS-II 的 `A` 项按 ASCII 编码，中文描述在传输时会降级为 `?`；本项目告警代码与关键字段均为 ASCII，演示描述可用英文或在看板侧按代码映射中文。

## 4. 连接状态机与断线补传

```mermaid
stateDiagram-v2
    [*] --> DISCONNECTED
    DISCONNECTED --> CONNECTING: 发起 TCP 连接
    CONNECTING --> SELECTING: TCP 成功
    CONNECTING --> BACKOFF: 连接失败
    SELECTING --> HANDSHAKING: Select.rsp status=0
    SELECTING --> BACKOFF: Select 失败/超时
    HANDSHAKING --> ONLINE: S1F14 COMMACK=0
    HANDSHAKING --> BACKOFF: COMMACK!=0 / 超时
    ONLINE --> DISCONNECTED: 对端断开 / 链路异常
    DISCONNECTED --> BACKOFF: 标记 OFFLINE 并广播
    BACKOFF --> CONNECTING: 等待退避（0.5s 起翻倍，上限 5s）
```

补传机制（设备侧负责缓冲，网关侧负责幂等）：

```mermaid
flowchart TD
    A["设备产生事件 raise_alarm / set_state"] --> B["_emit 生成 event_id 并写入 outbox"]
    B --> C{"是否存在已联机 link?"}
    C -- 否 --> D["事件留在 outbox（断线缓冲）"]
    C -- 是 --> E["_drain_outbox 发送 S6F11（W=1）"]
    E --> F{"收到 S6F12 ACK=0?"}
    F -- 是 --> G["从 outbox 移除"]
    F -- 否/超时/断线 --> D
    D --> H["重连成功（S1F13 联机）"]
    H --> I["_ensure_sender 从 outbox 头部按序重发"]
    I --> E
    G --> J["网关 INSERT OR IGNORE events(event_id)"]
    J --> K{"是否新事件?"}
    K -- 是 --> L["更新告警/状态并 WS 广播"]
    K -- 重复补传 --> M["幂等跳过，仅回 S6F12"]
```

## 5. 告警状态机

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: S6F11 CEID=1001 或 S5F1 报警入库
    ACTIVE --> ACKNOWLEDGED: POST /api/alarms/{id}/ack
    ACKNOWLEDGED --> RESOLVED: POST /api/alarms/{id}/resolve
    ACTIVE --> ACTIVE: 重复 resolve 返回 409
    RESOLVED --> [*]
```

## 6. 数据模型（ER）

```mermaid
erDiagram
    EVENTS {
        INTEGER id PK
        TEXT event_id UK "设备事件编号，补传幂等键"
        TEXT category "connection/alarm/state/event"
        INTEGER ceid "1001 报警 / 1002 状态"
        TEXT payload "JSON 字段"
        TEXT created_at
    }
    ALARMS {
        INTEGER id PK
        TEXT alarm_id UK "设备侧 ALM-xxxx"
        TEXT code
        TEXT description
        TEXT severity "CRITICAL/WARNING"
        TEXT status "ACTIVE/ACKNOWLEDGED/RESOLVED"
        TEXT created_at
        TEXT acked_at
        TEXT resolved_at
    }
    RECIPES {
        INTEGER id PK
        TEXT recipe_id UK "PPID"
        TEXT params "JSON 参数"
        INTEGER ack_code "S3F18 ACKC7"
        TEXT status "ACCEPTED/REJECTED"
        TEXT downloaded_at
    }
    DEVICE_STATE {
        TEXT key PK "connection/device_state/device_model/software_rev/last_handshake"
        TEXT value
        TEXT updated_at
    }
```

## 7. 接口与配置

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（`simulated: true`） |
| GET | `/api/device/status` | 连接状态 / 设备状态 / 型号 / 最近联机 / 探活 / 时钟偏差 / outbox 深度 |
| POST | `/api/device/ping` | S1F1/S1F2 探活（返回 MDLN、SOFTREV、RTT） |
| POST | `/api/device/time-sync` | S2F17/S2F18 校时（返回设备时间、主机时间、偏差秒数） |
| GET | `/api/metrics` | 链路/协议指标（帧收发与超时、重连、Linktest、心跳、补传去重、入库/告警计数、最近错误） |
| GET | `/api/events?limit=&category=` | 事件列表（SQLite） |
| GET | `/api/alarms?status=&limit=` | 告警列表 |
| POST | `/api/alarms/{alarm_id}/ack` | 确认告警（仅 ACTIVE 可确认） |
| POST | `/api/alarms/{alarm_id}/resolve` | 解决告警（仅 ACKNOWLEDGED 可解决，否则 409） |
| GET | `/api/recipes` | 已下发 Recipe 列表 |
| POST | `/api/recipes/download` | 下发 Recipe（S3F17 → S3F18；未联机 503 / 超时 504） |
| POST | `/api/simulate/alarm` | 虚拟设备触发报警（`channel`: `s6f11` 默认 / `s5f1` 标准报警）；非法通道 400 |
| POST | `/api/simulate/state` | 切换设备状态 RUN / IDLE / DOWN / PM |
| POST | `/api/simulate/disconnect` | 断开当前 HSMS 连接（触发重连演练） |
| WS | `/ws` | 快照 + 增量推送（connection/device_state/alarm/event/recipe） |

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `GATEWAY_DEVICE_HOST` | `127.0.0.1` | 虚拟设备监听地址 |
| `GATEWAY_DEVICE_PORT` | `5000` | 虚拟设备 HSMS TCP 端口（`0` 表示随机端口，测试用） |
| `GATEWAY_DB_PATH` | `fab_gateway.db` | SQLite 路径 |
| `GATEWAY_EVENT_INTERVAL` | `3.0` | 虚拟设备仿真事件间隔（`0` 关闭） |
| `GATEWAY_RECONNECT_DELAY` | `0.5` | 重连初始退避（秒），翻倍至 5s 上限 |
| `GATEWAY_REQUEST_TIMEOUT` | `5.0` | SECS 请求应答超时（秒） |
| `GATEWAY_LINKTEST_INTERVAL` | `15.0` | HSMS Linktest 保活周期（秒），`0` 关闭 |
| `GATEWAY_HEARTBEAT_INTERVAL` | `30.0` | 应用层心跳周期（S1F1 + S2F17，秒），`0` 关闭 |

## 8. 可靠性设计要点

- **帧与消息校验**：帧长度上限 1MB；Item 长度字段越界 / 非法格式码直接抛 `ValueError`，由连接层断链处理。
- **请求/应答配对**：按 `system_bytes` + 期望的 `(stream, function+1)` 匹配，避免设备侧事件 `system_bytes` 与主机请求冲突时误配对。
- **幂等补传**：`events.event_id UNIQUE` + `INSERT OR IGNORE`；重复补传仍回 S6F12 但不重复建告警/广播。
- **状态约束**：告警必须 `ACTIVE → ACKNOWLEDGED → RESOLVED`；越级操作返回 409。
- **优雅收尾**：读循环退出统一 `_mark_closed` 失败挂起 Future、触发 `on_close`、清理任务。

## 9. 测试策略

| 测试文件 | 覆盖点 |
|---|---|
| `tests/test_secs_items.py` | Item 编解码往返、长 ASCII 2 字节长度、嵌套偏移、非法帧拒绝 |
| `tests/test_hsms_frame.py` | 10 字节头布局、帧编解码、Select 帧、短帧拒绝 |
| `tests/test_secs_messages.py` | S1F14 / S6F11 / S3F17 / S6F12 / S3F18 构造与解析、畸形报文拒绝 |
| `tests/test_gateway_e2e.py` | 联机、状态/报警采集、告警闭环、Recipe 下发、断线重连补传幂等、REST 冒烟 |
| `tests/test_protocol_ext.py` | S1F2 / S2F18 / S5F1 编解码、S1F1 探活与时钟偏差、S5F1 报警与断线补传、Linktest 保活与指标、REST 新接口 |

运行：`.\.venv\Scripts\python.exe -m pytest tests -q`（27 passed）。

## 10. 相关文档

- 运行与接口总览：[README.md](../README.md)
- 运维与演练 SOP：[SOP.md](./SOP.md)
- 作品集总览：[../../docs/OVERVIEW.md](../../docs/OVERVIEW.md)
