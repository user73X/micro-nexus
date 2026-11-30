# 12. 可观测性

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [02 系统架构](02-architecture.md) · [04 运行协议](04-runtime-protocol.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [13 部署](13-deployment.md) · [14 测试策略](14-testing.md) · [16 设计决策](16-decisions.md)

v1 的可观测性目标是：出问题时能在一屏内回答“谁、什么时候、调用了什么、为什么失败、现在是否还在失败”。不引入 Prometheus + Grafana 全家桶作为硬依赖；结构化日志、任务历史、调用审计和总览健康卡片是基础，Prometheus 指标可选。

## 1. 日志

### 1.1 输出与格式

- 应用日志统一输出到 **stdout**，一行一个 JSON 对象（JSON Lines），UTF-8，不写多行堆栈到单行外。
- 模块的 **stderr** 由内核按行捕获，补上 `module_id` 后并入日志管道；模块 stdout 只允许协议消息，不当作日志。
- 推荐字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `ts` | string | RFC3339，带时区偏移，如 `2026-11-30T21:00:00.123+08:00` |
| `level` | string | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `logger` | string | 点分 logger，如 `nexus.module`、`nexus.scheduler`、`nexus.api` |
| `module_id` | string? | 模块相关日志 |
| `job_id` | string? | 任务相关日志 |
| `trace_id` | string? | 一次调用/规则执行的追踪 id |
| `event_id` | string? | 事件相关日志 |
| `capability` | string? | 能力调用相关日志 |
| `msg` | string | 人类可读消息 |
| `extra` | object? | 结构化附加字段；不得覆盖保留字段 |

示例：

```json
{"ts":"2026-11-30T21:00:00.123+08:00","level":"INFO","logger":"nexus.capability","module_id":null,"job_id":"job_01JG...","trace_id":"tr_01JG...","capability":"workday.a.is_workday","msg":"capability call finished","extra":{"provider":"workday-a","status":"ok","duration_ms":42}}
```

### 1.2 级别与限流

- 默认级别 `INFO`；`DEBUG` 只在排障时通过 `NEXUS_LOG_LEVEL=DEBUG` 打开，避免日志洪峰。
- 每个模块的 stderr 限流 **1000 行/分钟**；超出后丢弃并每分钟输出一条 `logs_dropped` 警告（含模块 id、丢弃数）。
- 单条日志超过 16 KiB 截断，保留头尾；协议单行上限 1 MiB，二者不是同一个限制。
- 内核自身日志也限流（默认 5000 行/分钟），防止异常循环写爆磁盘。

### 1.3 脱敏

- 禁止记录：管理员密码、API token 明文、secret 值、`Authorization`/`Cookie` 头、session cookie、Fernet key。
- 捕获模块 stderr 时，对已注册 secret 值做 best-effort 替换；对 `nx_` 开头的 token、`Bearer ...`、`password=`、`token=`、`secret=` 等模式做掩码。
- URL query 中的敏感参数（`token`、`key`、`password`）在访问日志里掩码。
- 脱敏不是强安全边界；模块作者仍必须避免打印敏感数据（见 [11-security.md](11-security.md)）。

### 1.4 保留与轮转

- 结构化日志落 SQLite `logs` 表，供 UI 查询；保留 **7 天**，按天/按行数清理。
- stdout 由 Docker `json-file` 驱动轮转：`max-size=10m`、`max-file=5`（见 [13-deployment.md](13-deployment.md)）。
- UI 日志页支持按时间、级别、模块、job_id、trace_id、关键字筛选；默认只展示最近 200 条。

## 2. 任务可观测

### 2.1 数据模型

任务（job）由规则触发或手动触发，包含一个或多个步骤（step）。

```text
trigger ──▶ job(queued) ──▶ step 1 ──▶ step 2 ──▶ job(succeeded)
                               │           │
                               └─ failed / retrying / skipped
```

`jobs` 建议字段：`id`（job_id）、`kind`、`rule_id`、`rule_version`、`trigger_json`、`status`、`attempt`、`retry_of`、`created_at`、`started_at`、`finished_at`、`duration_ms`、`error_code`、`error_message`、`trace_id`。

`job_steps` 建议字段：`job_id`、`step_index`、`step_id`、`action_type`、`capability_name`、`status`、`attempt`、`started_at`、`finished_at`、`duration_ms`、`input_json`、`output_json`、`error_code`、`error_message`。

### 2.2 状态与摘要

- 状态：`queued`、`running`、`succeeded`、`failed`、`cancelled`、`skipped`。
- 输入/输出摘要各截断到 **4 KiB**，并做 secret 脱敏；完整大对象不进入 job 表，必要时通过引用查看。
- 记录 `attempt`、重试`retry_of`、触发来源（cron/interval/event/manual）和 `rule_version`。
- 任务历史保留 **30 天**（设计基线，可配置）；失败任务在 UI 中可直接重试。
- UI 任务页支持按规则、状态、时间范围、trace_id 过滤，并可查看步骤时间线。

## 3. 能力调用审计

`capability_calls` 记录每一次跨模块/客户端/规则的能力调用，保留 **14 天**：

| 字段 | 说明 |
|---|---|
| `call_id` | 调用 id |
| `trace_id` | 追踪 id，跨多层调用一致 |
| `caller_type` | `module` / `client` / `rule` / `admin` / `system` |
| `caller_id` | 模块 id、token id、规则 id 或 admin |
| `capability` | 能力名，如 `workday.a.is_workday` |
| `provider_module` | 实际提供者模块 id |
| `status` | `ok` / `error` / `timeout` / `cancelled` |
| `duration_ms` | 含排队、冷启动、执行的端到端耗时 |
| `error_code` | 失败时的错误码，如 `no_provider`、`timeout` |
| `started_at` | 开始时间 |

用途：

- **调用图**：按 caller → capability → provider 聚合最近 24 小时调用，UI 以表格/简单关系图展示。
- **热点**：按调用次数和 P95 耗时排序，找出慢模块/频繁冷启动。
- **失败率**：按 capability/provider 统计 `provider_error`、`timeout`、`no_provider`、`invalid_output`。
- **无提供者**：`no_provider` 单独计数，配合 UI 告警和 [11-security.md](11-security.md) 的可用性检查。

调用审计不保存完整输入/输出；需要排障时用 `trace_id` 关联 job 摘要和日志。

## 4. 模块健康

`modules` 行加上运行时视图/内存状态建议包含：

| 字段 | 说明 |
|---|---|
| `module_id` | 模块 id |
| `lifecycle` | `on_demand` / `resident` |
| `status` | `disabled` / `starting` / `ready` / `degraded` / `failed` / `conflict` / `missing` / `stopping` |
| `pid` | 当前子进程 PID，未运行则为空 |
| `started_at` | 本次启动时间 |
| `uptime_seconds` | 运行时长 |
| `restart_count` | 累计重启次数 |
| `last_heartbeat` | resident 最近心跳 |
| `last_error` | 最近错误码/消息摘要 |
| `restart_required` | manifest 变化后是否待重启 |

- on_demand 模块未运行是正常状态（`ready` 表示可被拉起），不要显示成故障。
- resident 心跳每 30s 一次；连续 3 次 ping 失败（默认约 90s）标记 `degraded` 并触发重启；5 分钟内 5 次失败进入 `disabled` 并产生告警事件。
- UI 总览/模块详情显示模块状态、能力绑定、最近错误、重启次数和日志入口。

## 5. 事件可观测

- `events` 表保存事件：`seq`、`event_id`、`source`、`type`、`occurred_at`、`received_at`、`trace_id`、`payload_summary`；保留 **30 天**（ADR-016）。
- 记录最近事件列表、按 `type`/`source` 的计数、ingress 成功/失败数。
- 事件队列深度：内核内存队列 + 待落库/待分发计数；持续增长说明规则或 DB 写入变慢。
- ingress 失败（鉴权失败、schema/大小超限、source 不匹配）计入日志和指标；不把失败事件写进 `events` 表。
- 事件是通知，不是强契约；不要用事件表做业务对账（见 ADR-016）。

## 6. 指标

Prometheus 指标端点为可选能力，默认关闭（`NEXUS_METRICS_ENABLED=false`）。默认路径 `/api/v1/metrics`（管理员 session），可配置 `/metrics` 别名供内网 Prometheus 抓取；开启后建议暴露：

| 指标 | 类型 | 说明 |
|---|---|---|
| `nexus_build_info` | gauge | 版本/commit 标签 |
| `nexus_uptime_seconds` | gauge | 进程运行时长 |
| `nexus_module_up{module_id,lifecycle}` | gauge | 模块是否可用 |
| `nexus_module_restarts_total{module_id}` | counter | 重启次数 |
| `nexus_child_processes` | gauge | 当前子进程数 |
| `nexus_jobs_total{status}` | counter | 任务计数 |
| `nexus_job_duration_seconds` | histogram | 任务耗时 |
| `nexus_capability_calls_total{capability,status}` | counter | 能力调用与失败 |
| `nexus_capability_call_duration_seconds` | histogram | 能力调用耗时 |
| `nexus_scheduler_lag_seconds` | gauge | 调度器落后时间 |
| `nexus_event_queue_depth` | gauge | 事件队列深度 |
| `nexus_events_ingested_total{source,status}` | counter | 事件接入 |
| `nexus_db_size_bytes` | gauge | 数据库大小 |
| `nexus_disk_free_bytes{path="/data"}` | gauge | 数据盘剩余 |
| `nexus_logs_dropped_total{module_id}` | counter | 日志限流丢弃 |

限制：

- 不用 `trace_id`、token、用户输入做标签，避免高基数。
- 指标端点（`/api/v1/metrics` 或 `/metrics` 别名）只在内网/反代内部可访问；不要通过公网反代暴露。
- 没有 Prometheus 时，UI 总览/告警卡片仍提供最近值（从内存/DB 聚合）。

## 7. 健康端点

| 端点 | 用途 | 鉴权 | 返回 |
|---|---|---|---|
| `GET /healthz` | 进程存活 | 无 | `200 {"status":"ok"}`；不检查依赖 |
| `GET /readyz` | 可接流量 | 无 | 检查 DB 可读、迁移已应用、调度器运行、`modules_dir` 可读、`secret.key` 存在；失败返回 `503` 和失败项 |

`/readyz` 示例：

```json
{
  "status": "ok",
  "checks": {
    "db": "ok",
    "migrations": "ok",
    "scheduler": "ok",
    "modules_dir": "ok",
    "secret_key": "ok"
  }
}
```

健康端点不返回路径、token、secret、SQL 等敏感信息；Docker healthcheck 使用 `/healthz`，反代/监控使用 `/readyz`。

## 8. 告警

v1 不内置邮件/IM 通道，也不硬编码通知方式。告警以**事件 + UI 总览告警卡片**为主，外部通知由规则调用通知类能力（模块）实现。

内置告警事件：

| 事件 type | 告警键 | 触发条件 | 建议动作 |
|---|---|---|---|
| `module.degraded` | `module.degraded` | resident 连续心跳失败/重启失败；5 分钟内 5 次失败进入 disabled 并告警 | 查看模块日志、依赖、secret |
| `capability.unbound` | `capability.no_provider` | 能力被解绑且并非管理员主动禁用（或主动禁用但仍有调用） | 绑定/启用提供者，或调整规则 |
| `job.failed` | `job.failed` | 任务最终失败（重试耗尽） | 查看步骤错误、trace 日志 |
| `storage.warning` | `disk.low` | `/data` 剩余低于阈值（默认 10%）或数据库接近上限 | 清理日志/事件/备份或扩容 |

- UI 总览按严重度展示告警卡片；告警事件本身也进事件表，保留 30 天。v1 不做告警确认/静默，后续版本再加。
- “主动禁用模块导致无提供者”应在 `capability.unbound` 事件 payload 中带 `reason=disabled`，便于规则过滤。
- 外部通知示例：规则 `on: capability.unbound` → 调用 `notify.feishu.send` 模块能力；内核不知道飞书。

## 9. 排障 Runbook

### 9.1 规则没触发

1. 看规则是否 `enabled`，调度游标（`rule_state` 保留键 `__scheduler.next_due_at`）是否存在并已推进。
2. 看触发器类型：cron 的时区/表达式；event 的 type/source 是否匹配；manual 是否真的发起了。
3. 查 `jobs` 是否有记录；没有记录说明触发器/规则求值阶段就失败。
4. 查最近日志中 `rule_id`/`trace_id` 的表达式错误。
5. 确认调度器状态：`/readyz` 的 `scheduler` 检查、`nexus_scheduler_lag_seconds`。

### 9.2 `capability no_provider`

1. `GET /api/v1/capabilities/{name}` 看 `status`、`provider_module`。
2. 对应模块是否 `disabled`/`failed`/被移除；启用或修复模块。
3. 是否被另一个模块占用（`capability_conflict`）——先停旧的再启新的。
4. 如果是主动禁用，确认规则/客户端是否仍依赖；决定恢复或修改规则。
5. 检查 `capability.unbound` 事件（UI 告警键 `capability.no_provider`）与审计。

### 9.3 `provider_unavailable`

1. 看模块状态、PID、`last_error`、重启次数。
2. 查模块 stderr 最近 200 行；常见是依赖缺失、secret 缺失、manifest/schema 不匹配。
3. resident 模块看心跳；连续失败会进入退避/disabled。
4. 修复后手动启用/重启，再用能力测试页调用一次。

### 9.4 `timeout`

1. 查 `capability_calls` 的 `duration_ms` 和排队情况；区分冷启动、队列等待、执行慢。
2. 看模块日志是否有长任务/死循环；on_demand 冷启动是否超出预算。
3. 确认调用方 `timeout_ms` 与能力 `timeout_ms` 的较小值；不要靠无限增大超时掩盖问题。
4. 若是外部 API 慢，模块应自己设置更短的内部超时并返回明确错误。

### 9.5 resident 反复重启

1. 看 `restart_count`、`last_error`、退避时间线；确认是否已进入 disabled。
2. 看 stderr 是否有 import 错误、配置/secret 缺失、端口/连接占用。
3. 检查心跳逻辑是否在阻塞调用中无法响应 `ping`。
4. 临时禁用模块止损；修复后再启用，避免无限重启拖垮容器。

### 9.6 数据库增长过快

1. 查 `logs`、`events`、`capability_calls`、`jobs` 的表大小和保留策略是否生效。
2. 检查日志限流是否被触发；模块是否在刷日志。
3. 检查事件是否洪峰；规则是否对每个事件都产生 job。
4. 清理后执行 `VACUUM`（或 `VACUUM INTO` 重建），确认磁盘剩余。
5. 若仍增长，检查是否有未预期的 state 数据或 job 输入输出摘要过大。

### 9.7 UI 502 / 打不开

1. 反代是否指向 `127.0.0.1:8080`；容器是否在运行。
2. `curl /healthz` 与 `/readyz`；看 DB/迁移/调度器失败项。
3. 看 Docker 日志最后 100 行；是否启动即崩溃（secret.key 权限、迁移失败）。
4. 检查 session cookie 的 `Secure`/`SameSite` 与访问协议是否匹配。
5. 如果只是 UI 页面 502，API `/api/v1/healthz` 是否正常，判断是反代还是应用问题。

## 10. 配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `NEXUS_LOG_LEVEL` | `INFO` | stdout 日志级别 |
| `NEXUS_LOG_DB_LEVEL` | `INFO` | 落库供 UI 查询的最低级别 |
| `NEXUS_LOG_RETENTION_DAYS` | `7` | 日志保留天数 |
| `NEXUS_LOG_RATE_LIMIT` | `1000` | 每模块每分钟日志行数 |
| `NEXUS_CALL_AUDIT_RETENTION_DAYS` | `14` | 能力调用审计保留 |
| `NEXUS_EVENT_RETENTION_DAYS` | `30` | 事件保留 |
| `NEXUS_JOB_RETENTION_DAYS` | `30` | 任务/步骤保留 |
| `NEXUS_AUDIT_RETENTION_DAYS` | `180` | 安全/管理审计保留（见 11） |
| `NEXUS_METRICS_ENABLED` | `false` | 是否暴露指标端点（`/api/v1/metrics`，可配 `/metrics` 别名） |
| `NEXUS_DISK_LOW_PERCENT` | `10` | 磁盘告警阈值 |
| `NEXUS_SLOW_JOB_MS` | `30000` | UI 标记慢任务的阈值 |

保留策略的具体表结构与清理任务见 [10-storage.md](10-storage.md)；部署侧轮转见 [13-deployment.md](13-deployment.md)。

## 11. 相关决策

- ADR-011 生命周期与超时：[16-decisions.md](16-decisions.md)
- ADR-016 事件是通知、at-most-once、保留 30 天：[16-decisions.md](16-decisions.md)
- ADR-017 调度在核心：[16-decisions.md](16-decisions.md)
- ADR-021 信任模型：[16-decisions.md](16-decisions.md)
