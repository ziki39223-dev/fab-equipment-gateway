# fab-equipment-gateway 运维与演练 SOP

> 适用对象：值班工程师 / 演示操作人。本环境为**虚拟设备仿真环境**，所有步骤仅用于本地演示、联调与排查链路演练。

## 0. 角色、前置条件与底线

| 项 | 内容 |
|---|---|
| 角色 | 网关值班（启动/巡检/处置）、工艺/设备工程师（接收告警结论） |
| 前置 | Windows PowerShell 或 Linux Shell；已按 README 安装依赖并创建 `.venv` |
| 启动命令 | `.\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8000` |
| 看板地址 | http://localhost:8000/ |
| API 文档 | http://localhost:8000/docs |
| 底线 | 所有设备与事件均为仿真数据；对外说明时必须标注「虚拟设备仿真环境」 |

---

## SOP-01 启动与全链路联机验证

**目标**：确认虚拟设备监听、网关自动联机、看板数据正常。

1. 启动服务：
   ```powershell
   cd e:\project\fab-suite\fab-equipment-gateway
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
   ```
2. 检查健康与联机状态：
   ```powershell
   curl.exe -s http://localhost:8000/api/health
   curl.exe -s http://localhost:8000/api/device/status
   ```
   **预期**：
   - `/api/health` 返回 `{"status":"ok", ..., "simulated":true}`；
   - `/api/device/status` 中 `connected=true`、`connection="ONLINE"`、`device_model="VIRTUAL-ETCH-01"`、`software_rev="SIM-1.0"`、`last_handshake` 非空。
3. 检查事件流：
   ```powershell
   curl.exe -s "http://localhost:8000/api/events?limit=10"
   ```
   **预期**：存在 `category="state"`、`ceid=1002` 的联机状态同步事件；`connection` 状态为 `ONLINE`。
4. 打开看板确认：连接状态 ONLINE、设备状态有值、WebSocket 显示「看板已连接」。

**失败处置**：参见 SOP-02。

---

## SOP-02 设备联机异常排查

```mermaid
flowchart TD
    A["看板 / status 显示 OFFLINE"] --> B{"TCP 端口 5000 是否监听?"}
    B -- 否 --> B1["检查 uvicorn 日志与端口占用<br/>GATEWAY_DEVICE_PORT 是否被改"]
    B -- 是 --> C{"日志是否出现连接失败?"}
    C -- "连接被拒绝" --> C1["虚拟设备未启动或端口不一致<br/>核对 GATEWAY_DEVICE_PORT"]
    C -- "Select 失败/超时" --> C2["检查 HSMS 帧格式/防火墙/代理<br/>确认对端为 HSMS 被动端"]
    C -- "S1F13 联机被拒绝 COMMACK!=0" --> C3["核对设备侧 COMMACK 语义<br/>检查 S1F14 报文解析"]
    C -- "INCOMPLETE / 非法帧长度" --> C4["抓包确认 4 字节长度前缀与 10 字节头<br/>检查客户端是否混入非 HSMS 流量"]
    C -- 无报错但未 ONLINE --> C5["确认虚拟设备实现与端口映射一致<br/>查看 /api/events 是否有 CONN 事件"]
```

### 排查决策表

