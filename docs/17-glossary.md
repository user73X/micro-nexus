# 17. 术语表

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [01 需求分析](01-requirements.md) · [02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [05 能力模型](05-capability-model.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [09 Web UI](09-web-ui.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [13 部署](13-deployment.md) · [14 测试策略](14-testing.md) · [15 路线图](15-roadmap.md) · [16 设计决策](16-decisions.md)

本表统一文档、API、协议和代码中的术语。中文用于叙述，英文标识用于字段、能力名、错误码和 API。**“模块”与“插件”同义，但本项目统一使用“模块”。**

## 1. 核心概念

| 中文 | 英文标识 | 说明 |
|---|---|---|
| 中枢 | kernel | 不可替换的运行时：模块生命周期、能力注册/路由、契约校验、SQLite、调度时钟、规则求值、API/鉴权、可观测性 |
| 模块 | module | 放在 `modules/` 下、由中枢按 manifest 拉起的独立子进程；自带依赖，提供能力或产生事件 |
| 插件 | plugin | 与“模块”同义；文档统一用“模块”，避免两个词混用 |
| 模块清单 | manifest / `module.yaml` | 模块的静态声明：id、版本、运行时、能力、配置 schema、secret 名称等 |
| 能力 | capability | 模块对外提供的、注册到中枢的命名操作；有输入/输出 JSON Schema；全局唯一 |
| 能力定义 | capability definition | 中枢持久化的契约：名称、输入/输出 schema、`side_effects`、`idempotent`、描述；首次注册后冻结 |
| 提供者 | provider | 当前绑定到某个能力的模块；一个能力同一时刻最多一个提供者 |
| 绑定 | binding | 某模块成为能力的当前 provider；V2 由显式 `publish` 建立、`unpublish`/`disable` 解除，能力定义保留 |
| 声明 | declared | 模块 manifest 中 `provides` 的能力名；尚未发布时定义可能不存在 |
| 发布 | publish | V2 操作：创建/校验能力定义并绑定 provider；启用模块本身不发布 |
| 撤回 | unpublish | 解除 provider 绑定，能力变 `no_provider`，定义保留 |
| 删除能力 | delete capability | 无 provider、无 enabled 模块硬依赖、无 enabled 规则引用时硬删除能力定义 |
| 硬依赖 | `requires` | 模块级声明的必需能力；模块只能调用其中能力，enabled 期间阻塞这些能力删除 |
| 发布选择 | selection | 模块希望发布哪些能力；与 active provider 分离，disable 后保留，重新 enable 不自动发布 |
| 缺失依赖 | `missing_requirements` | enabled 模块的 `requires` 中无定义/无 provider 的能力列表；模块状态降级 |
| 能力注册表 | capability registry | 中枢维护的能力目录 + provider 绑定；是模块发现能力的唯一入口 |
| 契约 | contract | 能力的名称、输入/输出 schema 与语义；能力名就是契约标识，不设路由版本号 |
| schema | JSON Schema | 能力和配置的结构描述；v1 使用 JSON Schema 2020-12，自包含 |
| 副作用 | `side_effects` | 能力语义标记：`read` / `write` / `control`；属于冻结的契约 |
| 幂等 | `idempotent` | 能力语义标记：相同输入重复调用是否安全；属于冻结的契约 |
| 能力状态 | `capability_status` | 查询能力是否存在、是否有 provider、是否 degraded/deprecated 的预检视图 |
| 多来源 | multi-source | 同一领域有多个来源时使用多个不同能力名，如 `workday.a.is_workday` 与 `workday.b.is_workday`；中枢不做聚合 |

## 2. 生命周期与协议

| 中文 | 英文标识 | 说明 |
|---|---|---|
| 按需启动 | `on_demand` | 模块在首次调用时拉起，空闲 60s 后退出；适合请求-响应型模块 |
| 常驻 | `resident` | 模块在启用时启动，心跳保活、崩溃重启；适合 MQTT/WebSocket 等需要长连接的模块 |
| 调用（中枢→模块） | `invoke` | 中枢把能力调用发给模块的协议方法；模块只有这一个入口 |
| 调用（模块→中枢） | `call` | 模块请求中枢路由另一个能力；逻辑直连、物理经中枢 |
| 初始化/握手 | `init` | 模块启动后的第一个请求；中枢注入 config、secrets、data_dir，模块返回协议版本与能力列表 |
| 取消 | `cancel` | 中枢通知模块中止某个 `invoke`；模块应返回 `cancelled`，否则强杀 |
| 关闭 | `shutdown` | 中枢要求模块优雅退出；宽限后杀进程树 |
| 心跳 | `ping` / heartbeat | resident 模块的健康检查；连续失败触发重启 |
| 子进程 | child process | 中枢拉起的模块进程；是故障隔离边界，不是安全沙箱 |
| 模块根目录 | module root / `modules_dir` | 模块目录的允许根路径，默认 `/app/modules`；所有模块路径必须在其下 |
| 模块数据目录 | `data_dir` | 内核为模块分配的私有持久化目录，默认 `/data/modules/<module_id>/` |
| 标准输入输出 | stdio | 中枢与模块通过 stdin/stdout 传输协议；stdout 只走 JSON Lines，stderr 走日志 |
| JSON Lines | JSON Lines | 一行一个 JSON 对象的流式格式；单行上限 1 MiB |
| 信封 | envelope | 协议消息外壳：`v`、`type`、`id`、`method`、`params`，响应含 `ok`/`result`/`error` |
| 追踪 id | `trace_id` | 一次调用链/规则执行的关联 id；跨模块调用自动传播 |
| 超时 | timeout / deadline | 调用方给的时间预算；排队、冷启动、执行都计入；由内核 watchdog 强制执行 |
| 看门狗 | watchdog | 内核中独立于主事件循环的超时执行线程，负责杀超时子进程 |
| 重启退避 | restart backoff | resident 崩溃后的重启间隔：1/2/4/8/16/30/60s；5 次/5 分钟失败后 disabled |
| 全局子进程上限 | global child cap | 同时存活的模块子进程上限，默认 4 |

## 3. 调度、任务与数据

| 中文 | 英文标识 | 说明 |
|---|---|---|
| 事件入口 | ingress | 内核提供的 HTTP 事件接入端点；外部系统 POST 事件，不需要为每个来源写监听模块 |
| 事件 | event | `{id, source, type, occurred_at, payload, trace_id?}` 的 JSON 通知；v1 是 at-most-once，不是强契约 |
| 发送事件 | `emit` | 模块向中枢发事件；模块不订阅事件 |
| 规则 | rule | 触发器 + 条件 + 动作的声明式数据；由内核求值，不是模块 |
| 触发器 | trigger | 规则的触发来源：cron、interval、event、manual（v1 范围以 06 为准） |
| 动作 | action | 规则执行时调用一个能力；可以有多个 step |
| 任务 | job | 一次规则执行或手动触发的记录；包含状态、耗时、错误、trace_id |
| 步骤 | step | job 内的一个动作；有独立状态、输入/输出摘要、重试 |
| 状态 | state | 内核提供的 namespaced JSON 持久化，分模块状态（按 `module_id`）和规则局部状态（按 `rule_id`）；都不是跨模块契约 |
| 命名空间 | namespace | 模块状态内的逻辑分组（如 `cache`/`checkpoint`）；实际隔离由 `(module_id, namespace, key)` 保证，namespace 不是模块 id |
| 规则局部状态 | rule_state | 规则 `state.get`/`state.set` 使用的独立作用域；按 `rule_id` 隔离，不是模块状态 |
| TTL | time-to-live | 模块 state 的可选过期时间（60s–30d）；过期后读取视为不存在；规则状态无 TTL |
| 保留期 | retention | 日志/事件/任务/审计等数据的保存期限；到点清理 |
| 至少一次/至多一次 | at-least-once / at-most-once | v1 事件是 at-most-once：崩溃可能丢一次触发；能力调用失败由调用方决定是否重试 |
| 聚合模块 | aggregator module | 可选模式：一个模块调用多个来源能力并合并，对外提供一个新的单一能力；不是内核行为 |

## 4. 生命周期状态与错误码

| 中文/标识 | 说明 |
|---|---|
| `disabled` | 模块已登记但未启用；不发布能力 |
| `starting` | 子进程已拉起，等待 `init` 握手 |
| `ready` | 模块可用；on_demand 未运行时也表示“可被拉起” |
| `degraded` | provider 已绑定但健康异常，或 enabled 模块缺少 `requires` 能力；调用可能失败 |
| `failed` | 启动或运行失败；等待重试或人工处理 |
| `conflict` | 模块 ID 重复或无法自动解决的冲突；不绑定能力，需管理员修正 |
| `missing` | 模块目录消失；自动解绑 provider，定义保留 |
| `stopping` | 正在优雅关闭/杀进程 |
| `restart_required` | 标志位（不是状态）：manifest 已变化，需禁用/启用后生效 |
| `capability_not_found` | 能力从未注册到中枢 |
| `no_provider` | 能力已注册，但当前没有 provider 绑定；调用方应能感知 |
| `capability.unbound` | 系统事件：能力被解绑；UI 告警键为 `capability.no_provider` |
| `deprecated` | 能力/能力名已标记弃用；与 `active`/`no_provider`/`degraded` 独立，仍可调用但 UI 提示迁移 |
| `provider_unavailable` | 有 provider，但模块启动失败/重启中/不可用；通常可重试 |
| `capability_conflict` | 同名能力已有 provider，第二个模块发布失败 |
| `schema_mismatch` | 同名能力的 schema/语义与已冻结定义不一致 |
| `capability_has_provider` | 删除能力时仍有 provider；先 unpublish/disable |
| `capability_in_use` | 删除能力时仍被 enabled 模块 `requires` 或 enabled 规则引用 |
| `undeclared_dependency` | 模块调用了未在 `requires` 中声明的能力 |
| `module_missing` | 模块目录/manifest 已丢失；enable/restart 拒绝执行，可扫描后移除 |
| `invalid_input` / `invalid_output` | 输入/输出不符合能力 schema |
| `timeout` | 超过调用预算 |
| `cancelled` | 调用被取消 |
| `provider_error` | 模块执行返回错误；details 中可带模块侧错误信息 |
| `depth_exceeded` / `cycle_detected` | 调用链超过深度 5 / 检测到环 |
| `secret_missing` | manifest 声明的必需 secret 缺失 |
| `hot swap` | 能力提供者热切换；**V1/V2 不支持**，替换是“停旧→启新”的受控替换 |

## 5. 安全与鉴权

| 中文 | 英文标识 | 说明 |
|---|---|---|
| 管理员 | admin | v1 唯一的管理账户；拥有管理 API/UI 全部权限 |
| 会话 | session | 管理员登录后的签名 cookie；空闲 12 小时、绝对 7 天过期 |
| CSRF | CSRF | 跨站请求伪造防护；cookie 写操作必须带 session 绑定的 token |
| API token | token / `nx_...` | 外部客户端使用的 bearer token；只显示一次，数据库存哈希 |
| 前缀 | `token_prefix` | token 前几位，用于 UI 识别；不是完整 token |
| scope | scope | token 权限范围：`capability:call:<name>`、`capability:call:*`、`event:ingress:<source>`、`rules:run:<rule_id>`；最小权限 |
| Bearer | Bearer token | `Authorization: Bearer nx_...` 的传法；禁止放 URL |
| 密钥 | secret | 模块所需的外部凭据；manifest 只写名字，值由中枢加密存储 |
| Fernet | Fernet | 对称加密方案；密钥文件 `/data/secret.key`，权限 0600 |
| 脱敏 | redaction | 日志/审计中对 secret、token、Authorization 等做掩码 |
| 信任边界 | trust boundary | 同容器同用户；模块可信；子进程不是沙箱 |
| 沙箱 | sandbox | 隔离不可信代码的机制；**v1 不提供**，第三方模块需未来容器化 |
| RBAC | role-based access control | 多用户角色权限；**v1 不提供**，只有单管理员 |
| 审计 | audit log | 登录、模块启停、token/规则/secret 变更、能力调用的记录 |

## 6. UI、运维与部署

| 中文 | 英文标识 | 说明 |
|---|---|---|
| 管理台 | Web UI / admin UI | 内核自带的管理前端；逻辑上是调用管理 API 的客户端，不是运行期模块 |
| 服务端渲染 | SSR | Jinja2 在服务端生成 HTML；v1 的管理台方式 |
| HTMX | HTMX | 通过 HTML 属性做局部更新，不引入 Node 构建链 |
| SSE | Server-Sent Events | 管理台/管理员客户端读取事件或状态更新的单向流；不是模块事件订阅 |
| 健康端点 | `/healthz` / `/readyz` | 进程存活 / 依赖就绪检查；不返回敏感信息 |
| 指标 | metrics | 可选 Prometheus 文本端点（`/api/v1/metrics`，可配 `/metrics` 别名）；低基数、内网访问 |
| 反向代理 | reverse proxy | Caddy/Nginx 负责 TLS、访问控制，转发到 8080 |
| 单容器 | single container | 中枢与模块同 Docker 容器；v1 部署基线 |
| 镜像 | image | 固定 tag 的 Docker 镜像；含 Python/uv/tini 与中枢代码 |
| 迁移 | migration | SQLite 表结构变更脚本；启动时幂等执行 |
| 备份 | backup | 每日 `VACUUM INTO` + key/config；含密钥，按最高敏感级别保护 |
| 恢复 | restore | 停容器 → 恢复 `/data`/模块 → 启动 → `/readyz` → 验证 |
| SDK | module SDK | 模块侧协议封装；v1 主推 Python，协议本身语言无关 |
| 模块测试器 | `nexus-module-test` | 本地验证 manifest/握手/能力声明/关闭的 CLI |
| 模块面板 | module panel | 模块贡献 UI 页面；**v1 不支持**，二期再议 |

## 7. 同义词与禁用词

| 说法 | 处理 |
|---|---|
| 插件 | 与“模块”同义；文档统一写“模块” |
| 私有能力 / 内部能力 | **不存在**。模块内部函数可以私有，但一旦声明为能力就是全局公开契约 |
| 能力版本号 | 不用于路由；能力名就是契约。schema 变化注册新能力名 |
| 多提供者 / binding | **v1 不支持**。一个能力同时只有一个 provider；同名冲突直接拒绝 |
| 热切换 | **v1 不支持**。使用“受控替换”：停旧 → 启新 |
| 模块事件订阅 | **v1 不支持**。模块只 `emit`；消费由规则转成能力调用。客户端可通过 API/SSE 读事件 |
| 外部模块运行时 | **v1 不支持**。模块都是同容器子进程 |
| 微服务 / 多容器 | 不是 v1 架构；单容器 + 子进程 |
| 多用户 / RBAC | **v1 不支持**；单管理员 |
| profile | 不作为 v1 的独立概念；数据形状由能力 input/output schema 描述 |
| state 当跨模块契约 | 不允许；跨模块数据交换走能力 |

## 8. 命名约定

| 对象 | 约定 | 示例 |
|---|---|---|
| 能力名 | 小写 ASCII，点分，至少两段、≤128 字符；正则 `^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$` | `workday.a.is_workday` |
| 模块 id | 小写 ASCII，连字符，2–64 字符；正则 `^[a-z][a-z0-9-]{1,63}$`；保留 `kernel/core/hub/nexus/system/admin` | `workday-a` |
| 错误码 | 小写 snake_case | `no_provider`、`schema_mismatch` |
| JSON/YAML 字段 | snake_case | `idle_timeout_ms`、`side_effects` |
| API 路径 | 小写、复数资源、`/api/v1/` 前缀 | `/api/v1/capabilities/{name}/invoke` |
| scope | `resource:action:<target>` 或 `event:ingress:<source>` | `capability:call:eink.refresh`、`event:ingress:eink-gw` |
| 环境变量 | `NEXUS_` 前缀，大写下划线 | `NEXUS_LOG_LEVEL` |
| 时间 | RFC3339；数据库存 UTC，UI 按配置时区展示 | `2026-11-30T21:00:00Z` |
| 时区 | IANA 名称 | `Asia/Shanghai` |
| 事件 type | 小写点分，建议 `domain.action` | `module.degraded` |
| id | 不透明字符串；日志/审计中按原样传递 | `trace_id`、`job_id` |

## 9. 文档索引

| 编号 | 文档 | 内容 |
|---|---|---|
| 01 | [需求分析](01-requirements.md) | 目标、非目标、场景、功能/非功能需求、验收标准 |
| 02 | [系统架构](02-architecture.md) | 上下文、内核/模块边界、运行时、数据流、技术栈 |
| 03 | [模块契约](03-module-contract.md) | manifest、能力声明、schema、发现/启用/禁用 |
| 04 | [运行协议](04-runtime-protocol.md) | JSON Lines、握手、调用、取消、生命周期、错误码 |
| 05 | [能力模型](05-capability-model.md) | 注册/绑定、调用语义、无提供者、多来源、内置函数 |
| 06 | [调度与规则](06-scheduling-and-rules.md) | 调度器、触发器、任务模型、规则 DSL、表达式 |
| 07 | [状态与事件](07-state-and-events.md) | 模块私有状态、事件总线、ingress、保留策略 |
| 08 | [API 与鉴权](08-api-and-auth.md) | HTTP API、令牌、scope、SSE、错误格式 |
| 09 | [Web UI](09-web-ui.md) | 管理台页面、HTMX、表单、规则编辑器 |
| 10 | [存储设计](10-storage.md) | SQLite 表结构、迁移、保留、备份、加密 |
| 11 | [安全模型](11-security.md) | 信任边界、密钥、权限、审计、网络暴露 |
| 12 | [可观测性](12-observability.md) | 日志、任务历史、调用审计、指标、排障 |
| 13 | [部署](13-deployment.md) | Docker Compose、卷、模块环境、升级、备份 |
| 14 | [测试策略](14-testing.md) | 单元/契约/集成/E2E、mock 模块、CI |
| 15 | [路线图](15-roadmap.md) | 阶段、MVP、验收标准、风险、未来工作 |
| 16 | [设计决策](16-decisions.md) | ADR 列表与理由 |
| 17 | [术语表](17-glossary.md) | 中英文术语与约定（本文） |
