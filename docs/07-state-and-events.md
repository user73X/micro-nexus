# 07 状态与事件

> 状态：设计基线 v1.0，2026-11-30  
> 相关文档：[05 能力模型](05-capability-model.md) · [06 调度与规则](06-scheduling-and-rules.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [16 设计决策](16-decisions.md)

本文定义两套彼此独立的数据设施：

- **状态（state）**：模块私有的 namespaced JSON 持久化。按模块隔离，只有 owner 模块可写；状态不是跨模块契约，跨模块数据交换一律走能力（ADR-015）。
- **事件（event）**：带统一信封的 JSON 通知。事件用于触发规则和 UI 告警，不是强契约；payload 只做 JSON/大小校验，不做 JSON Schema 强校验（ADR-016）。

两者都不替代能力。需要稳定契约的数据交换使用能力；需要模块自己记住的缓存/检查点使用状态；需要“发生了什么”的通知使用事件。

```text
 模块 invoke 期间 ──state.set/get──▶ module_state（按 module_id 隔离）
 规则 action ──────state.set/get──▶ rule_state（按 rule_id 隔离，见 2.7）

 模块 emit ─────────┐
 HTTP ingress ──────┼──▶ 事件队列 ──▶ events（append-only, seq）──▶ 规则匹配 ──▶ job
 system ────────────┘
```

## 1. 状态：范围与所有权

状态只有两个作用域：

| 作用域 | owner | 访问方式 | 用途 |
|---|---|---|---|
| 模块状态 | `module_id` | 模块通过 stdio `state.*`；管理员只读/清理 | 缓存、检查点、增量游标、模块私有配置快照 |
| 规则状态 | `rule_id` | 规则 `state.get`/`state.set`；管理员只读/清理 | 规则跨运行记忆，如 last_seen、last_success |

规则状态是内核自有设施，不是模块状态；规则动作不能读写任何模块的命名空间，模块也不能访问规则状态。这样既支持规则持久化少量上下文，又不破坏“状态是模块私有”的边界。

状态不是契约：

- 不注册、不发布、不参与能力目录。
- 不做 JSON Schema 校验；只校验 JSON 合法性、大小、键格式、配额。
- 不做跨模块读取。e-ink 模块要展示 todo，应该调用 todo 模块提供的 `todo.a.snapshot` 之类的能力，而不是读取 todo 模块的 `module_state`。
- 不承诺字段稳定性；模块应把结构版本写进 value（例如 `{"schema_version":1,...}`），自行处理升级。
- 管理员只能读和清理，不能替模块写，避免形成“管理员后门契约”。

## 2. 模块状态

### 2.1 数据模型

唯一键：`(module_id, namespace, key)`。

| 字段 | 说明 |
|---|---|
| `module_id` | owner 模块 id；由中枢从进程上下文注入，模块不能指定别的模块 |
| `namespace` | 模块自定义命名空间，`[a-z0-9_-]{1,64}`；建议按用途划分，如 `cache`、`checkpoint` |
| `key` | `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$` |
| `value` | 任意合法 JSON 值；序列化后 UTF-8 不超过 1 MiB |
| `version` | 从 1 开始，每次写入 +1 |
| `updated_at` | 最近写入时间（UTC） |
| `expires_at` | 可选；`ttl_seconds` 写入时计算，过期读取视为不存在 |

- 单模块配额默认 **100 MB / 10,000 keys**，可在设置中调整；按 value 的 UTF-8 字节数计。
- 超出配额时 `state.set` 返回 `state_quota_exceeded`；模块应清理或降级，不应无限重试。
- 单值超过 1 MiB 返回 `state_value_too_large`。
- 键/命名空间非法返回 `state_invalid_key`。
- 不提供 CAS/事务；需要并发控制的模块应在自己的 value 里带版本并在业务层处理。

### 2.2 协议操作

模块通过 stdio 协议调用（见 [04 运行协议](04-runtime-protocol.md)）：

#### `state.set`

```json
{"v":1,"type":"request","id":"mod-7","method":"state.set","params":{
  "namespace":"cache","key":"todo:last_snapshot","value":{"items":[],"fetched_at":"..."},"ttl_seconds":300
}}
```

成功：

```json
{"v":1,"type":"response","id":"mod-7","ok":true,"result":{"version":4,"updated_at":"2026-11-30T12:00:00Z"}}
```

- `ttl_seconds` 可选，整数 60–2592000（30 天）；省略或 `null` 表示不过期。
- `module_id` 不在参数里，由中枢注入。

#### `state.get`

```json
{"v":1,"type":"request","id":"mod-8","method":"state.get","params":{
  "namespace":"cache","key":"todo:last_snapshot"
}}
```

成功：

```json
{"v":1,"type":"response","id":"mod-8","ok":true,"result":{
  "found":true,"value":{"items":[],"fetched_at":"..."},"version":4,"updated_at":"2026-11-30T12:00:00Z"
}}
```

不存在或已过期：`{"found":false,"value":null,"version":0,"updated_at":null}`，不返回错误。模块据此判断首次运行/缓存失效。

#### `state.delete`

```json
{"v":1,"type":"request","id":"mod-9","method":"state.delete","params":{
  "namespace":"cache","key":"todo:last_snapshot"
}}
```

成功：`{"deleted":true}`；不存在时 `{"deleted":false}`。删除是幂等的。

#### 状态错误码

| 错误码 | 场景 |
|---|---|
| `state_invalid_key` | namespace/key 格式非法 |
| `state_value_too_large` | 单值超过 1 MiB |
| `state_quota_exceeded` | 模块总大小或 key 数超限 |
| `state_forbidden` | 试图访问其他模块作用域（正常协议下不会发生） |
| `storage_full` | 磁盘/数据库达到上限，暂时拒绝写入 |

### 2.3 生命周期与清理

- 模块禁用：状态保留；重新启用后继续使用。
- 模块移除：状态默认保留，便于重装恢复；管理员可在“状态”页面确认后清理。
- TTL：读取时惰性判断；过期键由每日清理任务物理删除。
- 每日清理：删除过期键；检查配额；记录 `state.quota_exceeded` 系统事件。
- 磁盘保护：数据库达到上限时，状态写入返回 `storage_full`；不自动删除未过期数据。
- 管理员清理：可按模块/命名空间/前缀/过期状态删除；删除不可恢复，UI 必须二次确认。

### 2.4 管理 API

管理 API 只读 + 清理，不提供写入。详细鉴权见 [08 API 与鉴权](08-api-and-auth.md)。

```text
GET    /api/v1/state?module_id=eink-gw&namespace=cache&prefix=todo:&limit=50&offset=0
GET    /api/v1/state/{module_id}/{namespace}/{key}
DELETE /api/v1/state/{module_id}/{namespace}/{key}
POST   /api/v1/state/cleanup        # 管理员触发；可带 module_id / expired_only
```

- 列表返回 key、大小、版本、updated_at、expires_at，不返回 value；详情返回 value。
- 管理员不能修改 value；只能删除。
- 规则状态在管理 UI 中单独展示；v1 不单独暴露 rule-state HTTP 端点，管理员通过 `/ui/state` 查看，不混入模块状态。

### 2.5 示例

**模块缓存（TTL）**：todo 模块把上游 API 的最近结果缓存 5 分钟，避免每次调用都打上游。

```json
{"namespace":"cache","key":"todo:last_snapshot","ttl_seconds":300,
 "value":{"schema_version":1,"items":[],"fetched_at":"2026-11-30T12:00:00Z"}}
```

**检查点**：同步模块记录最后处理的游标，崩溃后从游标继续。

```json
{"namespace":"checkpoint","key":"sync:cursor","value":{"schema_version":1,"cursor":"2026-11-30T11:59:00Z"}}
```

**反例**：e-ink 模块需要 todo 数据时，不应读取 todo 模块的 `module_state`，而应调用 todo 能力：

```text
e-ink 模块 ──call("todo.a.snapshot", {...})──▶ 中枢 ──invoke──▶ todo 模块
```

状态是模块自己的实现细节，不是对外接口；能力才是。

### 2.6 规则局部状态

规则 `state.get`/`state.set` 使用独立的 `rule_state`，按 `rule_id` 隔离：

- 单值上限 64 KiB；单规则最多 1000 键 / 10 MB。
- 键格式 `[A-Za-z0-9._:-]{1,128}`；以 `__` 开头的键保留给调度器（如 `__scheduler.last_scheduled_for`），规则表达式不可访问。
- 规则删除时级联删除；规则禁用时保留。
- 状态值不参与能力 schema，不作为跨规则/跨模块契约。
- 详细 action 语义见 [06 调度与规则](06-scheduling-and-rules.md) 4.4。

规则状态让规则能记住少量上下文，但不应把它当数据库用。需要共享数据时，应定义能力或使用模块状态 + 能力。

## 3. 事件：定位与信封

### 3.1 事件不是强契约

事件用于“通知发生了什么”，不是稳定数据接口：

- 事件类型不注册、不冻结、不校验 JSON Schema；只做 JSON 合法性、大小、类型名格式校验。
- 消费者必须容忍字段缺失/新增；不要把事件当能力返回值使用。
- 需要稳定字段/强校验的数据交换，使用能力。
- 事件保留 30 天；规则触发是 at-most-once；崩溃可能丢失一次触发，v1 不重放（ADR-016）。

### 3.2 信封

```json
{
  "id": "evt_01J...",
  "source": "eink-gw",
  "type": "eink.status.changed",
  "occurred_at": "2026-11-30T20:00:00+08:00",
  "received_at": "2026-11-30T20:00:01+08:00",
  "payload": {"device_id":"desk","page_hash":"abc123","refresh_status":"success"},
  "trace_id": "tr_..."
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 中枢分配，`evt_` + ULID/UUID；全局唯一 |
| `source` | 是 | 模块 id、ingress source 名、`system`、`rule:<rule_id>` |
| `type` | 是 | `domain.action` 小写点分格式，至少两段；不注册 |
| `occurred_at` | 是 | 事件发生时间，RFC3339；来源可提供，否则用 received_at |
| `received_at` | 是 | 中枢接收时间，RFC3339 |
| `payload` | 是 | JSON 对象；序列化后 ≤ 256 KiB |
| `trace_id` | 否 | 关联 trace；ingress 可带，模块 `emit` 可带 |

类型名格式：`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`。示例：

- 模块事件：`eink.status.changed`、`todo.list.updated`、`ha.state_changed`。
- 规则事件：`rule.morning_refresh.completed`。
- 系统事件：`module.degraded`、`capability.unbound`、`job.failed`、`rule.catch_up_skipped`、`state.quota_exceeded`、`storage.warning`。

### 3.3 事件来源

| source | 产生方式 | 说明 |
|---|---|---|
| 模块 id | 模块 `emit` | 中枢补 `id`/`source`/`received_at`；模块只发 `type`/`occurred_at`/`payload`/`trace_id` |
| ingress source | `POST /api/v1/ingress/{source}` | 外部系统 HTTP 推送；token scope 绑定 source |
| `system` | 内核 | 模块生命周期、能力绑定、job 失败、存储告警等 |
| `rule:<id>` | 规则 `emit` | 规则产生的事件；默认不触发规则（防自触发） |

**规则事件不触发规则**：事件匹配器跳过 `source` 以 `rule:` 开头的事件。这样规则之间不会因为 `emit` 形成隐式级联；需要规则链时，用能力调用显式编排。系统事件仍可触发规则，用于告警/补偿，但应避免在系统事件规则里做可能再次失败的重动作，v1 没有完整的级联环检测。

## 4. 事件 ingress

外部系统（HA、CI、脚本、设备网关）通过 HTTP 推送事件。

### 4.1 端点

```text
POST /api/v1/ingress/{source}
Authorization: Bearer nx_...
Content-Type: application/json
```

请求体：

```json
{
  "type": "eink.status.changed",
  "occurred_at": "2026-11-30T20:00:00+08:00",
  "payload": {"device_id":"desk","page_hash":"abc123","refresh_status":"success"},
  "trace_id": "tr_optional"
}
```

成功：

```json
HTTP/1.1 202 Accepted
{"event_id":"evt_...","seq":12345,"received_at":"2026-11-30T20:00:01+08:00"}
```

- `source` 来自路径，必须与 token 的 `event:ingress:<source>` scope 完全匹配。
- 请求体上限 1 MiB；payload 上限 256 KiB；超出 413。
- `occurred_at` 可选；非法格式 400。未来时间不拒绝，但保留原值。
- 事件入队成功并分配 seq 后才返回 202；202 表示已持久化。
- 不提供 idempotency/dedupe：客户端重试可能产生重复事件；需要去重的消费者应在 payload 里带业务唯一键并自行处理。

### 4.2 状态码

| 状态码 | 含义 |
|---|---|
| 202 | 已持久化，返回 event_id/seq |
| 400 | JSON/字段/type 格式错误 |
| 401 | 缺少/无效 token |
| 403 | token 无该 source 的 ingress scope |
| 413 | 请求体或 payload 超限 |
| 429 | 事件队列满或来源限流；带 `Retry-After` |
| 503 | 数据库不可用或磁盘达到上限 |

默认限流：每个 source 60 事件/分钟（按 token+source 维度），可在设置中调整。超出 429。

### 4.3 示例

```bash
curl -X POST http://localhost:8080/api/v1/ingress/eink-gw \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{
    "type":"eink.status.changed",
    "occurred_at":"2026-11-30T20:00:00+08:00",
    "payload":{"device_id":"desk","page_hash":"abc123","refresh_status":"success"}
  }'
