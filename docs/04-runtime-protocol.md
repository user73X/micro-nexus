# 04 运行协议

> **状态**：设计基线 v1.0（2026-11-30）
> **相关文档**：[README](../README.md) · [02-系统架构](02-architecture.md) · [03-模块契约](03-module-contract.md) · [05-能力模型](05-capability-model.md) · [16-设计决策](16-decisions.md)

## 1. 范围与总则

本文档定义中枢（Hub）与模块子进程之间的运行协议：传输、信封、方法、握手、调用、取消、生命周期、错误码、日志与 SDK 职责。

总则：

- 一个模块实例一个子进程；Hub 是父进程，模块是子进程。
- 通信只走 stdin/stdout；不使用 HTTP、Unix socket、共享内存或文件轮询。
- 双向消息：Hub 可以 `invoke` 模块；模块可以在处理 `invoke` 时 `call` 其它能力。
- 模块只有 `invoke` 一个入口；**没有 `subscribe`**，事件由模块 `emit`，消费由规则引擎转成能力调用。
- 协议版本 `v=1`；manifest 的 `protocol` 必须为 `1`。
- 所有载荷是 JSON；二进制/大对象走引用，不进入协议。
- stdout 只走协议；日志走 stderr。

## 2. 传输与分帧

### 2.1 JSON Lines

- 编码：UTF-8，无 BOM。
- 一行一个 JSON 对象；行分隔符 `\n`；不允许跨行 pretty-print。
- 每个对象序列化后必须 ≤ **1 MiB**；超过上限视为协议错误，Hub 可终止模块。
- 模块写出每行后必须 flush；不要缓冲到进程退出。
- 不接受 `NaN`/`Infinity`；数字、字符串、布尔、null、数组、对象按标准 JSON。
- 不支持注释、尾随逗号、多文档。

### 2.2 stdout / stderr

| 流 | 用途 | 约束 |
|---|---|---|
| stdout | 协议消息 | 只能输出协议 JSON；任何调试输出都会破坏协议 |
| stderr | 日志 | 推荐一行一个 JSON 对象（`level`/`message`/`fields`）；也接受纯文本；内核按模块 ID 采集并限流 |

- 日志限流：默认 1000 行/分钟/模块；超限采样并记录告警，避免日志打爆磁盘。
- 模块不得把 secrets 写入 stdout/stderr。
- Hub 不解析模块的私有日志格式；只做采集、截断、展示。

### 2.3 进程环境

Hub 拉起模块时：

- 使用 manifest 的 `runtime` 配置（`command` 或 `entry` + `venv`）、`cwd`、`env`。
- 不经过 shell；argv 按字面传递，不做变量展开/管道/重定向。
- 为模块建立新的进程组/会话，便于超时杀整棵进程树。
- 额外注入只读环境变量：`NEXUS_MODULE_ID`、`NEXUS_PROTOCOL=1`、`NEXUS_DATA_DIR`。manifest 的 `env` 不得覆盖 `NEXUS_` 前缀。
- 配置和 secrets 不走环境变量，只通过 `init` 消息注入。
- stdout/stderr 使用管道；Hub 持续读取，避免管道写满导致模块阻塞。

## 3. 信封

### 3.1 字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `v` | integer | 协议版本；v1 固定 `1` |
| `type` | string | `request`、`response`、`notification` |
| `id` | string | 请求/响应关联 ID；notification 无 `id` |
| `method` | string | request/notification 的方法名 |
| `params` | object | 方法参数；可为空对象 |
| `ok` | boolean | response 专用；成功为 `true` |
| `result` | any | response 成功时的结果 |
| `error` | object | response 失败时的错误 |

### 3.2 示例

请求：

```json
{"v":1,"type":"request","id":"hub-17","method":"invoke","params":{"capability":"workday.a.is_workday","input":{"date":"2026-11-30"},"timeout_ms":10000,"trace_id":"9f1c..."}}
```

成功响应：

