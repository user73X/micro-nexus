# 09 Web UI

> 状态：设计基线 v1.0，2026-11-30  
> 实现备注（v1）：管理台采用 Jinja2 服务端渲染 + 少量原生 JS；HTMX 作为后续渐进增强，不引入 Node 构建链。API 与管理台解耦，后续可替换为 SPA。
> **V2**：模块详情增加“按能力发布/撤回”和 `requires` 满足状态；能力详情增加 required_by、规则引用、token 提示与删除按钮；设置页增加修改密码。详见 [18-V2 能力生命周期](18-v2-capability-lifecycle.md)。
> 相关文档：[02 系统架构](02-architecture.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [11 安全模型](11-security.md)

## 1. 定位

Web UI 是 micro-nexus 的**管理/运维台**，不是业务看板：

- 管理模块、能力、规则、任务、事件、状态、令牌和设置。
- 查看健康、排障、手动触发、重试/取消、审计。
- 不替代 Home Assistant 的家庭看板，也不替代墨水屏的展示页面；业务展示由对应模块/客户端负责。
- 逻辑上是内核的客户端；v1 随内核发布（Jinja2 + HTMX），不进入模块生命周期（ADR-018）。模块运行时故障时，管理台仍应可用。
- 单管理员、中文界面；不做多用户/RBAC（v1 非目标）。

## 2. 技术形态

| 项 | 设计基线 |
|---|---|
| 服务端 | FastAPI + Jinja2 模板 |
| 交互 | HTMX 局部刷新 + 少量原生 JS |
| 实时 | 原生 `EventSource` 连接 `/api/v1/stream`（SSE） |
| 静态资源 | 本地 vendored HTMX/CSS/字体；无 CDN、无 Node 构建链 |
| 前端可替换 | 管理 API 与 UI 解耦；未来可换 SPA，API 不变 |
| 认证 | 管理员会话 cookie + CSRF（见 [08 API 与鉴权](08-api-and-auth.md)） |

UI 路由使用与 `/api/v1` 相同的服务层；不是在前端再包一层业务逻辑。公开 API 仍是外部脚本/未来 SPA 的稳定契约。

## 3. 信息架构

### 3.1 导航

```text
+--------------------------------------------------------------------------+
| micro-nexus   [healthy]   Asia/Shanghai                  admin ▾  登出   |
+------------+-------------------------------------------------------------+
|  总览       |                                                             |
|  模块       |                                                             |
|  能力       |                       页面内容                              |
|  规则       |                                                             |
|  任务       |                                                             |
|  事件       |                                                             |
|  状态       |                                                             |
|  日志       |                                                             |
|  令牌       |                                                             |
|  设置       |                                                             |
+------------+-------------------------------------------------------------+
```

- 顶部：产品名、健康状态、时区、当前主体、登出。
- 侧栏：固定导航；移动端折叠为抽屉。
- 内容区：页头（标题、面包屑、主操作）+ 内容。
- SSE 断线时顶部显示“实时连接断开，正在重连”；恢复后自动刷新当前区域。

### 3.2 路由

| UI 路由 | 页面 | 主要数据来源 |
|---|---|---|
| `/ui/login` | 登录 | `POST /api/v1/auth/login`（服务端调用） |
| `/ui/` | 总览 | modules/capabilities/jobs/events/health |
| `/ui/modules` | 模块列表 | `GET /api/v1/modules` |
| `/ui/modules/{id}` | 模块详情 | module + capabilities + config + logs |
| `/ui/capabilities` | 能力目录 | `GET /api/v1/capabilities` |
| `/ui/capabilities/{name}` | 能力详情 | capability + calls |
| `/ui/rules` | 规则列表 | `GET /api/v1/rules` |
| `/ui/rules/new` | 新建规则 | validate/save |
| `/ui/rules/{id}` | 规则详情/运行历史 | rule + runs |
| `/ui/rules/{id}/edit` | 规则编辑 | validate/save/run |
| `/ui/jobs` | 任务列表 | `GET /api/v1/jobs` |
| `/ui/jobs/{id}` | 任务详情 | job + steps + logs |
| `/ui/events` | 事件列表 | `GET /api/v1/events` |
| `/ui/events/{id}` | 事件详情 | event |
| `/ui/state` | 状态查看/清理 | `GET /api/v1/state` |
| `/ui/logs` | 日志 | module/hub logs |
| `/ui/tokens` | 令牌 | `GET /api/v1/tokens` |
| `/ui/settings` | 设置 | `GET /api/v1/settings` |
| `/` | 重定向到 `/ui/` | — |

HTMX 局部请求使用同一路由 + `HX-Request: true` 返回片段；表单错误返回带错误标记的片段，成功返回重定向或更新后的片段。

## 4. 页面逐项

### 4.1 登录

- 居中卡片；只有密码输入（单管理员，无用户名）。
- 登录失败显示统一错误；触发限流时显示“尝试过多，请稍后再试”。
- 成功后跳转 `/ui/`；已登录访问登录页直接重定向。
- 会话过期后任意页面跳转登录，并保留 `next` 路径。
- 登录页不加载管理导航，不显示任何业务数据。

### 4.2 总览

目标：30 秒内判断“系统是否健康、哪里需要处理”。

| 区域 | 内容 |
|---|---|
| 健康卡片 | hub ready、DB 大小、磁盘余量、最近备份、时区、运行时长 |
| 模块卡片 | 总数、enabled、disabled、degraded/failed、`restart_required` |
| 能力卡片 | 总数、active、no_provider、deprecated、最近调用失败数 |
| 规则卡片 | 总数、enabled、最近 24h 运行/失败、排队 |
| 最近任务 | 最近 10 条：时间、规则/能力、状态、耗时、trace 链接 |
| 最近事件 | 最近 10 条：seq、时间、source、type |
| 告警 | `no_provider`、`module.degraded`、`storage.warning`、`restart_required`、备份失败 |
| 快捷操作 | 扫描模块、查看失败任务、查看 no_provider 能力 |

告警按严重度排序；点击跳转到对应过滤页。没有告警时显示“暂无告警”，不要留空白。

### 4.3 模块

列表：

- 列：id、名称、版本、lifecycle、状态、enabled、能力数、最近错误、更新时间。
- 筛选：状态、lifecycle、关键字。
- 操作：扫描、启用、禁用、详情。
- 新扫描到的模块默认 disabled；列表用“未启用”标记，并提供启用入口。
- manifest 变化且已启用时显示 `restart_required` 徽标。

详情页 tabs：

1. **概览**：manifest 摘要、runtime、lifecycle、健康、最近错误、能力绑定、最近日志。
2. **Manifest**：只读 YAML；版本/hash；`restart_required` 提示。
3. **能力**：该模块提供的已注册能力、状态、schema 链接；冲突/告警。
4. **配置**：JSON Schema 自动表单；保存后提示“需重启模块生效”；配置保存只改 DB，不热加载。
5. **日志**：模块 stderr、level、时间过滤、跟随最新。

操作：

- 启用：确认后调用 enable；若冲突/`schema_mismatch`，展示具体能力和错误，不显示“成功”。
- 禁用：确认；提示“该模块的能力将变为 `no_provider`，依赖规则会失败”；列出 `consumes` 和实际调用方。
- 扫描：重新扫描目录；结果以 toast 展示新增/更新/缺失模块；不自动启用。
- 配置保存：服务端按 JSON Schema 校验；错误定位到字段；保存成功后显示重启提示。
- v1 不提供模块自定义 UI 页面；详情页只展示内核统一信息。

### 4.4 能力

列表：

- 列：能力名、状态（active/no_provider/degraded/deprecated）、提供者（管理员可见）、side_effects、最近调用、调用方数量。
- 筛选：状态、关键字、side_effects。
- `no_provider` 能力用醒目但不刺眼的徽标；点击筛选依赖它的规则。

详情：

1. **状态**：`active`/`no_provider`/`degraded`/`deprecated`；是否可调用；最近错误。
2. **契约**：description、input/output schema（可展开 JSON）、`idempotent`、`side_effects`、定义时间；schema 只读。
3. **提供者**：模块 id/版本/健康（管理员可见）；v1 不做热切换，替换入口只提示“先禁用旧模块再启用新模块”。
4. **调用图**：从 `capability_calls` 聚合的实际调用方（模块/规则/HTTP token/UI），以及被调用方；v1 用列表/缩进树，不做可拖拽图。
5. **试调用**：JSON 输入编辑器 + `mode: sync|async` + timeout；结果面板显示输出/错误/trace/耗时；`no_provider` 时仍允许点击以看到明确错误，或直接提示。
6. **最近调用**：时间、caller、状态、耗时、trace；跳转任务/日志。

能力名是全局唯一契约，UI 不提供“改名”或“编辑 schema”；变更只能注册新能力。

### 4.5 规则

列表：

- 列：id、名称、enabled、trigger 摘要、tags、最近运行状态/时间、下次预计触发（可计算则显示）。
- 筛选：enabled、trigger type、tag、关键字。
- 操作：新建、启用/禁用、编辑、手动运行、删除。

编辑器（新建/编辑共用）：

- 单栏 monospace textarea；服务端校验；错误列表带行/列（能定位时）和字段路径。
- 顶部工具：校验、保存（生成新版本）、另存为副本、手动运行、查看历史。
- 右侧/下方提示：可用能力名（带 no_provider 标记）、表达式函数速查、示例模板。
- 不做可视化编排；v1 不引入 Node/CodeMirror 构建链。
- 保存前必须通过 YAML/表达式/能力存在性校验；`no_provider` 允许保存但显示警告。
- 删除/禁用/手动运行需要确认；删除为软删除并禁用。

AI 辅助面板：

- 设置中配置 `ai.assist_capability`（一个已注册的 AI 文本生成能力）；没有提供者时面板禁用。
- 用户输入自然语言需求 → 调用 AI 能力 → 候选 YAML/解释/修改建议。
- 候选内容只进入编辑器，不自动保存、不自动运行；必须走同一套校验。
- 记录操作者、trace_id、使用的 AI 能力；AI 不在调度执行路径中。

历史：

- 版本列表（version、时间、操作者、摘要）；可查看旧 YAML，不可直接回滚覆盖（可复制为新版本）。
- 运行历史：job 列表，跳转任务详情；显示 rule_version。

### 4.6 任务

列表：

- 筛选：status、kind（rule/invoke）、rule_id、capability、trace_id、时间范围。
- 列：id、kind、状态、规则/能力、开始时间、耗时、trace。
- 状态徽标颜色区分 queued/running/succeeded/failed/cancelled/skipped。

详情：

1. 头部：状态、kind、rule+version 或 capability、attempt、trace、创建/开始/结束时间、错误。
2. 触发快照：trigger、input（JSON）。
3. Steps 表：序号、step id、action、状态、attempt、耗时；点击展开输入/输出/错误/日志。
4. 日志：该 job 的 step 日志 + 关联 hub 日志；按 level 过滤。
5. 操作：取消（queued/running）、重试（生成新 job，`retry_of` 指向原 job）、查看关联事件/能力调用。
6. SSE：运行中自动更新状态与当前 step；失败时高亮错误。

`skipped` job 显示 skip_reason（when_false/concurrency_skip）；不显示“重试”作为默认操作。

### 4.7 事件

列表：

- 筛选：source、type、时间范围、trace_id、seq 范围。
- 列：seq、received_at、source、type、trace。
- 分页：`before_seq`（旧→新）默认最新在前；实时模式用 `after_seq` 追加。
- 侧栏“Ingress sources”：已观察到的 source、最近事件时间、对应 token 前缀/是否撤销（管理员可见）；点击筛选。

详情：

- 信封字段、payload JSON、trace。
- 关联：由该事件创建/匹配的 job（按 `trigger.event_id` 查）、相关能力调用。
- 只读；没有“重放”按钮（v1 不支持重放）。
- 明确提示“事件不是强契约，保留 30 天；规则触发 at-most-once”。

### 4.8 状态

- 顶部：模块选择器、配额使用（大小/键数）、TTL 说明。
- 模块状态：命名空间 tabs → key 列表（key、大小、版本、updated_at、expires_at）；详情 JSON；删除单键/清理过期。
- 规则状态：单独 tab（按规则分组），只读 + 清理；调度器保留键（`__scheduler.*`）默认隐藏/只读。
- 管理员只读 + 清理，不能编辑 value；界面明确“这是模块私有状态，不是跨模块契约”。
- 删除需要二次确认；显示影响（owner 模块可能重建/失效）。
- 配额接近上限时显示告警；`storage_full` 时清理入口置顶。

### 4.9 日志

- Tabs：模块日志、Hub/系统日志。
- 筛选：module、level、时间范围、trace_id、job_id、关键字。
- 跟随最新（tail）开关；SSE 追加；暂停时缓存新行提示。
- 单行展开 fields/JSON；长日志截断并提供“查看完整”。
- 敏感字段（token/secret/password/Authorization）服务端已脱敏，UI 不再展示原文。
- 导出/下载 v1 不做；可复制当前筛选结果。

### 4.10 令牌

- 列表：名称、前缀 + 末 4 位、scopes、创建/最近使用/过期/状态；不显示明文。
- 创建：名称、scopes 多选（能力调用/事件 ingress/规则运行）、过期时间（默认 90 天，最长 365 天）；说明每个 scope 的风险。
- 创建成功：一次性展示完整 token + 复制按钮 + “关闭后无法再次查看”警告。
- 撤销：确认；立即生效；不影响已运行 async job（提示管理员可手动取消）。
- 不支持 `admin:*` scope；UI 不提供该选项。
- 空状态说明“外部脚本/设备接入需要 token”。

### 4.11 设置

| 分组 | 内容 |
|---|---|
| 常规 | 时区、界面语言（v1 中文）、实例标识 |
| 保留 | events/jobs/capability calls/logs/audit 天数、备份保留份数 |
| 限制 | job 并发/队列、step 上限、表达式长度、事件队列、速率限制 |
| 存储 | DB 大小、磁盘余量、模块状态配额、清理入口 |
| 备份 | 最近备份时间/大小、保留份数、失败告警；恢复步骤链接到部署文档 |
| AI 辅助 | `ai.assist_capability` 能力名；是否启用 |
| 安全 | 签名会话空闲/绝对过期（12h/7d）、登录限流；修改密码入口 |
| 危险区 | 清理状态、清理事件/日志（二次确认） |

- 设置项按 allowlist 保存；未知 key 拒绝。
- 敏感值（密码哈希、secrets）不返回、不回显；只显示“已设置”。
- 保存后部分设置即时生效（时区/保留/限流），部分需重启（cookie Secure、服务器端口等）并显示提示。

## 5. 通用交互

### 5.1 JSON Schema 配置表单

- 自动生成：`string`（text/textarea）、`number`/`integer`、`boolean`、`enum`（select）、`object`（fieldset）、基础类型数组；支持 `title`/`description`/`default`/`required`/`min`/`max`/`pattern`。
- 复杂结构（`oneOf`/`anyOf`、对象数组、嵌套 map、未知关键字）回退为 JSON 编辑器 + “格式化/校验”。
- 服务端校验权威；前端只做即时提示；错误按字段路径显示。
- 保存前显示差异摘要；保存后提示“需重启模块”。
- Secrets 单独区域：只显示名称和“已设置/未设置”，输入不回显。

### 5.2 规则编辑器

- textarea + 服务端校验；行/列错误；不做语法高亮/自动补全（v1）。
- 模板/示例下拉；插入到光标处。
- 保存生成新版本；未保存离开提示。
- 危险操作（删除、禁用、手动运行）二次确认。
- 手动运行可填 JSON input；结果显示 job 链接。

### 5.3 实时刷新

- 原生 `EventSource` 连接 `/api/v1/stream`；断线指数退避重连（1s/2s/5s/10s，最大 30s）。
- 收到事件后按页面节流刷新（列表最多 1 次/秒；详情即时）。
- SSE 不可用时降级为 5s 轮询当前页面关键数据；顶部显示“实时连接不可用”。
- 不把 SSE 当业务事件订阅；模块仍只有 `invoke` 入口。

### 5.4 可用性与可访问性

- 中文文案；日期/时间按管理员时区展示，悬停显示 UTC。
- 响应式：≥1200px 侧栏常驻；768–1199px 可折叠；<768px 抽屉导航、表格横向滚动/卡片化。
- 空状态给出下一步操作（如“还没有模块，点击扫描”）。
- 错误页/错误片段包含 trace_id 和“复制”按钮。
- 加载态：HTMX indicator、按钮禁用、骨架屏（列表）。
- 表单 label、键盘可达、对比度、焦点可见；危险按钮不使用仅靠颜色区分。
- 不做暗色主题（v1）；预留 CSS 变量。

### 5.5 安全

- 会话 cookie（`nx_session`，签名）+ `nx_csrf` + CSRF header：所有写操作带 `X-CSRF-Token`（HTMX 全局 header 或表单 hidden）；登录页除外。
- Jinja2 自动转义；JSON 查看器转义；禁止对用户数据使用 `|safe`；CSP 限制脚本来源。
- 单管理员：没有只读角色；所有写操作都按管理员处理。
- Secrets/token 不回显；创建 token 只显示一次。
- 审计：登录、启停模块、保存规则、运行规则、创建/撤销 token、清理状态/日志。
- 会话过期后写操作返回登录页/错误片段，不丢用户输入（尽可能保留草稿）。
- UI 不直接拼接 SQL/命令；所有操作经服务层。

## 6. v1 不做与未来扩展

v1 不做：

- 模块自定义 UI 页面/panel；只提供统一管理页。
- 可视化规则编排器、拖拽 DAG。
- 多用户、RBAC、只读账号。
- 暗色主题、国际化（仅中文）。
- 独立 SPA/Node 构建链。
- 业务看板（家庭状态、墨水屏预览等）；这些由 HA/模块/独立客户端负责。

未来可以考虑：

- 模块 UI panel：manifest 声明 panel（iframe 或 JSON Schema 表单），内核渲染；模块不碰管理台核心页面。
- 可视化规则编辑器（生成同一套 YAML）。
- 暗色主题、i18n、多用户与只读角色。
- 使用同一管理 API 的 SPA 前端；HTMX 页面作为轻量默认实现。
- 更丰富的调用图/依赖图可视化。
