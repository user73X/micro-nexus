# 15. 路线图

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [09 Web UI](09-web-ui.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [13 部署](13-deployment.md) · [14 测试策略](14-testing.md) · [16 设计决策](16-decisions.md)

v1 按“内核先稳定、再调度、再数据/事件、再 UI、最后加固”的顺序交付。每个阶段必须能独立验收，不把“等 UI 做完再一起测”作为理由。本文只给阶段与验收标准，不给日期和人天估算。

## 1. 阶段总览

| 阶段 | 目标 | 主要交付 | 依赖 |
|---|---|---|---|
| 1 | 内核骨架与模块运行时 | manifest、能力注册/绑定、on_demand、stdio 协议、SQLite、最小 API、mock 模块 | 无 |
| 2 | 调度与规则 | 调度时钟、任务队列、规则 DSL、cron/表达式、job/step、手动触发 | 阶段 1 |
| 3 | 数据与事件 | state、事件总线、ingress、resident 模块、通知能力示例 | 阶段 2 |
| 4 | 管理界面 | 登录/CSRF、模块/能力/规则/任务/日志/事件页、token/设置、密钥管理 | 阶段 1–3 |
| 5 | 加固与交付 | 安全、备份、指标、性能、测试、文档、部署验收 | 阶段 1–4 |

## 2. 阶段一：内核骨架与模块运行时

### 目标

让一个外部模块可以被扫描、校验、启用、注册能力、被调用，并在超时/崩溃后不拖垮内核。

### 交付物

- Python 3.12 + FastAPI + SQLite 项目骨架；`uv` 锁定依赖；配置加载（默认值 < `config.yaml` < `NEXUS_*`）。
- SQLite 迁移框架（原生 SQL，幂等）；核心表：`modules`、`capabilities`、`capability_providers`、`settings`。
- `modules/` 扫描器：`module.yaml` 严格解析、路径约束、manifest 校验、默认 disabled。
- 能力注册表：能力定义持久化、provider 绑定/解绑、`schema_mismatch`/`capability_conflict`/`no_provider`。
- on_demand supervisor：spawn、`init` 握手、`invoke`、`cancel`、idle shutdown、超时杀进程树、全局子进程上限。
- JSON Lines 协议：`init`/`invoke`/`cancel`/`ping`/`shutdown`；`call`/`emit`/`state.*`/`capabilities.list` 可先留方法位，阶段三补齐行为。
- 最小 API：`/healthz`、`/readyz`、`GET /api/v1/modules`、`GET/POST /api/v1/capabilities`、`POST /api/v1/capabilities/{name}/invoke`。
- Python 模块 SDK 骨架：协议读写、握手、错误映射、stdin EOF 退出。
- `mock-echo` 模块 + 最小 Dockerfile/Compose 启动验证。

### 验收标准

- 合法模块可扫描、启用、注册能力；非法 manifest/路径逃逸被拒绝。
- 同名能力第二个 provider 启用失败，已有 provider 不受影响。
- 能力无提供者时调用返回 `no_provider`，`capability_status` 可预检。
- on_demand 模块调用时拉起、空闲 60s 退出；启动/调用超时能杀进程树。
- 输入/输出按 JSON Schema 校验；非法输出返回 `invalid_output`。
- 重启中枢后能力定义与模块启用状态仍存在。
- Docker 单容器启动，`/readyz` 通过，`mock-echo` 可被调用。
- 单元/契约测试覆盖注册表、manifest、协议错误、超时。

### 依赖与风险

- 依赖：无。
- 风险：协议/信封字段反复、schema 哈希规范化、Windows/Linux 进程行为差异。缓解：先冻结 04/03 的契约示例；Linux CI 优先。

## 3. 阶段二：调度与规则

### 目标

让“按时间/手动触发规则 → 调用能力 → 记录 job/step”的链路跑通。

### 交付物

- 调度器：持久化任务表、到点领取、错过补偿策略、重试/退避、单实例互斥。
- 规则 DSL：cron/interval/manual 触发器；条件/表达式；动作调用能力；规则存储、启用/禁用、版本。
- 表达式引擎：时间/日期/字符串/集合/比较/布尔；平台工具内置，不注册为能力。
- job/step 模型：状态、输入/输出摘要、耗时、错误、重试、trace_id。
- 手动触发 API/CLI。
- 最小任务查询 API：`GET /api/v1/jobs`、`GET /api/v1/jobs/{id}`。

### 验收标准

- cron 规则在配置时区正确触发；非法 cron 在保存时被拒绝。
- 任务按 step 顺序执行；失败按策略重试/终止；job 历史可查。
- 停机跨过触发点时，按策略 `skip`/`once`/`all` 处理（以 06 为准；`all` 最多 10 次）。
- 手动触发立即排队；重复触发有幂等键。
- 表达式错误不会导致调度器崩溃，job 记录明确错误。
- 时间相关测试用注入时钟，不靠 sleep。

### 依赖与风险

- 依赖：阶段一。
- 风险：调度语义（错过补偿、并发、时区）设计漂移；规则 DSL 范围膨胀。缓解：只做 cron/interval/manual + 表达式，不做可视化编排；事件触发器放阶段三。

## 4. 阶段三：状态、事件与 resident

### 目标

让模块能持久化自己的状态、产生事件；内核提供 ingress 和 resident 生命周期；规则可以由事件触发。

### 交付物

- state 存储：namespaced JSON、模块隔离、TTL/配额、管理员查看 API。
- 事件总线：`emit`、事件表、规则触发、SSE、保留 30 天、at-most-once 语义。
- ingress：`POST /api/v1/ingress/{source}` + token scope `event:ingress:<source>`；失败日志/指标。
- resident supervisor：启动、心跳、退避重启、5 次/5 分钟 disabled、`module.degraded` 事件。
- 事件触发器进规则 DSL；规则可按 event type/source 过滤。
- 通知能力示例模块（如 `notify.webhook`），用于验证“告警由规则调用模块能力”。

### 验收标准

- 模块 A 的 state 对模块 B 不可见；TTL 过期/配额上限行为明确。
- 合法 ingress 事件落库并触发规则；无 token/错误 scope/source 被拒绝。
- resident 模块启动、心跳、崩溃重启、disabled 流程可测；不产生僵尸进程。
- 事件 at-most-once：崩溃可能丢一次触发，文档明确，不实现重放。
- 通知示例通过规则调用成功；内核没有硬编码通知通道。

### 依赖与风险

- 依赖：阶段二。
- 风险：事件可靠性期望过高、state 与能力边界混淆。缓解：文档明确“事件不是强契约、跨模块数据走能力”；state 只做模块私有持久化。

## 5. 阶段四：管理界面

### 目标

让管理员不依赖命令行完成日常操作：登录、模块、能力、规则、任务、日志、事件、token、secret、设置。

### 交付物

- Jinja2 + HTMX 管理台；登录/退出、Argon2id、签名会话、CSRF、安全响应头。
- 页面：总览（含健康/告警卡片）、模块、能力（含试调用）、规则、任务/步骤、事件、状态、日志、设置、token、secret。
- 模块配置表单由 JSON Schema 自动生成；规则编辑用 YAML/文本 + 校验。
- token 创建/撤销/精确 scope（能力精确名/`*`、ingress source、规则 id）；secret 添加/轮换/删除。
- 任务/日志/事件筛选；`trace_id` 复制；总览告警卡片。
- 管理 API 与客户端 API 分离；API token 不能访问管理 API。

### 验收标准

- 登录、改密、会话过期、退出、CSRF 保护正常。
- 模块扫描/启用/禁用/重启；能力状态和 schema 可见；试调用成功/失败可读。
- 规则新建/编辑/禁用/手动触发；校验错误定位到行/字段。
- job/step、事件、状态、日志、总览健康卡片可查看；敏感字段脱敏。
- token 最小 scope 生效；撤销立即生效；secret 不出现在页面源码/日志。
- 窄屏可用；CSP 下页面/HTMX 正常。

### 依赖与风险

- 依赖：阶段一至三。
- 风险：UI 范围膨胀（可视化编排、模块自定义页面）。缓解：v1 不做可视化编排/模块 UI；只做表格、表单、YAML 编辑和只读视图。

## 6. 阶段五：加固与交付

### 目标

把“能跑”变成“敢长期自用”：安全、备份、指标、性能、测试和文档闭环。

### 交付物

- 安全加固：路径校验、日志脱敏、登录限速、token 审计、密钥轮换、安全响应头、部署清单。
- 备份/恢复：每日 `VACUUM INTO`、保留 7 份；完整 `/data` 备份；恢复演练脚本/步骤。
- 指标与健康：可选指标端点、`/healthz`、`/readyz`、UI 总览告警卡片。
- 性能/浸泡：频繁 spawn、事件洪峰、24h 浸泡；修复泄漏/僵尸/无界队列。
- 测试：单元/契约/集成/E2E 补齐；CI Linux 集成；覆盖率门禁。
- 文档：01–17 完整、交叉链接、示例可运行；部署/升级/回滚/排障 runbook。
- 发布物：固定 tag 镜像、Compose 示例、CHANGELOG、已知限制。

### 验收标准

- 安全检查清单全部通过；无 P0/P1 安全问题。
- 备份恢复演练成功；恢复后 `readyz` 通过、模块/规则可用。
- 指标端点（`/api/v1/metrics`，可配 `/metrics` 别名；若开启）可抓取；告警事件可在 UI 总览看到。
- 24h 浸泡无持续内存增长/无僵尸进程；日志/审计保留生效。
- CI 在 Linux 通过 lint/type/unit/contract/integration/e2e/image。
- 新机器按 13 部署文档可在 30 分钟内跑通 mock 场景（不含业务模块开发）。

### 依赖与风险

- 依赖：阶段一至四。
- 风险：加固被无限推迟、备份只写不演练、指标过度设计。缓解：把“恢复演练/安全清单/浸泡”作为阶段门禁；指标只做低基数核心项。

## 7. MVP 定义

MVP 不是“功能最少”，而是“能证明架构成立、且能每天用”的最小闭环：

- 阶段一、二、三完成；
- 阶段四的最小管理页完成：登录、模块、能力、规则、任务、日志、token、secret/设置；
- Docker 单容器部署；
- 至少 2 个模块（可以是 mock + 1 个真实模块）通过统一 manifest/能力契约接入；
- 一条定时规则可以调用能力并产出可观察结果；
- 出错时能通过 job/日志/能力状态定位；
- 备份/恢复至少手工跑通一次。

MVP 的验收场景建议：

1. 早间规则触发 → 调用数据能力 → 写规则局部 state（可选）→ 调用输出能力 → job 成功；
2. 禁用某个 provider → 调用方收到 `no_provider` → UI 告警可见；
3. 新增一个模块不改内核/已有模块，启用后即可被规则调用。

## 8. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 真实模块生态不足 | 平台只有 mock，无法证明价值 | 先做 1–2 个自用模块（数据源 + 输出）；提供 SDK/模板/`nexus-module-test` |
| 事件可靠性被误解 | 丢一次触发被当成 bug | 文档明确 at-most-once；关键数据走能力/state；不做重放直到有明确需求 |
| SQLite 并发/锁 | 事件洪峰/日志写入拖慢主流程 | 单写者、短事务、WAL、busy_timeout、批量写入；不引入多实例 |
| 超时/杀进程跨平台 | Windows 开发环境行为不一致 | 生产 Linux；CI Linux；POSIX 进程组/psutil 杀树；Windows 只编辑 |
| UI 范围膨胀 | 交付被可视化编排/自定义页面拖住 | v1 只做表格/表单/YAML 编辑；可视化/模块 panel 放未来 |
| 密钥管理复杂 | 轮换/备份出错导致模块不可用 | manifest 只写名字；init 注入；轮换按维护窗口；备份含 key 但加密 |
| 能力 schema 设计不当 | 冻结后难改，能力名膨胀 | 先定义少量核心能力；schema review；破坏性变化换新名；提供示例 |
| Docker + 模块 venv | Windows venv 挂载失败/权限问题 | 模块 venv 在 Linux 构建；模块目录只读；文档明确 |
| 无热切换 | 替换 provider 短暂不可用 | 接受维护窗口；替换流程显式；未来做显式 replace |
| 范围蔓延 | 变成通用 iPaaS，长期不交付 | 以 MVP 场景和阶段门禁约束；v1 非目标清单 |

## 9. 未来工作与开放问题

按优先级从高到低（不代表承诺）：

1. **显式热替换**：`replace` 事务，候选模块校验/健康检查/原子换绑/失败回滚；不做“后启用自动抢占”。
2. **第三方模块沙箱**：容器化/只读根/网络 allowlist/签名/能力权限模型。
3. **多用户与 RBAC**：用户、角色、按能力/模块的授权；v1 单管理员不预留半成品。
4. **事件可靠性增强**：去重、重放、至少一次、事件 schema 可选校验；先有明确用例。
5. **模块 UI 面板**：manifest 声明 panel（iframe/JSON Schema），内核渲染；不碰管理台核心页面。
6. **外部模块运行时**：远程 HTTP/队列模块；需要新的认证、超时和部署模型。
7. **指标/告警增强**：Prometheus 之外的长期存储、通知渠道模板；仍由模块/规则实现外部通知。
8. **AI 辅助规则**：自然语言生成/解释规则，落地为结构化 DSL；执行路径保持确定性、可审计。
9. **MCP/OpenAPI 兼容**：把能力目录暴露为 MCP tools 或 OpenAPI；先定映射与鉴权。
10. **多语言 SDK**：TypeScript/Go SDK；协议已经是 JSON Lines，重点是测试套件与错误码一致性。

开放问题（不阻塞 v1）：

- 能力目录是否需要“推荐命名/核心能力清单”的治理文件？
- state 的 TTL/配额默认值是否需要按模块类型区分？
- 是否需要“能力弃用”自动提醒调用方（基于调用图）？
- 模块 manifest 是否支持签名（第三方场景）？

## 10. v1 非目标

完整列表见 [16-decisions.md](16-decisions.md#adr-024-v1-非目标)。重点：

- 多用户/RBAC、多租户；
- 多中枢/分布式调度；
- 第三方模块安全沙箱；
- 能力热切换；
- 二进制/大对象能力返回；
- 可视化规则编排器；
- 模块自定义 UI 页面；
- 外部 HTTP 模块运行时；
- 事件重放/精确一次投递；
- 多提供者能力与中枢级聚合。

## 11. 阶段门禁（Definition of Done）

每个阶段结束前必须满足：

- [ ] 该阶段验收标准全部通过，有可复现的测试或手工记录。
- [ ] 新增/变更的契约已写入对应设计文档，并与 16 的 ADR 一致。
- [ ] 没有未处理的 P0/P1 缺陷；已知限制写入文档。
- [ ] Linux CI 通过；Docker 镜像可构建/启动。
- [ ] 升级前备份可用；至少做过一次恢复演练（阶段五必须）。
- [ ] 演示场景可在干净环境按文档跑通。

## 12. 相关决策

- ADR-011 生命周期与超时：[16-decisions.md](16-decisions.md)
- ADR-017 调度在核心：[16-decisions.md](16-decisions.md)
- ADR-019 Docker 单容器：[16-decisions.md](16-decisions.md)
- ADR-024 v1 非目标：[16-decisions.md](16-decisions.md#adr-024-v1-非目标)
- ADR-025 交付阶段：[16-decisions.md](16-decisions.md)