```json
{"v":1,"type":"response","id":"hub-17","ok":true,"result":{"date":"2026-11-30","is_workday":true,"day_type":"workday"}}
```

失败响应：

```json
{"v":1,"type":"response","id":"hub-17","ok":false,"error":{"code":"no_provider","message":"capability has no provider","retryable":false,"details":{"capability":"workday.a.is_workday"}}}
```

通知：

```json
{"v":1,"type":"notification","method":"progress","params":{"id":"hub-17","percent":50,"message":"rendering"}}
```

模块发起的调用：

```json
{"v":1,"type":"request","id":"mod-3","method":"call","params":{"capability":"workday.a.is_workday","input":{"date":"2026-11-30"},"timeout_ms":8000,"trace_id":"9f1c..."}}
```

事件：

```json
{"v":1,"type":"notification","method":"emit","params":{"event":{"type":"mqtt.message","occurred_at":"2026-11-30T21:00:00+08:00","payload":{"topic":"home/door","value":"on"}}}}
```

### 3.3 ID 规则

- 每个方向独立编号，建议 `hub-<n>` / `mod-<n>`；也允许 UUID。
- 在同一个方向上，未完成的请求 ID 不得复用。
- 响应必须复用对应请求的 `id`。
- notification 不带 `id`，也不接受响应。

### 3.4 错误对象

```json
{
  "code": "provider_unavailable",
  "message": "provider is starting",
  "retryable": true,
  "details": {
    "capability": "workday.a.is_workday",
    "provider_state": "starting"
  }
}
```

- `code`：稳定字符串错误码；见第 9 节。
- `message`：人类可读，不保证稳定；调用方不要解析。
- `retryable`：Hub/模块给出的建议；调用方仍可自行决定。
- `details`：可选 JSON 对象；可包含 `capability`、`provider_state`、`module_code` 等。

## 4. Hub → 模块

### 4.1 方法总表

| method | 类型 | 用途 | 超时 |
|---|---|---|---|
| `init` | request | 初始化模块，注入配置/密钥/数据目录 | `runtime.startup_timeout_ms`（默认 10s） |
| `invoke` | request | 调用模块提供的某个能力 | 能力/调用方 deadline（默认 30s） |
| `cancel` | notification | 取消正在执行的 `invoke` | 2s 宽限后强杀 |
| `ping` | request | resident 健康检查 | 5s |
| `shutdown` | request | 优雅关闭模块进程 | 3s 后强杀 |

### 4.2 init

请求参数：

```json
{
  "protocol": 1,
  "module_id": "workday-a",
  "config": {"region": "CN"},
  "secrets": {"HOLIDAY_API_TOKEN": "<injected>"},
  "data_dir": "/data/modules/workday-a",
  "timezone": "Asia/Shanghai",
  "locale": "zh-CN",
  "log_level": "info"
}
```

响应结果：

```json
{
  "protocol": 1,
  "module_id": "workday-a",
  "version": "1.0.0",
  "capabilities": ["workday.a.is_workday"]
}
```

规则：

- `config` 已由 Hub 用 `config.schema` 校验；没有配置时为 `{}`。
- `secrets` 只包含 manifest 声明且已配置的值；缺少必需密钥时 Hub 不会发送 `init`，直接 `secret_missing`。
- `data_dir` 由 Hub 创建并注入；模块只应写这个目录。
- 模块必须在 `startup_timeout_ms` 内返回响应。
- `capabilities` 必须与 manifest 的 `provides` 名称集合一致（顺序无关）；不一致时 Hub 终止进程，标记 `capability_mismatch`。
- `protocol`/`module_id` 不一致时终止，标记 `protocol_mismatch`/`manifest_invalid`。
- 模块在返回 `init` 响应之前，不得发送 `call`/`emit`/`progress`；只能返回响应。

### 4.3 invoke

请求参数：

```json
{
  "capability": "workday.a.is_workday",
  "input": {"date": "2026-11-30"},
  "timeout_ms": 10000,
  "trace_id": "9f1c..."
}
```

