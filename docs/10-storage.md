# 10 存储设计

> 状态：设计基线 v1.0，2026-11-30  
> 相关文档：[06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [13 部署](13-deployment.md) · [16 设计决策](16-decisions.md)

本文定义 micro-nexus 的 SQLite 存储、表结构、约束、保留策略、备份恢复、加密和升级。设计目标是单用户、单中枢、单写者、可恢复、可备份；v1 不引入外部数据库或消息队列。

## 1. 存储引擎与连接

| 项 | 设计基线 |
|---|---|
| 引擎 | SQLite 3（Python 内置） |
| 文件 | `/data/nexus.db`；WAL：`nexus.db-wal`；共享内存：`nexus.db-shm` |
| 日志模式 | `PRAGMA journal_mode=WAL` |
| 同步级别 | `PRAGMA synchronous=NORMAL`（WAL 下兼顾安全与性能） |
| 外键 | `PRAGMA foreign_keys=ON` |
| 忙等待 | `PRAGMA busy_timeout=5000` |
| 自动 checkpoint | `PRAGMA wal_autocheckpoint=1000`（约 4 MiB 页面） |
| WAL 上限 | `PRAGMA journal_size_limit=67108864`（64 MiB） |
| 临时表 | `PRAGMA temp_store=MEMORY` |
| 页面大小 | 4096，创建后不修改 |

访问方式：

- `aiosqlite` + 原生 SQL repository；不使用 ORM。
- 单写者：一个写连接，由 asyncio 锁串行化；写事务短小，禁止跨 await 的长事务。
- 读：2 个只读连接（WAL 允许读写并发）；管理列表/详情查询走读连接。
- 所有写操作经 repository；API/UI/调度器不直接拼 SQL。
- 数据库文件必须在本地 Docker volume；**禁止放在 SMB/NFS 等网络文件系统**（WAL 锁定不可靠）。
- 单实例由 `/data/nexus.lock` 文件锁保证；第二个中枢启动失败。不是分布式锁。

启动顺序：

```text
获取 /data/nexus.lock
 → 打开 DB，设置 pragmas
 → PRAGMA quick_check
 → 读取 PRAGMA user_version
 → 必要时备份 + 执行迁移
 → 初始化 settings 默认值
 → 启动 API/调度器/模块扫描
```

## 2. 文件布局与权限

```text
/data/
├── nexus.db                 # 主库 0600
├── nexus.db-wal             # WAL（运行时）
├── nexus.db-shm             # 共享内存（运行时）
├── secret.key               # Fernet 密钥 0600
├── config.yaml              # 部署配置（可选）
├── nexus.lock               # 单实例锁
├── backups/                 # 0700
│   ├── nexus-YYYYMMDD-HHMMSS.db
│   ├── secret-YYYYMMDD-HHMMSS.key
│   ├── config-YYYYMMDD-HHMMSS.yaml
│   ├── manifest-YYYYMMDD-HHMMSS.json
│   └── pre-migration-*.db
├── modules/                 # 模块私有数据目录
│   └── <module_id>/
└── tmp/                     # 临时文件，24h 清理
```

- `/data` 目录 0700；DB、WAL、key、config.yaml、备份文件 0600；备份目录 0700。
- `/data/modules/<module_id>` 由中枢创建，模块可读写；不在 SQLite 中，也不在每日 DB 备份内；完整备份要求见 7.4。
- 容器只挂载 `/data` 和 `/app/modules`；不要把数据库放进镜像层。

## 3. Schema 总览

```text
modules 1──* module_configs
modules 1──* module_secrets
modules 1──* module_requirements（V2：硬依赖边）
modules 1──* module_capability_selections（V2：发布偏好）
modules 1──* capability_providers *──1 capabilities
modules 1──* jobs?（逻辑：rule job 属于 rules）
rules 1──* jobs 1──* job_steps
rules 1──* rule_state（逻辑，按 rule_id）
modules 1──* module_state
events（独立 append-only）
capability_calls（独立审计）
logs（独立）
audit_log（安全/管理审计）
tokens / settings（鉴权与配置）
```

- V2 迁移 `0002_v2_capability_lifecycle.sql` 新增 `module_requirements` 与 `module_capability_selections`；后者由 V1 的 `capability_providers` 回填，已有 provider 绑定不因升级撤回。详见 [18-V2 能力生命周期](18-v2-capability-lifecycle.md)。

- 所有 `*_at` 时间字段为 **UTC Unix epoch milliseconds（INTEGER）**；API 输出时转 RFC3339。
- 所有 JSON 字段为 TEXT，存储紧凑 JSON；应用层用 `json.dumps(..., ensure_ascii=False, separators=(",",":"))`。
- 软删除优先于物理删除；历史 job 需要引用规则版本/能力名。

## 4. 表定义

### 4.1 模块注册

#### `modules`

模块安装/启用状态与 manifest 快照。模块行在存在状态/历史时保留，不轻易物理删除。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | TEXT | PK；manifest id，`[a-z][a-z0-9-]*` |
| `name` | TEXT | NOT NULL |
| `version` | TEXT | 模块 semver |
| `manifest_version` | INTEGER | manifest schema 版本 |
| `protocol` | INTEGER | 运行协议版本 |
| `manifest_hash` | TEXT | manifest 规范化哈希 |
| `manifest_json` | TEXT | 解析后的 manifest 快照 |
| `lifecycle` | TEXT | `on_demand`/`resident` |
| `runtime_type` | TEXT | `python`/`exec` |
| `status` | TEXT | `disabled`/`starting`/`ready`/`degraded`/`failed`/`conflict`/`missing`/`stopping` |
| `enabled` | INTEGER | 0/1；显式启用 |
| `restart_required` | INTEGER | manifest 变化后置 1 |
| `restart_count` | INTEGER | 累计重启次数，默认 0 |
| `last_error` | TEXT | 最近错误摘要 |
| `last_started_at_ms` | INTEGER | 可空 |
| `last_health_at_ms` | INTEGER | 可空 |
| `created_at_ms` | INTEGER | NOT NULL |
| `updated_at_ms` | INTEGER | NOT NULL |

索引：`(enabled, status)`、`(updated_at_ms)`。

#### `module_configs`

| 字段 | 类型 | 约束 |
|---|---|---|
| `module_id` | TEXT | PK，FK `modules(id)` ON DELETE CASCADE |
| `config_json` | TEXT | NOT NULL；按 manifest `config.schema` 校验后写入 |
| `updated_at_ms` | INTEGER | NOT NULL |

#### `module_secrets`

只存密文；明文只在模块 `init` 时解密注入。

| 字段 | 类型 | 约束 |
|---|---|---|
| `module_id` | TEXT | PK 组成，FK `modules(id)` ON DELETE CASCADE |
| `name` | TEXT | PK 组成；secret 名 |
| `ciphertext` | TEXT | Fernet token（base64） |
| `updated_at_ms` | INTEGER | NOT NULL |

PK：`(module_id, name)`。

### 4.2 能力注册

#### `capabilities`

能力定义持久化；schema/语义冻结，不原地修改。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `name` | TEXT | PK；全局唯一能力名 |
| `input_schema_json` | TEXT | JSON Schema 2020-12 |
| `output_schema_json` | TEXT | JSON Schema 2020-12 |
| `schema_hash` | TEXT | 规范化 input+output+语义的 SHA-256 |
| `side_effects` | TEXT | `read`/`write`/`control` |
| `idempotent` | INTEGER | 0/1 |
| `description` | TEXT | 可空 |
| `status` | TEXT | `active`/`no_provider`/`degraded`/`deprecated` |
| `defined_by_module_id` | TEXT | 首个提供者，审计用；模块移除后保留文本 |
| `created_at_ms` | INTEGER | NOT NULL |
| `deprecated_at_ms` | INTEGER | 可空 |

索引：`(status)`、`(schema_hash)`。

#### `capability_providers`

一个能力最多一个提供者；PK 直接强制。

| 字段 | 类型 | 约束 |
|---|---|---|
| `capability_name` | TEXT | PK，FK `capabilities(name)` ON DELETE CASCADE |
| `module_id` | TEXT | NOT NULL，FK `modules(id)` ON DELETE CASCADE |
| `bound_at_ms` | INTEGER | NOT NULL |
| `provider_timeout_ms` | INTEGER | 提供者侧超时提示，可空 |

索引：`(module_id)`。

### 4.3 规则与任务

#### `rules`

规则所有版本；`is_current=1` 为当前版本。软删除，不物理删历史。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | TEXT | PK 组成；规则 id |
| `version` | INTEGER | PK 组成；从 1 递增 |
| `is_current` | INTEGER | 0/1；当前版本 |
| `name` | TEXT | NOT NULL |
| `description` | TEXT | 可空 |
| `enabled` | INTEGER | 仅当前版本有意义 |
| `yaml_source` | TEXT | 原始 YAML |
| `parsed_json` | TEXT | 解析/校验后的规范化 JSON |
| `trigger_type` | TEXT | `cron`/`interval`/`event`/`manual` |
| `timezone` | TEXT | IANA 时区 |
| `tags_json` | TEXT | 字符串数组 |
| `created_at_ms` | INTEGER | NOT NULL |
| `created_by` | TEXT | 管理员主体 |
| `deleted_at_ms` | INTEGER | 软删除时间，可空 |

约束/索引：

- PK `(id, version)`。
- 部分唯一索引：`UNIQUE(id) WHERE is_current=1`。
- `(enabled, trigger_type)`、`(deleted_at_ms)`。

`jobs` 通过 `(rule_id, rule_version)` 外键引用；历史版本不能删除。

#### `jobs`

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | TEXT | PK，`job_<uuid>` |
| `kind` | TEXT | `rule`/`invoke` |
| `rule_id` | TEXT | 可空；rule job |
| `rule_version` | INTEGER | 可空 |
| `capability_name` | TEXT | 可空；invoke job |
| `status` | TEXT | `queued`/`running`/`succeeded`/`failed`/`cancelled`/`skipped` |
| `attempt` | INTEGER | job 级重试代数，默认 1 |
| `retry_of` | TEXT | 可空；原 job id，逻辑关联 |
| `trace_id` | TEXT | NOT NULL |
| `trigger_json` | TEXT | 触发快照 |
| `input_json` | TEXT | manual/invoke 输入摘要，≤4 KiB；完整输入不落库 |
| `result_summary_json` | TEXT | 可空；最终摘要 |
| `owner_token_id` | TEXT | 可空；async invoke 的调用 token，逻辑关联 |
| `cancel_requested` | INTEGER | 0/1 |
| `error_code` | TEXT | 可空 |
| `error_message` | TEXT | 可空 |
| `created_at_ms` | INTEGER | NOT NULL |
| `started_at_ms` | INTEGER | 可空 |
| `finished_at_ms` | INTEGER | 可空 |

约束/索引：

- FK `(rule_id, rule_version) REFERENCES rules(id, version)`；invoke job 两者为空。
- `(status, created_at_ms)`、`(rule_id, rule_version)`、`(trace_id)`、`(owner_token_id)`、`(capability_name)`、`(created_at_ms)`。
- `retry_of` 不加 FK（保留期可能先删父 job），应用层保证引用。

#### `job_steps`

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `job_id` | TEXT | PK 组成，FK `jobs(id)` ON DELETE CASCADE |
| `step_index` | INTEGER | PK 组成；从 1 开始 |
| `step_id` | TEXT | YAML `as` 或自动 `s1` |
| `action_type` | TEXT | `call`/`state.get`/`state.set`/`emit`/`log` |
| `capability_name` | TEXT | 可空 |
| `status` | TEXT | `pending`/`running`/`succeeded`/`failed`/`skipped`/`cancelled` |
| `attempt` | INTEGER | 当前 step 尝试次数 |
| `input_json` | TEXT | 展开后的输入摘要，≤4 KiB；完整大对象走引用 |
| `output_json` | TEXT | 可空；输出摘要，≤4 KiB；完整大对象走引用 |
| `error_code` | TEXT | 可空 |
| `error_message` | TEXT | 可空 |
| `started_at_ms` | INTEGER | 可空 |
| `finished_at_ms` | INTEGER | 可空 |
| `duration_ms` | INTEGER | 可空 |

PK：`(job_id, step_index)`；索引 `(job_id)`、`(capability_name)`。

#### `rule_state`

规则局部状态，按 `rule_id` 隔离；与 `module_state` 分离（见 [07 状态与事件](07-state-and-events.md) 2.6）。

| 字段 | 类型 | 约束 |
|---|---|---|
| `rule_id` | TEXT | PK 组成；逻辑引用 rules.id |
| `key` | TEXT | PK 组成；`[A-Za-z0-9._:-]{1,128}` |
| `value_json` | TEXT | JSON 值 |
| `value_bytes` | INTEGER | UTF-8 字节数 |
| `version` | INTEGER | 从 1 递增 |
| `updated_at_ms` | INTEGER | NOT NULL |

PK `(rule_id, key)`。`rule_id` 不加 FK（rules 为复合主键且软删除）；规则物理清理时应用层级联删除。规则状态无 TTL，仅随规则删除清理。

### 4.4 事件与审计

#### `events`

append-only；只插入和按保留期删除，不更新。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `seq` | INTEGER | PK AUTOINCREMENT；全局顺序 |
| `id` | TEXT | UNIQUE NOT NULL；`evt_` + ULID/UUID |
| `source` | TEXT | 模块 id / ingress source / `system` / `rule:<id>` |
| `type` | TEXT | 事件类型 |
| `occurred_at_ms` | INTEGER | NOT NULL |
| `received_at_ms` | INTEGER | NOT NULL |
| `payload_json` | TEXT | JSON 对象，≤256 KiB |
| `payload_summary` | TEXT | 列表/搜索用摘要，≤1 KiB（从 payload 截断） |
| `trace_id` | TEXT | 可空 |
| `ingress_token_id` | TEXT | 可空；ingress 写入的 token id（非明文） |
| `size_bytes` | INTEGER | payload 字节数 |

索引：`(source, type, seq)`、`(received_at_ms)`、`(trace_id)`、`(type)`。

#### `capability_calls`

能力调用审计；独立于 job，保留 14 天。不记录完整输入/输出。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `call_id` | TEXT | PK；`call_` + uuid |
| `trace_id` | TEXT | NOT NULL |
| `capability` | TEXT | NOT NULL；能力名 |
| `provider_module` | TEXT | 可空（无提供者时） |
| `caller_type` | TEXT | `rule`/`module`/`client`/`admin`/`system` |
| `caller_id` | TEXT | 规则 id / 模块 id / token id / admin |
| `job_id` | TEXT | 可空 |
| `status` | TEXT | `ok`/`error`/`timeout`/`cancelled` |
| `error_code` | TEXT | 可空 |
| `duration_ms` | INTEGER | 可空 |
| `request_bytes` | INTEGER | 可空 |
| `response_bytes` | INTEGER | 可空 |
| `started_at_ms` | INTEGER | NOT NULL |

索引：`(trace_id)`、`(capability, started_at_ms)`、`(started_at_ms)`、`(job_id)`、`(provider_module)`。

#### `logs`

结构化日志落库，供 UI 查询；保留 7 天。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | INTEGER | PK AUTOINCREMENT |
| `ts_ms` | INTEGER | NOT NULL |
| `level` | TEXT | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `logger` | TEXT | 点分 logger，如 `nexus.module`/`nexus.scheduler` |
| `module_id` | TEXT | 可空；模块日志的 module id |
| `job_id` | TEXT | 可空 |
| `trace_id` | TEXT | 可空 |
| `event_id` | TEXT | 可空 |
| `capability` | TEXT | 可空 |
| `msg` | TEXT | 已脱敏消息 |
| `extra_json` | TEXT | 可空结构化字段 |

索引：`(ts_ms)`、`(level, ts_ms)`、`(module_id, ts_ms)`、`(job_id)`、`(trace_id)`。

日志写入批量提交（约 100ms 或 100 行），避免每行一个事务；单模块日志限流 1000 行/分钟，单条超过 16 KiB 截断。

#### `audit_log`

安全/管理审计，只追加，保留 180 天。字段与 [11 安全模型](11-security.md) 一致。

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | TEXT | PK；`aud_` + uuid |
| `ts_ms` | INTEGER | NOT NULL |
| `actor_type` | TEXT | `admin`/`token`/`system` |
| `actor_id` | TEXT | admin / token id / system |
| `action` | TEXT | 如 `module.enable`、`token.create`、`rule.update` |
| `target` | TEXT | 目标 id/名称 |
| `result` | TEXT | `ok`/`error` |
| `ip` | TEXT | 可空 |
| `details_json` | TEXT | 脱敏后的附加字段 |
| `trace_id` | TEXT | 可空 |

索引：`(ts_ms)`、`(action, ts_ms)`、`(actor_id, ts_ms)`、`(trace_id)`。

### 4.5 状态

#### `module_state`

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `module_id` | TEXT | PK 组成；FK `modules(id)` ON DELETE RESTRICT |
| `namespace` | TEXT | PK 组成 |
| `key` | TEXT | PK 组成 |
| `value_json` | TEXT | JSON 值，≤1 MiB |
| `value_bytes` | INTEGER | UTF-8 字节数 |
| `version` | INTEGER | 从 1 递增 |
| `updated_at_ms` | INTEGER | NOT NULL |
| `expires_at_ms` | INTEGER | 可空 |

PK `(module_id, namespace, key)`；索引 `(module_id, namespace)`、`(expires_at_ms)`。

- `module_state` 的 FK 使用 RESTRICT：模块行在存在状态时不能物理删除；必须先清状态。
- 模块禁用/移除时状态保留；管理员可清理。

（`rule_state` 见 4.3。）

### 4.6 鉴权与设置

#### `tokens`

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `id` | TEXT | PK；`tok_` + uuid |
| `name` | TEXT | NOT NULL |
| `token_prefix` | TEXT | 展示用前缀 |
| `last4` | TEXT | token 末 4 位，展示/识别用 |
| `token_hash` | TEXT | UNIQUE NOT NULL；SHA-256 hex |
| `scopes_json` | TEXT | scope 数组 |
| `created_at_ms` | INTEGER | NOT NULL |
| `last_used_at_ms` | INTEGER | 可空；节流更新 |
| `expires_at_ms` | INTEGER | NOT NULL；默认 90 天，最长 365 天 |
| `revoked_at_ms` | INTEGER | 可空 |
| `created_by` | TEXT | 管理员 |

索引：`(expires_at_ms)`、`(revoked_at_ms)`。

#### 管理员会话（不建表）

v1 使用**签名 cookie** `nx_session`，payload 内含 `sub`、`csrf`、`iat`、`exp`、`auth_time`、`epoch`，用从 `secret.key` 经 HKDF-SHA256 派生的密钥签名；另设非 HttpOnly 的 `nx_csrf` cookie 供页面读取。服务端不保存 session 记录，因此不需要 `sessions` 表；登出清除 cookie，修改密码递增 `settings.auth.session_epoch` 使旧 cookie 失效。

#### `settings`

| 字段 | 类型 | 约束/说明 |
|---|---|---|
| `key` | TEXT | PK |
| `value_json` | TEXT | JSON 值 |
| `sensitive` | INTEGER | 1 表示 API/UI 脱敏 |
| `updated_at_ms` | INTEGER | NOT NULL |

常见 key：

| key | 说明 |
|---|---|
| `hub.instance_id` | 实例标识 |
| `hub.timezone` | 默认 `Asia/Shanghai` |
| `auth.admin_password_hash` | Argon2id，sensitive=1 |
| `auth.require_password_change` | 1；首次登录必须改密 |
| `auth.session_ttl_hours` | 12；空闲过期 |
| `auth.session_absolute_days` | 7；绝对过期 |
| `auth.session_epoch` | 0；修改密码时递增，使旧签名 cookie 失效 |
| `retention.events_days` | 30 |
| `retention.jobs_days` | 30 |
| `retention.capability_calls_days` | 14 |
| `retention.logs_days` | 7 |
| `retention.audit_days` | 180 |
| `limits.job_concurrency` | 4 |
| `limits.job_queue` | 1000 |
| `limits.max_child_processes` | 4 |
| `limits.max_steps` | 20 |
| `limits.max_expression_chars` | 4096 |
| `limits.job_timeout_ms` | 300000 |
| `limits.event_queue` | 10000 |
| `limits.ingress_per_min` | 60 |
| `storage.max_db_bytes` | 默认 2 GiB |
| `backup.enabled` | 1 |
| `backup.hour` | 3（本地时区） |
| `backup.keep` | 7 |
| `metrics.enabled` | 0；Prometheus `/metrics` 可选 |
| `ai.assist_capability` | AI 辅助能力名，可空 |

设置来源优先级（设计基线）：`NEXUS_*` 环境变量 > `/data/config.yaml` > `settings` 表 > 内置默认值。敏感设置不出现在 `GET /settings` 的 value 中。

## 5. 关键约束与索引

| 约束 | 实现 |
|---|---|
| 能力名全局唯一 | `capabilities.name` PK |
| 一个能力最多一个提供者 | `capability_providers.capability_name` PK |
| 能力定义不原地改 | 应用层：注册时哈希比对；不提供 UPDATE schema |
| 规则版本唯一 | `rules` PK `(id, version)`；`is_current` 部分唯一索引 |
| job 引用规则版本 | `(rule_id, rule_version)` 外键 |
| step 必属 job | `job_steps.job_id` FK + 级联删除 |
| 事件 id 唯一 | `events.id` UNIQUE |
| 事件全局序 | `events.seq` AUTOINCREMENT |
| 状态唯一 | `module_state` PK `(module_id, namespace, key)` |
| 规则状态唯一 | `rule_state` PK `(rule_id, key)` |
| token 哈希唯一 | `tokens.token_hash` UNIQUE |
| 管理员会话不落库 | 签名 cookie；无 `sessions` 表 |

索引原则：

- 所有列表默认按时间倒序；为 `created_at_ms`/`ts_ms`/`received_at_ms` 建索引。
- 按状态过滤的列表（jobs/modules/capabilities）建组合索引。
- trace 是排障入口，`jobs`/`events`/`capability_calls`/`logs` 都建 trace 索引。
- 不建低选择性的单列索引；不为事件 payload 建索引。

## 6. 保留、清理与磁盘保护

| 数据 | 保留 | 清理方式 |
|---|---|---|
| `events` | 30 天 | 按 `received_at_ms` 删除 |
| `jobs` + `job_steps` | 30 天 | 按 `created_at_ms` 删除，step 级联 |
| `capability_calls` | 14 天 | 按 `started_at_ms` 删除 |
| `logs` | 7 天 | 按 `ts_ms` 删除 |
| `audit_log` | 180 天 | 按 `ts_ms` 删除；只追加，不单条删除 |
| `tokens` | 撤销/过期后 30 天 | 删除元数据；审计日志保留 |
| `module_state` | TTL / 管理员清理 | 过期惰性 + 每日清理 |
| `rule_state` | 规则删除 | 无 TTL；规则清理时级联 |
| 备份 | 7 份每日 + 3 份迁移前 | 按文件时间和数量 |

清理任务：

- 由内核调度器每日 03:30（本地时区）执行；不是模块，不依赖模块存活。
- 每批删除 5000 行，避免长事务；多轮执行直到清空或达到时间预算。
- 清理后执行 `PRAGMA wal_checkpoint(TRUNCATE)`、`PRAGMA optimize`。
- 记录 `storage.cleanup` 系统事件（删除行数、耗时、DB 大小）。

磁盘保护：

- 默认 DB（含 WAL）上限 2 GiB，可设置。
- 达到 80%：触发清理，发 `storage.warning`，UI 告警。
- 达到 95%：进入“只读保护”：ingress 返回 503，`state.set` 返回 `storage_full`，新 job 可以排队但能力调用可能失败；仍允许读、清理、备份。
- 不自动删除未过期数据；管理员必须在 UI 中确认清理。
- 监控 `nexus.db` + `nexus.db-wal` 总大小；WAL 过大时强制 checkpoint。

## 7. 备份与恢复

### 7.1 每日备份

- 每日 03:00（本地时区，可配置）执行，scheduler 系统任务。
- 使用 `VACUUM INTO '/data/backups/nexus-YYYYMMDD-HHMMSS.db'` 生成一致性快照；不要在运行中直接复制 DB 文件。
- 对备份执行 `PRAGMA integrity_check`；失败则删除并告警。
- 同时复制 `/data/secret.key`、`/data/config.yaml`（如存在）到同一备份目录，并生成 `manifest-YYYYMMDD-HHMMSS.json`（版本、时间、文件列表、SHA-256）。
- 保留最近 7 组（DB+key+config+manifest），按时间删除更旧文件。
- 备份失败发 `storage.backup_failed` 系统事件，UI 总览告警。
- 备份文件在本地卷；不自动上传远端/对象存储（v1 非目标）。

### 7.2 完整备份

每日 DB 备份不包含 `/data/modules/`（模块 data_dir），也不保证模块文件与数据库同一时点。迁移机器或重大升级前应做一次完整备份：

```text
停止容器
  → 归档 /data（含 nexus.db、secret.key、config.yaml、modules/、backups/）
  → 归档 /app/modules（模块代码与 venv）
  → 启动容器并检查 /readyz
```

完整归档必须按最高敏感级别保护（等同数据库 + 解密密钥 + 模块数据）。模块代码通常另有 git/独立备份，可按需排除，但模块 `data_dir` 必须包含。

### 7.3 迁移前备份

- 每次执行 schema 迁移前生成 `pre-migration-<from_version>-<timestamp>.db` + key 副本。
- 保留最近 3 份；迁移成功后仍保留一段时间，便于回滚。

### 7.4 恢复步骤

1. 停止 hub/容器（确保没有进程写 DB）。
2. 校验备份：`PRAGMA integrity_check`；确认对应 `secret.key`/`config.yaml` 存在且匹配。
3. 将当前 `/data/nexus.db`、`-wal`、`-shm` 移到 `/data/backups/corrupt-<timestamp>/`，不要直接覆盖丢失证据。
4. 复制备份 DB 到 `/data/nexus.db`，权限 0600；复制对应 key 到 `/data/secret.key`、配置到 `/data/config.yaml`，权限 0600。
5. 启动 hub；执行迁移（如有）；检查 `/readyz`、模块扫描、最近 job/事件。
6. 验证 token/管理员密码仍可登录（它们在 DB 中）；验证模块 secrets 可解密。
7. 模块数据目录 `/data/modules/` 不在每日 DB 备份中；如果恢复到新主机或需要一致的模块数据，使用 7.2 的完整备份恢复 `/data` 与 `/app/modules`。

备份包含加密后的模块 secrets 和 key 副本，必须按敏感数据保护：备份目录 0700、文件 0600；离线/异地备份应加密；不要提交到 Git。

## 8. 加密与敏感数据

| 数据 | 保护 |
|---|---|
| 模块 secrets | Fernet 对称加密，密文存 `module_secrets`；密钥 `/data/secret.key` 0600 |
| 管理员密码 | Argon2id 哈希，存 `settings`（sensitive）；参数按部署性能调整 |
| API token | 只存 SHA-256 哈希；明文只显示一次 |
| 管理员会话 / CSRF | 签名 cookie，不落库；签名密钥从 `secret.key` 派生 |
| 日志 | 写入前脱敏 `Authorization`/`password`/`token`/`secret` 字段 |
| DB 本身 | **不加密**；依赖文件权限 + 磁盘/卷加密 |
| 模块状态 | 不加密；模块自己决定是否存敏感数据 |
| 备份 | 含 key 副本，按敏感数据保护 |

- `secret.key` 首次启动生成：32 随机字节，base64 编码，写入后 0600；不打印日志。
- 密钥丢失 = 模块 secrets 不可恢复；token 哈希、密码哈希、签名 cookie 不依赖该 key 解密，但签名 cookie 会因派生密钥变化而失效。
- v1 不做密钥轮换；重建 `secret.key` 会导致现有模块 secrets 无法解密、现有签名 cookie 失效，需按恢复流程重置相关 secret。
- SQLite 文件权限、Docker volume 权限、宿主机磁盘加密是部署责任；见 [13 部署](13-deployment.md) 和 [11 安全模型](11-security.md)。

## 9. 数据量与性能

单用户、单中枢的规模假设：

| 数据 | 量级 | 估算 |
|---|---|---|
| 模块 | 5–20 | <1 MB |
| 能力 | 20–100 | <5 MB |
| 规则 | 10–200 | <20 MB（含历史版本） |
| job | 100–500/天，保留 30 天 | 3k–15k 行，<100 MB |
| step | 1–5/job | 15k–75k 行，<200 MB |
| event | 1k–5k/天，保留 30 天 | 30k–150k 行，<150 MB |
| capability_call | 2k–10k/天，保留 14 天 | 30k–140k 行，<70 MB |
| log | 20k/天，保留 7 天 | 140k 行，<100 MB |
| audit_log | 低频，保留 180 天 | <10 MB |
| module_state | 配额 100 MB/模块 | 最多数百 MB |

- 总体积通常 <1 GB；默认上限 2 GiB 足够自用。
- WAL 通过自动 checkpoint + 清理后强制 checkpoint 控制；避免长期大 WAL。
- 日志批量写入；事件逐条写入但单条短事务；job/step 更新按 step 粒度提交。
- `VACUUM`：每月一次或空闲页 >20% 时执行；会阻塞写入，放在维护窗口；`VACUUM INTO` 用于备份，不阻塞正常写入太多。
- `PRAGMA optimize`：清理后、关闭前执行，更新查询规划统计。
- 不做分库分表、不做连接池膨胀；SQLite 单写者足够。

## 10. 迁移与升级

- Schema 版本存于 `PRAGMA user_version`（整数）；SQL 文件按 `migrations/0001_init.sql`、`0002_*.sql` 顺序应用。
- 不使用 Alembic/ORM 迁移；迁移文件是原生 SQL，随代码发布。
- 启动时：
  1. 读取 `user_version`。
  2. 若 DB 版本 > 代码支持版本 → 拒绝启动（防止旧代码写新库）。
  3. 若 DB 版本 < 代码版本 → 生成 pre-migration 备份。
  4. 在事务中依次执行迁移；更新 `user_version`；提交。
  5. 失败 → 回滚、保留备份、退出并记录错误；不自动重试。
- 迁移只做加法/安全变更；破坏性变更分多个版本完成（先加列/表，再迁移数据，最后删旧结构）。
- 不支持降级迁移；回滚依靠 pre-migration 备份恢复。
- 模块数据目录不参与 DB 迁移；模块用 value 内的 `schema_version` 自行迁移状态。
- 迁移期间不接收 API/调度；启动流程在监听端口前完成。

## 11. 故障恢复

| 故障 | 处理 |
|---|---|
| DB 损坏 | 启动 `PRAGMA quick_check` 失败 → 拒绝启动，保留现场，提示从备份恢复 |
| WAL 损坏 | 停止进程，保留 DB，移走 `-wal`/`-shm` 后重试 `quick_check`；仍失败则恢复备份 |
| 磁盘满 | 进入只读保护；ingress 503、state 写入 `storage_full`；清理/扩容后恢复 |
| 进程被杀 | WAL 自动恢复；重启后 queued job 继续，running job 标记中断失败（见 06） |
| 第二个实例 | 文件锁冲突，拒绝启动 |
| 迁移失败 | 回滚 + 备份；修复后重试 |
| 备份失败 | 发 `storage.backup_failed`；不阻塞主流程，但 UI 告警 |
| 模块目录缺失 | 模块行保留、状态 failed/disabled；状态/配置/历史保留；管理员决定清理 |
| 孤立文件 | `/data/tmp` 超过 24h 清理；`/data/modules/<id>` 无对应模块行时标记 orphan，不自动删除 |

SQLite 错误处理：

- `SQLITE_BUSY`：在 `busy_timeout` 内重试；仍失败返回 503 `storage_busy`，不静默丢写。
- `SQLITE_FULL`：进入只读保护，返回 `storage_full`。
- `SQLITE_CORRUPT`/`NOTADB`：停止写入，记录日志，提示恢复。
- 所有 DB 错误写 hub 日志；不把 SQL 原文返回给 API 调用方。

## 12. v1 限制与未来扩展

v1 不做：

- PostgreSQL/MySQL、多写者、多实例共享 DB。
- Redis/NATS/外部消息队列。
- 在线热备份/增量备份/PITR（每日 `VACUUM INTO` + 手动完整备份）。
- 数据库整体加密、字段级加密（模块 secrets 除外）。
- 每日备份自动包含模块数据目录；完整备份需停容器手动执行（见 7.2）。
- 备份上传对象存储/异地。
- 自动密钥轮换；v1 不做密钥轮换。
- 自动修复损坏 DB。

未来可以考虑：

- 迁移到 PostgreSQL 以支持多实例/更大规模。
- 对象存储保存大对象/图片，DB 只存引用。
- 数据库加密/密钥管理集成。
- 增量备份与恢复演练自动化。
- 模块数据目录的统一归档与恢复。