```

## 5. 持久化与投递

### 5.1 存储

- `events` 表 append-only；`seq` 是全局单调序号（SQLite 自增），`id` 唯一。
- 保留 30 天；每日清理任务按 `received_at` 删除过期事件。清理不改变剩余事件的 seq。
- payload 以 JSON 文本存储；另存 ≤1 KiB 摘要供列表/搜索，不建 payload 索引。
- 事件写入与规则匹配在同一进程内完成；匹配顺序按 `seq` 升序。

### 5.2 投递语义

v1 是 **at-most-once 触发**：

1. 事件持久化，分配 seq。
2. 事件进入内存匹配队列。
3. 匹配器按 seq 处理，对每个 event 触发规则各一次。
4. 匹配成功的规则创建 job；job 一旦创建就是持久的。
5. 如果进程在“事件已持久化、job 尚未创建”之间崩溃，这次触发丢失；重启后不扫描旧事件，不重放。
6. 如果 job 已创建后崩溃，job 按 [06 调度与规则](06-scheduling-and-rules.md) 恢复，不会因事件重放而重复创建。

因此：**事件是通知，不是可靠消息队列**。对可靠性要求高的数据交换走能力或模块状态。

### 5.3 背压

- 内存事件队列上限 10000；其中系统事件直写、不占普通队列。
- ingress 在队列满时返回 429（带 `Retry-After`），不阻塞 HTTP 线程。
- 模块 `emit` 是 fire-and-forget：中枢通过暂停读取 stdout 造成 pipe 背压；模块写阻塞会拖慢其当前调用，超过 step 超时则调用失败。模块应自行限流，不要在高频循环里无界 emit。
- 队列持续满时记录 `event.queue_full` 日志/指标；不丢已有持久化事件。
- 数据库达到磁盘上限时，ingress 返回 503；模块 `emit` 失败并记录错误，当前调用可按提供者策略失败。

### 5.4 事件匹配

规则 event 触发器（见 06）：

- `source` 可选，精确匹配；`event_type` 必填，精确匹配。
- 规则级/step 级 `when` 可引用 `event.payload.*`。
- 不支持通配符、正则、JSONPath、事件 schema 匹配。
- `source` 以 `rule:` 开头的事件默认跳过（防规则自触发）。
- 系统事件（source=`system`）可以匹配，用于告警/补偿；注意不要形成“失败→规则→再失败”的循环，v1 依赖规则作者约束和 job 并发/队列上限兜底。
- 匹配到但 `when=false` 的规则创建 `skipped` job（可审计）；并发跳过同样创建 `skipped` job。

### 5.5 安全与审计

- ingress 必须使用 bearer token，scope `event:ingress:<source>`；不接受匿名写入。
- token 只能写自己 scope 的 source；不能跨 source。
- 事件记录 `ingress_token_id`（哈希后的 token id，不是明文），用于审计。
- 管理员可在 UI/API 查询事件；外部 token 默认不能读事件列表。
- 事件 payload 可能含敏感数据；v1 不对事件内容加密，数据库文件权限和磁盘加密由部署负责；保留 30 天后清理。
- 速率限制、请求大小、队列上限共同防止事件洪泛。

### 5.6 查询与展示

- `GET /api/v1/events`：管理员/会话；按 `source`、`type`、`since`、`until`、`trace_id` 过滤，`after_seq` 游标 + `limit` 分页。
- `GET /api/v1/events/{id}`：详情。
- UI 事件页展示 seq、时间、source、type、trace、payload；可跳转到 trace 关联的 job/能力调用。
- SSE 事件流用于 UI 实时刷新（见 [08 API 与鉴权](08-api-and-auth.md)），不是模块订阅；模块仍然只有 `invoke` 一个入口（ADR-010）。
- 没有“事件重放”按钮；未来如加，必须重新评估幂等与副作用。

## 6. 与能力、调度的边界

| 需求 | 正确做法 | 错误做法 |
|---|---|---|
| e-ink 需要 todo 数据 | 调用 todo 能力 | 读 todo 模块的 `module_state` |
| todo 模块缓存上游响应 | 写自己的 `module_state` | 把缓存注册成能力（能力定义冻结，不适合高频变化缓存） |
| 通知 HA 状态变化 | 模块 `emit` 或 ingress → 规则 → HA 能力 | 让 HA 模块订阅事件（v1 不支持） |
| 规则记住上次成功日期 | 规则 `state.get/set` | 写模块状态或建全局表 |
| 跨模块共享配置 | 能力或模块各自配置 | 读对方状态 |
| 可靠传递数据 | 能力调用（同步/异步 job） | 依赖事件不丢 |

## 7. v1 限制与未来扩展

v1 明确不做：

- 事件 JSON Schema 强校验/事件类型注册表。
- 事件重放、精确一次、去重、持久订阅、模块事件订阅。
- 通配符/正则事件匹配、事件内容路由。
- 状态跨模块读取、状态 schema 校验、状态事务/CAS。
- 规则状态与模块状态互通。
- 事件加密或字段级脱敏。

未来可以考虑：

- 可选的事件 schema 注册（仍不作为能力级强契约）。
- 事件去重键、重放窗口、持久投递。
- 状态 TTL 策略更细、配额告警、导出/导入。
- 模块状态加密或按模块密钥隔离。