- `timeout_ms` 是 Hub 计算后的**剩余预算**：能力超时、调用方 deadline、默认超时的最小值；已扣除排队/冷启动时间。
- `trace_id` 由 Hub 生成并沿调用链传播；模块 SDK 应自动带入后续 `call`。
- 模块一次只处理一个 `invoke`（v1 并发 1）；Hub 不会并发发送。
- 模块可以在处理期间发送 `progress` 通知（可选）；最终必须返回 `ok:true` 或 `ok:false`。
- 模块返回的输出由 Hub 用能力输出 schema 校验；不合法时调用方收到 `invalid_output`。
- 模块自己的业务错误用 `ok:false` 返回；Hub 会包装为 `provider_error`，并在 `details` 中保留模块错误码/消息。

### 4.4 cancel

```json
{"v":1,"type":"notification","method":"cancel","params":{"id":"hub-17","reason":"timeout"}}
```

- `id` 是被取消的 `invoke` 请求 ID。
- 模块应尽快停止工作，并对原 `invoke` 返回 `ok:false`、`error.code="cancelled"`。
- Hub 等待 2s；仍未结束则终止进程（on_demand）或重启进程（resident）。
- 取消是“尽力而为”；模块可以在安全点停止，但不应无限忽略。

### 4.5 ping

```json
{"v":1,"type":"request","id":"hub-31","method":"ping","params":{}}
```

```json
{"v":1,"type":"response","id":"hub-31","ok":true,"result":{}}
```

- 仅 resident 模块；每 `health.interval_ms`（默认 30s）一次，超时 5s。
- 连续 `health.failures`（默认 3）次失败 → 杀进程并按退避重启。
- on_demand 模块不 ping。

### 4.6 shutdown

```json
{"v":1,"type":"request","id":"hub-41","method":"shutdown","params":{"grace_ms":3000}}
```

```json
{"v":1,"type":"response","id":"hub-41","ok":true,"result":{}}
```

- 模块应停止接收新工作、释放连接、落盘、退出。
- Hub 等待 `grace_ms`（默认 3s）；未退出则杀进程树。
- 触发场景：on_demand 空闲超时、管理员禁用、Hub 优雅关闭、resident 重启前。

## 5. 模块 → Hub

### 5.1 方法总表

| method | 类型 | 用途 | 约束 |
|---|---|---|---|
| `call` | request | 调用另一个已注册能力 | 只能在处理 `invoke` 期间；无 provider 参数 |
| `emit` | notification | 产生事件 | 可在 init 之后任意时刻；Hub 分配 id/source |
| `state.set` | request | 写模块私有状态 | `module_id` 由 Hub 注入；只能写自己的 namespace |
| `state.get` | request | 读模块私有状态 | `module_id` 由 Hub 注入；只能读自己的 namespace |
| `state.delete` | request | 删除模块私有状态 | `module_id` 由 Hub 注入；只能删自己的 namespace；幂等 |
| `capabilities.list` | request | 查询能力目录 | 不返回 provider 身份 |
| `progress` | notification | 上报当前 `invoke` 进度 | 可选、尽力而为 |

没有 `subscribe`、没有 `log`（日志走 stderr）、没有 `invoke`（模块不能反向调用 Hub 的私有方法）。

### 5.2 call

```json
{"v":1,"type":"request","id":"mod-3","method":"call","params":{"capability":"workday.b.is_workday","input":{"date":"2026-11-30"},"timeout_ms":8000,"trace_id":"9f1c..."}}
```

- 只能调用已注册能力；不能指定 provider（能力唯一）。
- 必须在处理某个 `invoke` 期间发送；Hub 用它计算调用深度与环检测。离开 `invoke` 上下文的 `call` 被拒绝（`invalid_request`）。
- `timeout_ms` 是模块剩余预算；Hub 会再与目标能力超时/自身 deadline 取最小值。
- `trace_id` 必须来自当前 `invoke`；SDK 自动填充。模块不得伪造/重置 trace。
- 结果与 `invoke` 相同：输出由 Hub 用目标能力 schema 校验。
- 深度上限 5；同一 trace 中重复的 capability+provider 判定为环（`cycle_detected`）；超深 `depth_exceeded`。
- 模块不得在 `init` 响应之前 `call`；不得自己调用自己（会触发环检测）。