| 现象 | 优先检查 | 处置 |
|---|---|---|
| `curl /api/device/status` 返回 `connection=OFFLINE` | 服务进程是否存活、`:5000` 是否监听：`Test-NetConnection 127.0.0.1 -Port 5000`（Windows）/ `ss -lntp \| grep 5000`（Linux） | 重启服务；确认 `GATEWAY_DEVICE_PORT` 与 `VirtualDevice` 绑定端口一致 |
| 日志 `设备连接失败（第 N 次）：[WinError 10061]` / `Connection refused` | 虚拟设备 server 是否启动（`device.start()` 在 lifespan 中） | 查看启动日志异常；确认未把 `GATEWAY_DEVICE_PORT` 设为被占用端口 |
| 日志 `Select 被拒绝，状态码 X` 或超时 | 对端是否为 HSMS 被动端；网络是否被代理/拦截 | 使用本机回环地址联调；检查中间件/ACL；确认 `request_timeout` 配置足够 |
| 日志 `S1F13 联机被拒绝，COMMACK=X` | S1F14 的 COMMACK 解析：`parse_s1f14` | 核对 S1F14 报文结构 `L(B(commack), L(A(MDLC), A(SOFTREV)))` |
| 日志 `非法 HSMS 帧长度: N` | 是否有非 HSMS 客户端连到 5000 端口，或长度前缀被截断 | 仅让网关连接设备端口；抓包验证 `00 00 00 0A ...` 长度前缀 |
| 看板已连但设备状态为 UNKNOWN | S6F11 CEID=1002 是否入库 | 调用 `POST /api/simulate/state` 切换状态后检查 `/api/events?category=state` |
| 服务启动即退出 | 依赖缺失 / 端口被占用 | 确认 venv 依赖；更换 `--port` 与 `GATEWAY_DEVICE_PORT` |

**升级路径**：本机演练无法恢复时，保留 uvicorn 日志、`/api/device/status` 输出与 `/api/events?limit=50` 快照，升级给平台/设备接口负责人。

---

## SOP-03 通讯中断与数据补传演练

**目标**：验证「设备断线缓冲 → 网关自动重连 → S6F11 补传 → event_id 去重」。

1. 在页面右上「仿真操作」区点击 **模拟通讯中断**（或 `curl.exe -X POST http://localhost:8000/api/simulate/disconnect`）。
2. 观察 `/api/device/status`：`connected=false`、`connection="OFFLINE"`；看板弹出「HSMS 连接：OFFLINE」。
3. **断线期间**点击 **触发设备报警**（S6F11）或 **触发设备报警（S5F1）**（或 `curl.exe -X POST http://localhost:8000/api/simulate/alarm -H "Content-Type: application/json" -d "{}"` / `-d "{\"channel\":\"s5f1\"}"`）。此时事件进入设备 outbox，`/api/device/status` 的 `outbox_pending` 应增加，网关不应收到新告警。
4. 等待网关按指数退避（初始 0.5s）自动重连；`/api/device/status` 恢复 `ONLINE` 后，检查告警列表：
   ```powershell
   curl.exe -s "http://localhost:8000/api/alarms?limit=20"
   curl.exe -s "http://localhost:8000/api/events?limit=50"
   ```
   **预期**：
   - 断线期间触发的报警出现在 `/api/alarms`（`status=ACTIVE`）；
   - `/api/events` 中对应 `event_id` 仅 1 条（无重复入库）；
   - 看板收到补传后的 `alarm` / `event` 推送。
5. 若补传未发生：检查设备侧 `_established_links` 与 outbox 实现、网关是否处于 ONLINE、`request_timeout` 是否过小导致持续超时。

**演练记录模板**：

| 时间 | 操作 | 断开时长 | 离线事件数 | 补传数量 | 重复数量 | 结论 |
|---|---|---|---|---|---|---|
| | 模拟断线 + 触发报警 | | | | 0 | 通过/失败 |

---

## SOP-04 设备报警处理闭环

**规则**：告警必须按 `ACTIVE → ACKNOWLEDGED → RESOLVED` 严格流转，越级操作返回 409。告警来源支持 `S6F11`（CEID=1001 事件报警）与 `S5F1`（标准报警上报）双通道，统一写入 `alarms` 表按 `ALM-xxxx` 去重。

1. 收到报警（看板或 `/api/alarms`），确认告警信息：`alarm_no` / `alarm_id`、`device_code`、`code`、`severity`。
2. **确认**：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/alarms/ALM-0001/ack
   ```
   **预期**：`status="ACKNOWLEDGED"`，`acked_at` 非空。
3. **处置并解决**（现场仿真处置后可写备注；本接口不接受备注字段，结论可记录在值班记录中）：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/alarms/ALM-0001/resolve
   ```
   **预期**：`status="RESOLVED"`，`resolved_at` 非空。
