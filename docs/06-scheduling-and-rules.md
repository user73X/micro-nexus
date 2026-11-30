# 06 调度与规则

> 状态：设计基线 v1.0，2026-11-30  
> 相关文档：[02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [05 能力模型](05-capability-model.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [09 Web UI](09-web-ui.md) · [10 存储设计](10-storage.md) · [12 可观测性](12-observability.md)

本文定义 micro-nexus 的调度器、任务模型、规则 YAML DSL 和表达式语言。调度器、规则求值、任务队列属于内核，不依赖任何模块存活；规则本身是数据，不是模块。模块只有 `invoke` 一个入口，事件由规则转成能力调用（ADR-010、ADR-017）。

## 1. 范围与原则

- 单中枢实例、单进程调度；不做分布式调度、分布式锁、多主竞争。
- 调度时钟以 1 秒为 tick；cron 使用 5 段表达式，interval 使用 `every` 时长；event 由事件总线驱动；manual 由 API/UI 触发；webhook 先进入内核 ingress 变成事件，再由 event 触发器处理。
- 触发只产生 job；job 由有序的 step 组成；step 的动作是能力调用、规则局部状态读写、事件发射或日志。
- 所有 job、step、attempt、trace、错误都持久化，可查询、重试、取消。
- 规则保存即生成新版本；运行记录绑定 `rule_version`，历史不可变。
- v1 规则只支持顺序步骤，不支持循环、并行、子规则、可视化编排。

## 2. 调度器

### 2.1 运行模型

调度器是内核中的一个 asyncio 循环，固定 1 秒 tick。每个 tick：

1. 计算本 tick 到期的 cron/interval 触发（使用规则自己的时区）。
2. 从事件匹配队列取出已持久化的事件（事件路径见 [07 状态与事件](07-state-and-events.md)）。
3. 取出 manual 触发队列中的请求。
4. 对每个触发执行规则级 `when`、并发策略，然后创建 job 并放入任务队列。
5. 清理/重试/超时检查由同一个循环或独立后台任务完成，不阻塞 tick。

```text
                 ┌─────────────────────────────┐
  cron/interval ─┤                             │
  event ────────▶│  调度器 tick (1s, asyncio)   ├──▶ job 队列 ──▶ worker ──▶ steps
  manual ───────▶│                             │
                 └──────────────┬──────────────┘
                                │
                                ▼
                        SQLite: jobs / job_steps
```

- 单实例由 `/data/nexus.lock` 文件锁保证；第二个中枢进程启动失败。这是单机锁，不是分布式锁。
- 调度器不持有长事务；job 状态更新短事务提交。
- 调度器崩溃后重启：queued/running 的 job 按 [10 存储设计](10-storage.md) 的恢复规则处理，running 视为中断并标记失败，不自动重跑；调度游标来自 `rule_state` 的保留键（见 2.4）。

### 2.2 触发器类型

| 类型 | 字段 | 语义 | 备注 |
|---|---|---|---|
| `cron` | `cron: "0 7 * * *"` | 5 段 cron，按规则时区解释 | 使用 `croniter`；不支持秒级字段 |
| `interval` | `every: "5m"` | 固定间隔；`s/m/h/d` 后缀，最小 1s | 以规则启用/上次调度为基准 |
| `event` | `event_type: "eink.status.changed"`，可选 `source` | 事件持久化后按 `source`/`event_type` 精确匹配 | 不支持通配符/正则 |
| `manual` | 无 | 通过 API/UI 手动触发 | `POST /api/v1/rules/{id}/run` |

- 时区：规则级 `timezone` 覆盖中枢默认时区；中枢默认 `Asia/Shanghai`。存储统一 UTC，展示/计算按规则时区。
- cron 的 DST 边界按 `croniter` 行为处理：不存在的本地时刻跳过并记警告；重复的本地时刻只触发一次。
- interval 的 `every` 解析为秒；最小 1s，最大 365d。不建议小于 10s 的规则。
- event 触发只匹配 `source`/`event_type` 精确值；`source` 省略表示不限来源。规则 `emit` 产生的事件来源为 `rule:<rule_id>`，默认不参与规则触发，避免自触发（见 4.4）。
- 规则 DSL 的 `event_type` 对应事件信封的 `type` 字段；`event.id`/`seq` 由中枢分配。
- manual 触发可以带 `input` 对象，放入 `trigger.input`；cron/interval/event 的 `trigger.input` 为 `null`。

### 2.3 触发到 job

一次触发称为 occurrence。处理顺序：

1. 计算 `trigger` 快照（类型、`scheduled_for`、`fired_at`、`catch_up`、事件 id/seq、manual 输入等）。
2. 评估规则级 `when`（见 4.3）；表达式错误 → job 失败；结果为 false → 创建 `skipped` job，`skip_reason=when_false`。
3. 应用并发策略（见 3.4）；被跳过 → 创建 `skipped` job，`skip_reason=concurrency_skip`。
4. 创建 `queued` job，写入 `trigger_json`、`rule_id`、`rule_version`、`trace_id`。
5. 由 worker 取 job，按顺序执行 steps。

除“catch_up=skip 的补跑”外，每次 occurrence 都留下 job 记录，便于审计。补跑被跳过时只记 `rule.catch_up_skipped` 系统事件，不创建 job。

### 2.4 错过补偿（catch_up）

规则级 `catch_up` 只对 `cron`/`interval` 有效，`event`/`manual` 忽略。

| 值 | 行为 |
|---|---|
| `skip`（默认） | 不补跑；只把调度游标推进到当前时刻，记 `rule.catch_up_skipped` 事件（含错过次数） |
| `once` | 若有错过，补一个 job，对应最近一次错过的 `scheduled_for` |
| `all` | 补最近最多 10 次错过的 occurrence，按时间升序；更早的丢弃并告警 |

- 调度游标存放在 `rule_state` 的保留键 `__scheduler.last_scheduled_for`、`__scheduler.next_due_at` 中；规则表达式不能读写以 `__` 开头的键。
- 规则首次启用、保存新版本、重新启用时，游标重置为当前时刻，不补跑禁用/编辑期间的时间段。
- 中枢停机后的补跑窗口从上次正常 tick 的游标开始；`all` 最多 10 次，避免长时间停机后雪崩。
- 补跑 job 的 `trigger.catch_up=true`，规则可以通过 `${ trigger.catch_up }` 区分。

## 3. 任务模型

### 3.1 job 与 step 状态

job 状态：

```text
queued ──▶ running ──▶ succeeded
   │           ├──────▶ failed
   │           └──────▶ cancelled
   └──────────▶ skipped
```

| 状态 | 含义 |
|---|---|
| `queued` | 已创建，等待 worker |
| `running` | 至少一个 step 开始执行 |
| `succeeded` | 所有非 skipped 的 step 成功，且没有 failed step |
| `failed` | 有 step 失败且未被 `on_error: continue` 吸收，或 job 级错误/超时 |
| `cancelled` | 被 API/UI 或超时取消 |
| `skipped` | 规则级 `when=false` 或并发策略跳过；不执行 step |

step 状态：`pending → running → succeeded | failed | skipped | cancelled`。job 取消时，当前 step 标记 `cancelled`，尚未开始的 step 也标记 `cancelled`。

`on_error: continue` 时，失败的 step 标记 `failed`，后续 step 继续；job 最终仍为 `failed`（表示部分成功），除非管理员手动重试。全部 step 都被跳过时 job 为 `skipped`；至少一个 step 执行且无失败时 job 为 `succeeded`。

### 3.2 job 字段

| 字段 | 说明 |
|---|---|
| `id` | `job_<uuid>`，全局唯一 |
| `kind` | `rule` 或 `invoke`；`invoke` 是 HTTP async 调用产生的单 step job，能力契约本身仍是同步请求/响应，见 [08 API 与鉴权](08-api-and-auth.md) |
| `rule_id` / `rule_version` | 规则 job 绑定发起时的规则版本 |
| `capability_name` | `invoke` job 调用的能力 |
| `status` | 上述 job 状态 |
| `attempt` | job 级重试代数；原始 job 为 1，手动重试生成的新 job 递增 |
| `retry_of` | 手动重试来源 job id，可为空 |
| `trace_id` | 贯穿触发、step、能力调用、事件的追踪 id |
| `trigger_json` | 触发快照 |
| `input_json` | manual/invoke 的输入 |
| `owner_token_id` | `invoke` job 的调用方 token；规则 job 为空 |
| `cancel_requested` | 0/1，取消请求标记 |
| `error_code` / `error_message` | job 级错误 |
| `created_at` / `started_at` / `finished_at` | UTC 时间 |

step 字段：`job_id`、`step_index`、`step_id`（优先用 `as`）、`action_type`、`capability_name`、`status`、`attempt`、`input_json`、`output_json`、`error_code`、`error_message`、`started_at`、`finished_at`、`duration_ms`。

### 3.3 执行语义

- **顺序执行**：step 按 YAML 顺序串行；后一个 step 可以引用前面 step 的 `steps.<as>.output`。
- **调用超时**：每个 step 的 `timeout_ms` 默认 30000，范围 100–300000；job 总超时默认 300000（5 分钟），可在设置中调整，上限 3600000。
- **重试**：step 级 `retry` 只对可重试错误生效；自动重试要求能力 `idempotent: true`。非幂等能力不自动重试，即使配置了 `retry` 也只在第一次失败后停止；规则作者可以显式增加后续补偿 step。
- **重试退避**：`backoff_ms * backoff_factor^(attempt-1)`，上限 `max_backoff_ms`；v1 不加 jitter。
- **可重试错误**：`provider_unavailable`、`timeout`、`provider_error`（带 `retryable=true` 时）。`capability_not_found`、`no_provider`、`invalid_input`、`invalid_output` 不重试。
- **幂等键**：action 可选 `idempotency_key`，模板展开后随 `invoke`/`call` 传给能力提供者；v1 不做中枢侧去重，提供者可以不支持。自动重试仍以 `idempotent` 标记为准。
- **手动重试**：`POST /api/v1/jobs/{id}/retry` 创建新 job，复制原 `rule_id`/`rule_version`/`trigger`/`input`，`attempt+1`、`retry_of=原 job`；从第一个 step 重新执行，不从中断处恢复。原 job 记录保持不变。
- **取消**：queued 直接 `cancelled`；running 设置 `cancel_requested`，向当前 step 的提供者传播 cancel，step 结束后 job 为 `cancelled`；超时按取消处理。
- **中断恢复**：中枢启动时，`running` job 视为中断，标记 `failed`（`error_code=interrupted`），不自动重跑；`queued` job 继续执行。

### 3.4 并发策略

规则级 `concurrency`：

| 值 | 行为 |
|---|---|
| `skip`（默认） | 同一规则已有 running job 时，新触发创建 `skipped` job，`skip_reason=concurrency_skip` |
| `queue` | 新触发排队；同一规则排队上限 10，超出则 skip 并告警 |

全局并发：

- 同时运行的 job 默认上限 4，可在设置中调整。
- job 队列总上限 1000；超出时新触发 skip 并记 `rule.queue_full` 事件。
- 同一规则同时最多 1 个 running job；v1 不支持并行执行同一规则。

### 3.5 上限

| 项 | 默认 | 说明 |
|---|---|---|
| 最大 step 数 | 20 | 规则校验时拒绝 |
| 单 step 超时 | 30000ms | 可在 action 覆盖，最大 300000ms |
| job 总超时 | 300000ms | 设置可调，最大 3600000ms |
| 最大表达式长度 | 4096 字符 | 单个 `${...}` |
| 规则 YAML 大小 | 64 KiB | 保存时校验 |
| catch_up=all 上限 | 10 次 | 更早的丢弃并告警 |
| 同规则排队上限 | 10 | `concurrency: queue` 时 |
| 全局 job 并发 | 4 | 设置可调 |
| 全局 job 队列 | 1000 | 超出 skip |

## 4. 规则 YAML DSL

### 4.1 顶层结构

```yaml
id: morning-eink-refresh
name: 早间墨水屏刷新
description: 工作日 07:00 刷新桌面墨水屏
enabled: true
timezone: Asia/Shanghai

trigger:
  type: cron
  cron: "0 7 * * *"

# 可选：规则级条件；不写表示总是通过
# when: "${ event.payload.to == 'on' }"

concurrency: skip          # skip | queue
catch_up: skip             # skip | once | all
tags: [eink, morning]

actions:
  - type: call
    capability: workday.a.is_workday
    with:
      date: "${ today() }"
    as: workday
    timeout_ms: 10000

  - type: call
    capability: eink.refresh
    when: "${ steps.workday.output.is_workday == true }"
    with:
      device_id: desk
      reason: morning
    as: refresh
    timeout_ms: 60000

  - type: log
    level: info
    message: "eink refresh done: ${ steps.refresh.output.page_hash }"
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 规则 id，`[a-z][a-z0-9-]*`，全局唯一；重命名视为新规则 |
| `name` | 是 | 展示名，中文可用 |
| `description` | 否 | 说明 |
| `enabled` | 否 | 默认 `true`；禁用后不再产生新触发，已有 job 不自动取消 |
| `timezone` | 否 | IANA 时区，默认中枢时区（`Asia/Shanghai`） |
| `trigger` | 是 | 见 4.2 |
| `when` | 否 | 规则级条件表达式，整个值必须是 `${...}`，结果必须是布尔 |
| `concurrency` | 否 | `skip`（默认）/`queue` |
| `catch_up` | 否 | `skip`（默认）/`once`/`all`，仅 cron/interval 有效 |
| `tags` | 否 | 字符串数组，用于 UI 筛选 |
| `actions` | 是 | 1–20 个顺序 step，见 4.4 |

规则解析使用严格 YAML：拒绝未知字段、重复键、类型错误；未知字段视为错误，避免拼写错误被静默忽略。

### 4.2 触发器示例

cron：

```yaml
trigger:
  type: cron
  cron: "0 7 * * *"        # 每天 07:00，规则时区
```

interval：

```yaml
trigger:
  type: interval
  every: "5m"              # 5 分钟；支持 s/m/h/d
```

event：

```yaml
trigger:
  type: event
  source: eink-gw          # 可选；省略表示不限来源
  event_type: eink.status.changed
```

manual：

```yaml
trigger:
  type: manual
```

webhook、MQTT 等外部触发不新增 trigger 类型：先进入内核 ingress（HTTP）或 resident 模块 `emit`，统一变成事件，再由 `event` 触发器消费。

### 4.3 `when` 条件

- `when` 是字符串，整个值必须是一个 `${...}` 表达式；结果必须是布尔，否则视为表达式错误。
- 规则级 `when` 在创建 job 前求值；false → `skipped` job；错误 → `failed` job。
- action 级 `when` 在 step 开始前求值；false → 该 step `skipped`，job 继续；错误 → 该 step `failed`，按 `on_error` 处理。
- 规则级 `when` 可引用 `trigger.*`、`rule.*`、`job.*`（job 尚未创建时为预分配值）；event 触发还可引用 `event.*`。
- step 级 `when` 还可引用前面已执行 step 的 `steps.<as>.*`。
- 非 event 触发器引用 `event.*` 是校验错误，而不是运行时 null。

示例：

```yaml
when: "${ event.payload.to == 'on' && event.source == 'ha' }"
```

### 4.4 动作

所有 action 的公共字段：

| 字段 | 说明 |
|---|---|
| `type` | `call` / `state.get` / `state.set` / `emit` / `log` |
| `when` | 可选条件表达式；false 则跳过该 step |
| `as` | 可选 step id；`[a-z][a-z0-9_]*`，规则内唯一；后续用 `steps.<as>.output` 引用 |
| `timeout_ms` | 可选，默认 30000，最大 300000 |
| `retry` | 可选，见下 |
| `on_error` | `fail`（默认）/`continue` |
| `idempotency_key` | 可选，仅 `call`，模板字符串；透传给能力 |

`retry` 结构：

```yaml
retry:
  max_attempts: 3          # 总尝试次数，含第一次；默认 1，最大 5
  backoff_ms: 1000         # 首次退避
  backoff_factor: 2        # 退避倍数
  max_backoff_ms: 30000    # 退避上限
```

#### `call`

调用一个已注册的能力。调用方只写能力名，不写提供者；物理上经中枢路由（ADR-009）。

```yaml
- type: call
  capability: workday.a.is_workday
  with:
    date: "${ today() }"
  as: workday
  timeout_ms: 10000
  retry: { max_attempts: 2, backoff_ms: 1000 }
```

- `capability` 必须是注册表中存在的名字；不存在 → 校验错误。
- 能力已注册但无提供者 → 保存时告警，运行时 `no_provider`。
- `with` 是对象；值可以是字面量或含 `${...}` 的模板；整个 YAML 值会作为能力输入，按 input schema 校验。
- `as` 指定的 step 输出放入 `steps.<as>.output`。

#### `state.get`

读取**规则局部状态**，不是模块状态。规则状态以 `rule_id` 隔离，由内核维护；模块命名空间对规则不可见，规则也不能读写模块状态（ADR-015）。

```yaml
- type: state.get
  key: last_refresh_at
  as: last
```

- `key` 必填，`[A-Za-z0-9._:-]{1,128}`；以 `__` 开头的键保留给调度器，规则禁用。
- 不存在时返回 `null`，不报错。
- `as` 可选；设置后可通过 `steps.<as>.output` 引用读取到的值。

#### `state.set`

```yaml
- type: state.set
  key: last_refresh_at
  value: "${ now() }"
```

- 写入规则局部状态；值必须是 JSON 值，序列化后不超过 64 KiB。
- 单规则最多 1000 个键、总计 10 MB；超出返回 `state_quota_exceeded`，step 失败。
- 规则状态不参与能力调用、不作为跨模块契约；只用于规则自身的跨运行记忆（如 last_seen、last_success）。

#### `emit`

发射一个事件，主要用于通知外部消费者/UI，或产生系统层面的业务记录。

```yaml
- type: emit
  event_type: rule.morning_refresh.completed
  payload:
    job_id: "${ job.id }"
    page_hash: "${ steps.refresh.output.page_hash }"
```

- 事件来源固定为 `rule:<rule_id>`；`event_type` 使用 `domain.action` 命名。
- 规则发射的事件默认**不触发规则**（事件匹配器跳过 `source` 以 `rule:` 开头的事件），避免自触发/级联循环。
- payload 是 JSON 对象，序列化后不超过 256 KiB。
- `emit` 是 fire-and-forget：进入事件队列即返回，不等待消费者。

#### `log`

```yaml
- type: log
  level: info              # debug | info | warning | error
  message: "refresh done: ${ steps.refresh.output.page_hash }"
```

- 写入 job/step 日志，不产生事件；用于排障和 UI 展示。
- 不允许记录 secrets；表达式结果可能是敏感数据时由规则作者负责。

### 4.5 step 输出引用

- `steps.<as>.output` 是 step 的原始输出（JSON）。
- `steps.<as>.status` 是该 step 的状态字符串。
- 只能引用当前 step 之前的 step；引用自身或后续 step 是校验错误。
- step 被跳过时，`steps.<as>.output` 为 `null`，`status` 为 `skipped`。
- 不存在的 `steps.<as>` 是校验错误；存在但字段缺失时，路径解析为 `null`（不报错），便于处理可选字段。

示例：

```yaml
- type: call
  capability: eink.refresh
  when: "${ steps.workday.output.is_workday == true }"
  with: { device_id: desk }
  as: refresh
- type: log
  message: "page=${ steps.refresh.output.page_hash }"
```

### 4.6 校验、保存与启用

保存/启用前执行：

1. **YAML 结构校验**：字段类型、必填、未知字段、枚举、正则、大小上限。
2. **触发器校验**：cron 可解析；interval 合法；event_type 格式合法；`catch_up` 只用于 cron/interval；timezone 可解析。
3. **表达式校验**：语法、函数名/参数个数、路径根、`event.*` 仅 event 触发、step 引用顺序、`steps.<as>` 唯一、`__` 状态键禁用、单个表达式长度。
4. **能力存在性**：
   - 能力名未注册 → 校验错误，不能保存/启用。
   - 能力已注册但 `no_provider` → 告警，允许保存/启用，运行时失败。
   - 能力已 deprecated → 告警，允许保存。
5. **AI 辅助**：UI 可以调用一个已注册的 AI 文本生成能力，把自然语言转成候选 YAML、解释规则或给出修改建议；AI 输出必须走同一套校验，不能直接执行、不能自动启用。AI 不在调度执行路径中。

版本规则：

- 每次保存生成新 `version`；旧版本保留，供 job 历史关联。
- `enabled` 是当前版本的状态；禁用只停止新触发，不取消已有 job。
- 保存新版本后，调度游标重置为当前时刻，不补跑编辑期间的时间段。
- 规则软删除：API 标记删除并禁用，历史 job 仍可查询；是否物理清理由保留策略决定。

### 4.7 规则级 AI 辅助的边界

- AI 只生成/解释 YAML，不进入表达式求值、不参与触发、不直接调用能力。
- AI 生成的规则仍由管理员确认保存；保存前必须通过 4.6 的全部校验。
- 审计记录 AI 调用的 trace_id、使用的模型能力名和操作者，便于回看。

## 5. 表达式语言

### 5.1 语法

- 模板写法 `${ ... }`；`$${` 表示字面量 `${`。
- 表达式内只允许：路径、字面量、运算符、括号、内置函数调用。
- 不允许任意代码、`import`、属性访问器、方法调用、赋值、循环、lambda。
- 字符串字面量使用单引号或双引号，支持 JSON 风格转义。
- 字面量：字符串、数字、`true`/`false`/`null`。

### 5.2 路径

| 根 | 可用场景 | 内容 |
|---|---|---|
| `trigger.*` | 全部 | `type`、`scheduled_for`、`fired_at`、`catch_up`、`input`、`occurrence_id` |
| `event.*` | 仅 event 触发 | `id`、`seq`、`source`、`type`、`occurred_at`、`received_at`、`payload`、`trace_id` |
| `rule.*` | 全部 | `id`、`name`、`version`、`tags` |
| `job.*` | 全部（创建前为预分配值） | `id`、`attempt`、`trace_id`、`created_at` |
| `steps.<as>.output` | step 级 | 已执行 step 的输出 |
| `steps.<as>.status` | step 级 | step 状态 |

路径规则：

- 点号访问对象字段；`[n]` 访问数组下标（从 0 开始）。
- 中间字段缺失 → `null`；数组越界 → `null`。
- 根不存在（如拼写错误的 `evnt`）→ 表达式错误。
- 不允许通过路径访问对象的特殊属性（无 `__proto__`、无方法）。

### 5.3 运算符

按优先级从高到低：

| 运算符 | 说明 |
|---|---|
| `!`、一元 `-` | 逻辑非、负数 |
| `*`、`/`、`%` | 数值运算；除零为表达式错误 |
| `+`、`-` | 数值加减；`+` 在两个字符串时做拼接，类型不匹配报错 |
| `<`、`<=`、`>`、`>=` | 数值/字符串比较 |
| `==`、`!=` | 相等/不等；JSON 标量按值比较，数组/对象做深比较 |
| `&&`、`||` | 布尔短路；操作数必须是布尔 |

- 不支持隐式类型转换；类型错误是表达式错误。
- 不支持三元运算符；用 `when` 或 `coalesce` 表达分支。
- 不支持对象/数组字面量；需要构造对象时使用 YAML 的 `with`/`payload` 结构。

### 5.4 内置函数

平台工具是内核内置函数，不是能力（ADR-014）。函数都是纯函数（时间函数读取当前时钟），无副作用、无网络、无文件访问。

| 函数 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `now` | `now()` | string | 当前时间，RFC3339 带规则时区偏移 |
| `today` | `today()` | string | 当前日期 `YYYY-MM-DD`，规则时区 |
| `weekday` | `weekday(date?)` | number | ISO 星期：周一=1 … 周日=7；缺省今天 |
| `format_date` | `format_date(date, format)` | string | 用 `strftime` 格式；`date` 可为日期或 RFC3339 |
| `len` | `len(value)` | number | 字符串长度/数组元素数/对象键数 |
| `contains` | `contains(haystack, needle)` | boolean | 字符串子串、数组包含、对象键存在 |
| `coalesce` | `coalesce(a, b, ...)` | any | 返回第一个非 `null` 值 |
| `lower` | `lower(s)` | string | 转小写 |
| `upper` | `upper(s)` | string | 转大写 |
| `to_json` | `to_json(value)` | string | 紧凑 JSON 字符串 |
| `from_json` | `from_json(s)` | any | 解析 JSON；非法 JSON 为表达式错误 |

示例：

```yaml
when: "${ weekday(today()) >= 1 && weekday(today()) <= 5 }"
```

```yaml
with:
  date: "${ format_date(now(), '%Y-%m-%d') }"
```

### 5.5 模板语义

- **整值表达式**：字符串恰好是 `${...}`（允许首尾空白）时，返回表达式的原生类型（数字、布尔、对象、数组、null）。
- **字符串插值**：字符串中包含其它文本时，按字符串拼接；`null` → 空字符串，布尔 → `true`/`false`，数字 → 十进制，对象/数组 → 紧凑 JSON。
- YAML 中非字符串值（数字、布尔、对象、数组）不经过模板解析，原样作为输入。
- 模板只解析字符串值；对象/数组内部递归处理。
- 单个表达式最大 4096 字符；单条规则最多 100 个 `${...}` 模板。

### 5.6 错误处理与安全

- **保存期错误**：语法、未知函数、参数个数、未知根路径、`event.*` 用错触发器、step 引用顺序、超长表达式 → 拒绝保存。
- **运行期错误**：类型错误、路径根缺失、函数参数非法、除零、JSON 解析失败 → `expression_error`；规则级 `when` 错误 → job failed；step 级 `when`/`with` 错误 → step failed，按 `on_error` 处理。
- 运行期错误不会被当作 `false` 或 `null` 静默吞掉。
- 表达式求值有指令数/深度上限（默认 10000 次求值、32 层嵌套），超限为 `expression_error`。
- 不允许通过表达式调用能力、访问状态、发事件；这些必须用 action step 显式完成。

## 6. 示例

### 6.1 早间墨水屏刷新（cron → 工作日能力 → 刷新能力）

```yaml
id: morning-eink-refresh
name: 早间墨水屏刷新
description: 工作日 07:00 刷新桌面墨水屏
enabled: true
timezone: Asia/Shanghai

trigger:
  type: cron
  cron: "0 7 * * *"

concurrency: skip
catch_up: once
tags: [eink, morning]

actions:
  - type: call
    capability: workday.a.is_workday
    with:
      date: "${ today() }"
    as: workday
    timeout_ms: 10000
    retry: { max_attempts: 2, backoff_ms: 1000 }

  - type: call
    capability: eink.refresh
    when: "${ steps.workday.output.is_workday == true }"
    with:
      device_id: desk
      reason: morning
    as: refresh
    timeout_ms: 60000

  - type: log
    level: info
    message: "refresh page=${ steps.refresh.output.page_hash }"
```

### 6.2 事件触发 HA 更新

```yaml
id: sync-eink-state-to-ha
name: 同步墨水屏状态到 HA
enabled: true
trigger:
  type: event
  source: eink-gw
  event_type: eink.status.changed
actions:
  - type: call
    capability: ha.update_entity
    with:
      entity_id: sensor.eink_page_hash
      state: "${ event.payload.page_hash }"
    as: update
    timeout_ms: 10000
```

### 6.3 手动触发

```yaml
id: manual-eink-refresh
name: 手动刷新墨水屏
enabled: true
trigger:
  type: manual
actions:
  - type: call
    capability: eink.refresh
    with:
      device_id: "${ trigger.input.device_id }"
      reason: manual
    as: refresh
    timeout_ms: 60000
```

对应 API：

```bash
curl -X POST http://localhost:8080/api/v1/rules/manual-eink-refresh/run \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{"input":{"device_id":"desk"}}'
```

### 6.4 条件与重试

```yaml
id: retry-ha-update
name: 带重试的 HA 更新
enabled: true
trigger:
  type: event
  source: eink-gw
  event_type: eink.status.changed
actions:
  - type: call
    capability: ha.update_entity
    when: "${ event.payload.refresh_status == 'success' }"
    with:
      entity_id: sensor.eink_page_hash
      state: "${ event.payload.page_hash }"
    as: update
    timeout_ms: 10000
    retry:
      max_attempts: 3
      backoff_ms: 1000
      backoff_factor: 2
      max_backoff_ms: 10000
    on_error: continue
  - type: log
    level: warning
    message: "HA update status: ${ steps.update.status }"
```

### 6.5 规则局部状态读写

```yaml
id: nightly-checkpoint
name: 夜间检查点
enabled: true
trigger:
  type: cron
  cron: "30 23 * * *"
actions:
  - type: state.get
    key: last_success_date
    as: last
  - type: call
    capability: todo.a.snapshot
    with:
      since: "${ steps.last.output }"
    as: snapshot
  - type: state.set
    key: last_success_date
    value: "${ today() }"
  - type: log
    level: info
    message: "checkpoint updated, previous=${ steps.last.output }"
```

注意：这里的 `state.get`/`state.set` 只读写规则自己的局部状态，不是模块状态；模块数据必须通过 `call` 能力获取。

## 7. 失败与可观测

- 每个 job 有 `trace_id`；每个 step 记录输入、输出、尝试次数、错误码、耗时。
- job 失败产生系统事件 `job.failed`（source=`system`），UI 在任务详情中展示失败 step、错误、日志和关联规则版本。
- 规则级 `when=false`、并发跳过、补跑跳过分别记录 `skipped` job 或 `rule.catch_up_skipped` 事件。
- 能力调用审计写入 `capability_calls`，包含 caller（rule/job）、capability、provider、状态、耗时，见 [10 存储设计](10-storage.md)。
- 日志：hub 日志 + job/step 日志 + 模块 stderr；按 module/job/trace 过滤。
- 指标（可选）：调度 tick 延迟、queued/running job 数、失败率、平均 step 耗时。
- 失败排查入口：UI → 任务详情 → step → 能力调用 → 模块日志；事件详情 → 匹配规则。

## 8. v1 限制与未来扩展

v1 明确不做：

- 可视化规则编排器；只支持 YAML 编辑器 + 校验。
- 循环、并行分支、子规则、条件跳转、变量赋值语句。
- 分布式调度、多中枢、分布式锁、跨实例任务领取。
- 事件重放、精确一次触发、事件级联防护（除规则 emit 不触发规则的默认隔离外）。
- cron 秒级字段、复杂日历（工作日/节假日）表达式；节假日判断由能力提供。
- 规则级自定义函数/脚本沙箱；只有内置纯函数和 action step。

未来可以考虑：

- 可视化编排（生成同一套 YAML）。
- 并行 step / DAG。
- 子规则与规则复用。
- 更丰富的表达式函数（但仍保持纯函数、无任意代码）。
- 分布式调度或多实例高可用。
- 事件触发去重/重放/持久投递。