### 5.3 emit

```json
{"v":1,"type":"notification","method":"emit","params":{"event":{"type":"mqtt.message","occurred_at":"2026-11-30T21:00:00+08:00","payload":{"topic":"home/door","value":"on"},"trace_id":"9f1c..."}}}
```

- Hub 分配 `id`、`source`（模块 ID）、`received_at`，补全为标准事件信封。
- `payload` 必须是 JSON 对象，序列化后 ≤ 256 KiB；`type` 为小写点分、至少两段；`occurred_at` 缺省用接收时间。
- 事件保留 30 天；at-most-once；v1 不重放；事件 schema 不是强契约。
- `emit` 是 notification，没有 ack；模块不应依赖“事件一定被规则消费”。需要可靠结果的数据走能力。
- 事件速率受 Hub 背压/限流保护；模块应避免无界刷事件。
- 模块不订阅事件；不要期望收到自己或别人的事件。

### 5.4 state.set / state.get / state.delete

模块状态是**模块私有持久化**，不是跨模块契约。`module_id` 由 Hub 从进程上下文注入；模块在参数里提供自选的 `namespace`，但不能指定其他模块。唯一键是 `(module_id, namespace, key)`。

```json
{"v":1,"type":"request","id":"mod-4","method":"state.set","params":{"namespace":"checkpoint","key":"last_sync","value":{"at":"2026-11-30T21:00:00+08:00","cursor":"abc"},"ttl_seconds":null}}
```

```json
{"v":1,"type":"response","id":"mod-4","ok":true,"result":{"version":7,"updated_at":"2026-11-30T13:00:00Z"}}
```

```json
{"v":1,"type":"request","id":"mod-5","method":"state.get","params":{"namespace":"checkpoint","key":"last_sync"}}
```

```json
{"v":1,"type":"response","id":"mod-5","ok":true,"result":{"value":{"at":"2026-11-30T21:00:00+08:00","cursor":"abc"},"version":7,"updated_at":"2026-11-30T13:00:00Z"}}
```

```json
{"v":1,"type":"request","id":"mod-6","method":"state.delete","params":{"namespace":"checkpoint","key":"last_sync"}}
```

```json
{"v":1,"type":"response","id":"mod-6","ok":true,"result":{"deleted":true}}
```

规则：

- `namespace`：`^[a-z0-9_-]{1,64}$`；模块自定义，例如 `cache`、`checkpoint`。
- `key`：`^[A-Za-z0-9._:-]{1,256}$`。
- `value`：任意合法 JSON；单值序列化后 ≤ 1 MiB。单模块默认配额 100 MB / 10,000 keys（设置可调）。
- `ttl_seconds`：可选，60–2592000（30 天）；省略/null 表示不过期。
- `version`：从 1 开始，每次写入 +1。`state.get` 不存在或已过期时返回 `{"value":null,"version":0,"updated_at":null}`，不是错误。
- `state.delete` 幂等：不存在返回 `deleted:false`。
- 模块只能访问自己的 `(module_id, namespace, key)`；管理员可通过管理 API/UI 只读查看与清理，不能替模块写入。
- 状态没有 schema 强校验；不要用它做跨模块数据交换。跨模块数据走能力。
- `state.*` 通常在 `invoke` 期间调用；resident 模块记录连接状态等场景也可在 `init` 之后调用，但仍限于自己的模块作用域。
- 状态错误码：`state_invalid_key`、`state_value_too_large`、`state_quota_exceeded`、`state_forbidden`、`storage_full`（见第 9 节）。
- TTL、配额、清理、规则局部状态（`rule_state`）等细节见 [07-状态与事件](07-state-and-events.md)。

### 5.5 capabilities.list