4. 若先调用 resolve 再 ack：会返回 409 `告警状态不允许从 ACTIVE 变更为 RESOLVED`，按顺序补做确认。
5. **记录与复盘**：记录告警代码、触发时间、确认/解决时间、原因与预防措施；对重复报警（如 `TEMP_OVERTEMP`）评估阈值或仿真参数是否合理。

**常见错误对照**：

| 状态码 | 场景 | 处理 |
|---|---|---|
| 404 | `alarm_id` 不存在（如看板尚未收到补传） | 刷新 `/api/alarms` 获取最新 ID |
| 409 | 状态流转越级或重复操作 | 按 ACTIVE→ACKNOWLEDGED→RESOLVED 顺序执行 |

---

## SOP-05 Recipe 下发与失败处理

1. 确认设备联机：`/api/device/status` → `connected=true`。
2. 在看板「Recipe 下发」输入 Recipe ID 与参数 JSON，或调用接口：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/recipes/download ^
     -H "Content-Type: application/json" ^
     -d "{\"recipe_id\":\"RCP-ETCH-001\",\"params\":{\"time\":\"60\",\"temp\":\"350\"}}"
   ```
   **预期**：HTTP 200，`status="ACCEPTED"`、`ack_code=0`；`/api/recipes` 可查到记录并回显参数。
3. 失败处理：

| 现象 | 原因 | 处置 |
|---|---|---|
| HTTP 503 `设备未联机，无法下发 Recipe` | HSMS 未 ONLINE | 先按 SOP-02 恢复联机 |
| HTTP 504 `设备应答超时（S3F18）` | 设备侧未回 S3F18 / 链路卡死 | 检查日志与连接状态；重试一次仍失败则模拟断线让网关重连 |
| `status="REJECTED"`、`ack_code!=0` | 设备拒绝 Recipe | 核对 Recipe ID 与参数格式，记录设备 ACK 码并升级工艺工程师 |
| 请求 422 | 参数 JSON 不合法 / 缺少 `recipe_id` | 校验 JSON 结构（参数值均为字符串） |

4. 设备侧已接收的 Recipe 可在仿真环境内存 `device.recipes` 中验证（测试或调试时）；生产语义下应核对设备端 Recipe 列表与版本。

---

## SOP-06 模拟设备状态切换

- 状态集合：`RUN`（运行）、`IDLE`（空闲）、`DOWN`（宕机）、`PM`（保养）。
- 操作：看板下拉选择后点击「切换设备状态」，或：
  ```powershell
  curl.exe -X POST http://localhost:8000/api/simulate/state ^
    -H "Content-Type: application/json" -d "{\"state\":\"RUN\"}"
  ```
- 预期：S6F11（CEID=1002）上报，`/api/device/status` 中 `state` 更新，看板卡片颜色变化（RUN 绿 / IDLE 灰 / DOWN 红 / PM 黄）。
- 同一状态重复切换不会产生事件（`set_state` 幂等返回空 `event_id`）。

---

## SOP-07 探活、时钟同步与链路指标巡检

**目标**：确认应用层心跳、设备时钟偏差与 HSMS 链路保活状态正常。

1. 应用层探活（S1F1/S1F2）：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/device/ping
   ```
   **预期**：HTTP 200，`mdln="VIRTUAL-ETCH-01"`、`softrev="SIM-1.0"`、`latency_ms` 为毫秒级非负数。未联机返回 503，超时返回 504（`设备应答超时（S1F2）`）。