```json
{"v":1,"type":"request","id":"mod-7","method":"capabilities.list","params":{}}
```

```json
{
  "v": 1,
  "type": "response",
  "id": "mod-7",
  "ok": true,
  "result": {
    "items": [
      {
        "name": "workday.a.is_workday",
        "status": "active",
        "description": "判断指定日期是否为 A 公司工作日",
        "side_effects": "read",
        "idempotent": true,
        "input_schema": {"type":"object","properties":{"date":{"type":"string","format":"date"}},"additionalProperties":false},
        "output_schema": {"type":"object","properties":{"is_workday":{"type":"boolean"}},"additionalProperties":false}
      }
    ]
  }
}
```

- 返回所有已注册能力（含 `no_provider`/`degraded`），不返回 provider 身份。
- `status`：`active`、`no_provider`、`degraded`、`deprecated`；`deprecated_at` 如存在则一并返回。`deprecated` 不阻止调用：有 provider 时仍可路由，无 provider 时返回 `no_provider`。
- 模块 SDK 可基于此提供 `capability_status(name)` 预检。
- 能力目录可能变化；不要在 `init` 时缓存后永久使用，必要时重新查询。

### 5.6 progress

```json
{"v":1,"type":"notification","method":"progress","params":{"id":"hub-17","percent":40,"message":"fetching calendar"}}
```

- `id` 是当前 `invoke` 的请求 ID；`percent` 0–100 可选；`message` 可选。
- 尽力而为：Hub 可丢弃/采样；不保证送达调用方。
- 仅用于当前 `invoke`；不要用它传业务数据。
- 不替代最终 response；每个 `invoke` 必须有一个 response。

## 6. init 握手时序

```text
Hub                                             Module
 │ spawn(command/entry, cwd, env, pipes)          │
 │ ─────────────────────────────────────────────▶ │
 │ request init {protocol, module_id, config,     │
 │   secrets, data_dir, timezone, locale,         │
 │   log_level}                                   │
 │ ─────────────────────────────────────────────▶ │
 │                                                │ 校验配置、创建资源
 │ ◀───────────────────────────────────────────── │ response {protocol, module_id, version, capabilities}
 │ 比对 manifest / capabilities                    │
 │                                                │
 │ on_demand: request invoke ...                  │
 │ resident:  request ping ...                    │
 │ ◀───────────────────────────────────────────── │ response / notification
 │                                                │
 │ request shutdown {grace_ms}                    │
 │ ─────────────────────────────────────────────▶ │
 │ ◀───────────────────────────────────────────── │ response {}
 │ 等待退出；3s 后杀进程树                          │
```

失败分支：

| 情况 | Hub 行为 |
|---|---|
| `startup_timeout_ms` 内没有 init 响应 | 杀进程，模块启动失败（`startup_failed`） |
| 进程在 init 前退出 | 记录 stderr 尾部，启动失败（`startup_failed`） |
| `protocol` 不匹配 | 杀进程，`protocol_mismatch` |
| `module_id` 不匹配 | 杀进程，`manifest_invalid` |
| capabilities 与 manifest 不一致 | 杀进程，`capability_mismatch` |
| init 返回 `ok:false` | 记录错误，启动失败（`startup_failed`） |
| config/secret 缺失 | Hub 在 spawn 前拒绝，`config_invalid`/`secret_missing` |

## 7. 调用、取消、超时

### 7.1 超时预算

```text
caller deadline（默认 30s，规则/客户端可指定）
   │
   ├─ 排队等待（模块忙/全局子进程满）
   ├─ on_demand 冷启动 + init
   └─ 实际执行
        │
        └─ 剩余 timeout_ms 传给模块
```

- `timeout_ms` 是剩余预算，不是绝对时间。
- 能力 manifest 的 `timeout_ms` 是 provider 提示；Hub 取 `min(caller_deadline, capability_timeout, runtime.call_timeout_ms)`。
- 排队和冷启动都计入调用方 deadline。
- 模块在 `invoke` 中发起的 `call` 使用自己的剩余预算，Hub 再取 min。
- 超时：Hub 发 `cancel`，2s 后杀进程；调用方收到 `timeout`（或 `cancelled`，取决于谁触发）。