2. 设备时间同步（S2F17/S2F18）：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/device/time-sync
   ```
   **预期**：返回 `device_time`、`host_time`、`offset_seconds`；正常偏差接近 0。
3. 查看链路与协议指标：
   ```powershell
   curl.exe -s http://localhost:8000/api/metrics
   ```
   **预期**：
   - `connected=true`；`link.tx_frames / link.rx_frames` 随请求递增；`link.timeouts` 正常为 0；
   - `linktest_count` 按 `GATEWAY_LINKTEST_INTERVAL` 周期增长，`linktest_failures=0`；
   - `heartbeat_count` 按 `GATEWAY_HEARTBEAT_INTERVAL` 增长，`heartbeat_failures=0`；
   - `backfill_duplicates` 仅在重复补传时增长；`last_error` 为空。
4. S5F1 标准报警通道验证：
   ```powershell
   curl.exe -X POST http://localhost:8000/api/simulate/alarm ^
     -H "Content-Type: application/json" -d "{\"code\":\"TEMP_OVERTEMP\",\"channel\":\"s5f1\"}"
   ```
   **预期**：`/api/alarms` 新增 `ALM-xxxx`（与 S6F11 共用告警表去重）；`/api/events?category=alarm` 中 `event_id="S5F1-ALM-xxxx"`、`fields.CHANNEL="S5F1"`；看板「告警闭环」可见。

### 指标异常排查对照

| 现象 | 优先检查 | 处置 |
|---|---|---|
| `last_ping_latency_ms` 持续很大 / 超时 504 | 设备进程是否卡死、事件循环是否被阻塞 | 查 uvicorn 日志；观察 `/api/metrics` 的 `link.timeouts`；必要时模拟断线触发重连 |
| `clock_offset_seconds` 绝对值很大（如 >60s） | 虚拟设备 `clock_offset_seconds` 仿真偏差、主机时区/时间同步 | 检查主机 NTP（`timedatectl`）；演示场景确认是否为故意注入的时钟偏差 |
| `linktest_failures` 增长且反复重连 | 网络抖动、设备端口不监听、代理/防火墙超时 | 按 SOP-02 排查；确认 `GATEWAY_LINKTEST_INTERVAL` 与 `GATEWAY_REQUEST_TIMEOUT` 搭配合理 |
| `heartbeat_failures` 增长但链路仍 ONLINE | 设备未响应 S1F1/S2F17（应用层卡死）、超时过短 | 查设备侧日志与 `last_error`；Linktest 正常而心跳失败说明主机端口问题，评估重启服务 |
| `backfill_duplicates` 持续增长 | 设备侧反复重发未确认事件（ACK 未收到） | 检查 S6F12/S5F2 回包与设备 outbox 清理逻辑，确认事件 `event_id` 幂等生效 |
| `outbox_pending` 长期 >0 | 断线中或设备侧未收到 ACK | 查看连接状态；重连后应自动回落到 0，否则检查 sender 任务 |

---

## SOP-08 值班检查清单与交接

### 每日 / 每次演示前检查清单

- [ ] 服务进程存活，`/api/health` 返回 `ok`
- [ ] `/api/device/status` 为 `ONLINE`，设备型号与软件版本正确
- [ ] 看板 WS 已连接，无控制台报错
- [ ] `/api/events` 有近期状态事件，SQLite 无异常写入错误
- [ ] 告警闭环演练一次（ACTIVE→ACK→RESOLVED）通过（S6F11 与 S5F1 通道各验一次）
- [ ] 断线补传演练一次通过（离线事件 1 条、补传 1 条、重复 0 条）
- [ ] Recipe 下发一次成功（ACCEPTED / ACK=0）
- [ ] `/api/metrics`：`linktest_count`/`heartbeat_count` 增长、`last_error` 为空、时钟偏差在可接受范围
- [ ] 记录：异常现象、日志片段、处置人、时间

### 交接 / 记录模板

```
日期：            值班人：
服务状态：        HSMS 联机状态：        最近错误：
Linktest / 心跳：        时钟偏差：        outbox 待补传：
未闭环告警：      （alarm_id / code / severity / 状态）
本次演练：        断线补传 □通过 □失败    Recipe 下发 □通过 □失败
遗留问题与升级：
```