### 7.2 取消

| 触发方 | 行为 |
|---|---|
| 调用方取消 | Hub 向 provider 发 `cancel`；等待 2s；未结束则杀进程 |
| 调用超时 | 同上，返回 `timeout` |
| Hub 关闭/禁用模块 | 停止接受新调用；在途调用最多等 3s；然后 `cancel`/杀进程 |
| 模块自己失败 | 返回 `ok:false`；Hub 包装为 `provider_error` 或具体错误 |

- on_demand 模块被取消/超时后通常直接杀掉；下次调用重新拉起。
- resident 模块被取消/超时后可能被杀并重启；在途调用会收到 `cancelled`/`provider_unavailable`。
- 模块应把取消当作正常控制流处理，不要吞掉。

### 7.3 并发与全局上限

- 单模块并发 1：Hub 串行发送 `invoke`；其余调用在 Hub 队列等待。
- 全局最多 4 个模块子进程；达到上限时新调用排队，不杀已有进程。
- 队列等待计入 deadline；等待超时返回 `timeout`。
- 模块在 `invoke` 期间可以发起 `call`，不占用自己的并发槽；但会形成嵌套调用链。
- 深度上限 5；环检测：同一 trace 中 capability+provider 重复出现即拒绝（`cycle_detected`）。

### 7.4 进程与信号

- 每个模块独立进程组；超时/取消时杀整棵进程树（POSIX 进程组，Windows Job/taskkill）。
- 父进程死亡：模块 stdin 收到 EOF，SDK 应立即退出；`tini` 兜底清理孤儿。
- 模块 stdout 管道破裂/写失败：Hub 认为进程异常，按失败处理。
- 模块 stderr 持续输出：Hub 限流，不阻塞主流程。

## 8. 生命周期

### 8.1 on_demand

```text
[stopped]
   │ invoke
   ▼
[starting] ──init fail──▶ [failed]
   │ init ok                 │ next invoke
   ▼                         └──────────────▶ [starting]
[idle]
   │ invoke
   ▼
[busy] ──response/error/cancel──▶ [idle]
   │ idle_timeout_ms / disable / hub stop
   ▼
[stopping] ──exit/3s──▶ [stopped]
```

- 空闲计时从最后一次 `invoke` 结束开始；新 `invoke` 重置。
- 空闲超时：发 `shutdown`，3s 未退则杀。
- 崩溃：当前调用失败；下次 `invoke` 重新拉起。
- 禁用：立即解绑能力（新调用 `no_provider`），等在途调用，再关闭进程。
- 启动失败不改变 enabled 状态；能力仍绑定，调用 `provider_unavailable`，下次可重试。

### 8.2 resident

```text
[stopped] ──enable──▶ [starting] ──init ok──▶ [ready]
                          │ init fail            │ crash / ping 3 次失败
                          ▼                      ▼
                       [backoff] ◀───────────────┘
                          │ attempts < max
                          └──▶ [starting]
                          │ 5 次失败 / 5 分钟
                          ▼
                      [disabled]
[ready] ──disable / hub stop──▶ [stopping] ──exit/3s──▶ [stopped]
```

- 启用时启动；`init` 成功即 ready，开始 ping。
- 崩溃/心跳失败：按 `restart.backoff_ms` 退避重启。
- 失败计数达到 `max_attempts`/窗口 → disabled + `module.degraded` 事件 + UI 告警；解绑能力（变为 `no_provider`）。
- 管理员可手动重新启用。
- resident 没有空闲退出；即使没有调用也保持常驻（事件源需要连接）。

### 8.3 禁用与更新

```text
disable:
  解绑能力（立即）
  → 拒绝新 invoke
  → 等在途调用（最多 3s）
  → shutdown（3s）
  → 杀进程树
  → 状态 disabled；能力定义保留

更新:
  替换模块目录 / 修改 manifest
  → 扫描到 manifest 哈希变化
  → 标记 restart_required（旧进程/旧绑定继续服务）
  → 管理员 disable → enable
  → 新 manifest 生效；schema 不一致则 enable 失败
```

- v1 不做热加载：不监听文件变化，不自动重启，不自动换绑。
- 模块代码变更但 manifest 未变，Hub 无法检测；需管理员主动重启。
- 更新导致能力被移除：旧能力定义保留；下次 enable 不再绑定该能力；能力变为 `no_provider`。

### 8.4 启动失败

- init 超时/进程退出/协议不匹配/capabilities 不匹配：记录 stderr 尾部与错误，标记启动失败。
- on_demand：当前调用失败，进程清理；下次调用重试。
- resident：进入 failed/backoff；达到阈值 disabled + 告警。
- 启动失败不删除能力定义；绑定状态按模块状态保留/解除（见 03）。

## 9. 错误码

### 9.1 调用类

| 错误码 | 含义 | 可重试 | 说明 |
|---|---|---|---|
| `capability_not_found` | 能力从未注册 | 否 | 名字不在能力目录 |
| `no_provider` | 能力已注册但无提供者 | 否 | 模块被禁用/移除；可预检 |
| `provider_unavailable` | 有提供者但当前不可用 | 是 | 启动失败、重启中、未就绪 |
| `invalid_input` | 输入不符合输入 schema | 否 | 调用方修正输入 |
| `invalid_output` | 模块输出不符合输出 schema | 否 | 模块契约违约；连续出现应告警 |
| `timeout` | 超过 deadline | 是 | 排队/冷启动/执行超时 |
| `cancelled` | 调用被取消 | 由调用方决定 | `cancel` 或 Hub 停止 |
| `provider_error` | 模块返回业务错误 | 由 `error.retryable` 决定 | `details` 保留模块错误码 |
| `depth_exceeded` | 调用深度超过 5 | 否 | 设计问题，需拆链 |
| `cycle_detected` | 调用链出现环 | 否 | 同一 trace 中 capability+provider 重复 |

### 9.2 注册/启用类

| 错误码 | 含义 | 说明 |
|---|---|---|
| `manifest_invalid` | manifest 结构/字段/路径非法 | 启用失败 |
| `schema_mismatch` | 能力 schema/语义与已注册不一致 | 启用失败；需新能力名 |
| `capability_conflict` | 能力已有 provider | 启用失败；原 provider 不受影响 |
| `module_id_conflict` | 模块 ID 重复 | 扫描/启用失败 |
| `runtime_invalid` | runtime 配置非法 | 例如 on_demand 带 restart/health、concurrency≠1 |
| `config_invalid` | 配置不符合 config schema | 启用/启动失败 |
| `secret_missing` | 缺少必需密钥 | 启用/启动失败 |

### 9.3 初始化/协议类

| 错误码 | 含义 | 说明 |
|---|---|---|
| `protocol_mismatch` | init 返回协议版本不匹配 | 终止模块 |
| `capability_mismatch` | init 返回能力集合与 manifest 不一致 | 终止模块 |
| `startup_failed` | 启动超时/初始化失败/进程提前退出 | 记录 stderr；按生命周期重试 |
| `invalid_request` | 协议消息非法或上下文不允许 | 例如 init 前 call、并行 invoke |
| `protocol_error` | 未知 method/信封格式非法 | 可关闭连接；记录协议错误 |
| `payload_too_large` | 消息超过 1 MiB 或状态值超限 | 拒绝并记录 |

### 9.4 状态/存储类

| 错误码 | 含义 | 说明 |
|---|---|---|
| `state_invalid_key` | namespace/key 格式非法 | 按 07 的格式校验 |
| `state_value_too_large` | 单值超过 1 MiB | 拒绝写入 |
| `state_quota_exceeded` | 模块状态配额超限 | 默认 100 MB / 10,000 keys |
| `state_forbidden` | 试图访问其他模块作用域 | 正常协议下不会发生；记录告警 |
| `storage_full` | 磁盘/数据库达到上限 | 暂时拒绝写入；不自动删除未过期数据 |

补充：

- 错误码是稳定契约；`message` 不是。
- `provider_error` 的 `details` 可包含 `provider_code`、`provider_message`；Hub 不解释业务错误。
- `invalid_output` 连续出现时，Hub 可把模块标记 degraded 并告警；不自动重试。

## 10. 日志、限流、数据目录与 SDK

### 10.1 日志

- 模块日志写 stderr；Hub 按模块 ID 采集、限流、展示。
- 推荐 JSON 行：`{"level":"info","message":"...","fields":{...}}`；纯文本也可。
- 不记录 secrets、完整配置、完整能力输入（可能含敏感数据）。
- 单模块日志限流 1000 行/分钟；超限采样并告警。

### 10.2 数据目录

- `init.data_dir` 默认 `/data/modules/<module-id>`；Hub 负责创建。
- 模块只写该目录；不要写模块代码目录、`/app`、其它模块目录。
- `data_dir` 属于 `/data` 卷，随卷备份；模块数据的一致性由模块自己负责（需要时在调用内落盘）。
- 状态（`state.*`）和 `data_dir` 是两种持久化：状态是 Hub 管理的小型 namespaced JSON；`data_dir` 是模块自己的文件存储。二者都不用于跨模块数据交换。

### 10.3 Python SDK 职责（v1）

官方 Python SDK 至少处理：

- stdin 读取、JSON Lines 分帧、1 MiB 限制、stdout 写出与 flush；
- `init` 分发、能力注册表、`invoke` 分发、`cancel` 协作、`ping`、`shutdown`、stdin EOF；
- `call` / `emit` / `state.set` / `state.get` / `state.delete` / `capabilities.list` / `progress` 的发送与关联；
- `trace_id` 自动传播；`timeout_ms` 自动递减（尽力）；
- 单模块并发 1 的串行化；双向请求的 ID 管理；
- 日志只写 stderr；
- 模块作者只实现能力处理函数与生命周期钩子，不手写信封。

SDK 不应：

- 自动重试有副作用的能力；
- 把 secrets 写日志；
- 在 `init` 完成前发起 `call`；
- 伪造 `trace_id` 或 provider 身份。

协议本身语言无关；v1 只提供 Python SDK，其它语言可直接实现 JSON Lines 协议。

## 11. 协议一致性检查清单

- [ ] manifest `protocol` = 1，所有消息 `v` = 1
- [ ] `init` 在 `startup_timeout_ms` 内返回
- [ ] `init` 的 `module_id`/`protocol`/`capabilities` 与 manifest 一致
- [ ] `init` 前不发送 `call`/`emit`/`progress`
- [ ] stdout 只输出单行 JSON；无调试 print；无 BOM
- [ ] 单行 ≤ 1 MiB；输出 JSON 无 `NaN`/`Infinity`
- [ ] 每个 request 有唯一 `id`；response 复用请求 `id`
- [ ] notification 不带 `id`、不等待响应
- [ ] 同一模块同时只处理 1 个 `invoke`
- [ ] `invoke` 结果符合输出 schema；错误有稳定 `code`
- [ ] 收到 `cancel` 能在 2s 内返回 `cancelled` 或退出
- [ ] resident 能响应 `ping`；失败由 Hub 重启
- [ ] 能处理 `shutdown` 与 stdin EOF
- [ ] `call` 只在 `invoke` 期间发起；`trace_id` 来自当前调用
- [ ] 不指定 provider；不直接连接其它模块
- [ ] `emit` 事件字段完整；不依赖 ack
- [ ] `state.*` 带 `namespace`，但 `module_id` 由 Hub 注入；不能访问其他模块
- [ ] 日志不包含 secrets；日志走 stderr
- [ ] 不写模块代码目录；只写 `data_dir`
- [ ] `capabilities.list` 结果只用于发现，不缓存为永久事实
