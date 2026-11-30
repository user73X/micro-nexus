# 14. 测试策略

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [05 能力模型](05-capability-model.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [13 部署](13-deployment.md) · [16 设计决策](16-decisions.md)

测试目标不是“覆盖率好看”，而是保证三件事：**契约不漂移、生命周期可控、失败可解释**。v1 不接真实外部 API 做测试；所有模块用 mock/夹具替代，真实模块只在手工验收或受控 E2E 中接入。

## 1. 测试金字塔

| 层 | 占比（参考） | 范围 | 速度 |
|---|---|---|---|
| 单元测试 | ~55% | 注册表、manifest、schema、表达式、cron、超时/退避、路径、token | 毫秒 |
| 契约测试 | ~15% | manifest 夹具、schema 冻结、协议信封、错误码、SDK 一致性 | 毫秒~秒 |
| 集成测试 | ~25% | 真实子进程、SQLite、调度器、事件、API、生命周期 | 秒 |
| E2E / 手工 | ~5% | Docker Compose 整套、UI smoke、验收场景 | 分钟 |

原则：

- 能用单元测试验证的规则，不要用 E2E 验证。
- 涉及进程/信号/超时的，必须在 Linux 上测；Windows 原生只做编辑环境。
- 测试不依赖公网、真实 Todo/日历/HA/墨水屏服务；需要外部数据时用 mock 模块或 fixture。
- 每个失败测试必须能定位到错误码或日志字段，不允许“偶发失败、重跑就好”。

## 2. 单元测试

### 2.1 能力注册与 schema

- 新能力定义创建：名称合法、input/output schema 合法、状态 `no_provider`。
- 同名能力重复注册：第二个 provider 启用失败 `capability_conflict`，既有 provider 不受影响。
- schema 一致：规范化 JSON 哈希一致 → 允许绑定。
- schema 不一致：字段增删、类型变化、`required` 变化、`additionalProperties` 变化 → `schema_mismatch`。
- `side_effects`/`idempotent` 变化 → `schema_mismatch`（视作契约变化）。
- 能力名非法（大写、下划线开头、单段、含空格）→ `manifest_invalid`。
- 模块内重复声明同一能力 → `manifest_invalid`。
- 能力定义持久化：模块禁用/移除后定义仍在，状态变为 `no_provider`；重新绑定成功。

### 2.2 manifest 校验

- 合法 fixture：on_demand、resident、python、exec、带/不带 consumes。
- 非法 YAML：重复键、未知字段、类型错误、缺失必填。
- `runtime.type=python` 但缺少 `entry`/`venv`；`resident` 缺少 `restart`/`health`。
- 路径逃逸：`../`、绝对路径、符号链接指向模块目录外。
- 模块 id 非法/重复；版本非 semver；协议版本不支持。
- `secrets` 重复；`config.schema` 不存在或非法。

### 2.3 表达式与调度

- 表达式求值：布尔、比较、字符串、集合、时间函数、空值。
- 内置函数：`now()`、`today()`、`weekday()`、`format_date()`；不把它们当能力调用。
- cron 解析：`0 7 * * *`、`*/15 * * * *`、时区 `Asia/Shanghai`；非法表达式报错。
- 时区边界：跨日、UTC 与本地时间、无 DST 的中国时区、有 DST 的时区（仅表达式/调度正确性，不依赖真实时钟）。
- 错过补偿策略：`skip`（默认）/`once`/`all`（以 06 为准）——用假时钟验证；`all` 最多补 10 次。
- 重试/退避：最大次数、退避序列、最终失败；非幂等能力不自动重试。
- 手动触发：`POST /api/v1/rules/{id}/run` 立即排队；重复触发按并发策略创建 skipped job。

### 2.4 超时与生命周期

- 启动超时 → kill、`startup_failed`。
- 调用超时 → `timeout`，进程被杀；on_demand 下次可重启。
- 取消 → 模块返回 `cancelled`；不返回则 2s 后杀。
- 空闲超时 → shutdown；新调用到时重新拉起。
- resident 心跳失败 → 重启；退避序列；5 次/5 分钟 → disabled。
- 全局子进程上限：并发拉起不超过 4；排队超时。
- 父进程退出：模块 stdin EOF 后退出（Linux 集成测，不在单元层）。

### 2.5 状态与 token

- 模块状态 namespace 隔离：模块 A 不能读写 B 的 namespace（通过协议层/服务层拒绝）。
- 模块状态：单值 1 MiB、每模块 100 MB / 10,000 keys、TTL 60s–30d、`state.delete` 幂等；超出返回 `state_value_too_large`/`state_quota_exceeded`。
- 规则局部状态：单值 64 KiB、单规则 1000 keys / 10 MB；`__` 保留键不可访问；`state_quota_exceeded` 生效。
- token scope：`capability:call:*` 不能访问管理 API；`event:ingress:<source>` 只能写指定 source，不能读事件列表；`rules:run:<rule_id>` 只能触发指定规则。
- token 过期/撤销：请求立即 401。
- token 存储：数据库只有哈希、前缀、last4，无明文。
- 路径校验：`/data/modules/a` 不能匹配 `/data/modules/ab`。

## 3. 契约测试

### 3.1 Manifest 夹具

维护一组稳定的 manifest fixture，覆盖：

- 合法最小模块；
- 合法 on_demand + python；
- 合法 resident + exec；
- 冲突能力；
- schema 不一致；
- 路径逃逸；
- 非法 YAML/未知字段/重复键；
- 缺失 secret；
- 非法 runtime。

夹具放在 `tests/fixtures/modules/`，每个 fixture 有预期错误码。CI 中任何 manifest 规范变化都必须更新夹具。

### 3.2 能力 schema 冻结

- 第一次注册后，schema 哈希写入 DB。
- 同 schema 重新绑定 → 成功。
- 任何 schema 变化 → `schema_mismatch`，提示“请注册新能力名”。
- 旧能力名 deprecated 后仍可调用（直到删除），UI 有弃用标记。
- 新能力名可以与旧能力名并存，互不冲突。

### 3.3 运行协议

- 信封：`v`、`type`、`id`、`method`、`params`、`ok`、`result`、`error` 字段齐全。
- request/response/notification 三类；未知 method → `protocol_error`（或关闭连接）。
- 错误对象：`code`、`message`、`retryable`、`details`。
- 单行超 1 MiB → 拒绝/杀进程；非 JSON 行 → 协议错误。
- 非法状态机：未 `init` 就 `invoke`、`shutdown` 后发 `call`、重复 response id。
- 模块 stdout 只允许协议；stderr 不污染协议。

### 3.4 SDK 一致性套件

提供 `nexus-module-test`（Python SDK 内置 CLI）：

```bash
nexus-module-test ./modules/workday-a
```

它至少验证：

1. 能启动并 `init`，返回的 `protocol/module_id/capabilities` 与 manifest 一致；
2. 每个声明能力的 `input_schema`/`output_schema` 可加载；
3. `ping` 正常；
4. 未知能力调用返回结构化错误；
5. `shutdown` 后进程在宽限内退出；
6. 退出码 0/非 0 可被 CI 判断。

模块作者本地跑它，不依赖中枢实例；CI 在 Linux 跑同一套件。

### 3.5 错误码契约

- 所有调用错误码在 [04-runtime-protocol.md](04-runtime-protocol.md) 和 [05-capability-model.md](05-capability-model.md) 中列出。
- `no_provider`、`provider_unavailable`、`capability_not_found`、`timeout`、`invalid_input`、`invalid_output`、`cancelled`、`provider_error`、`depth_exceeded`、`cycle_detected` 至少各有 1 个测试。
- 错误码大小写/蛇形/拼写由测试固定，防止漂移。

## 4. 集成测试

集成测试用真实子进程 + 真实 SQLite（临时目录），不使用真实外部 API。

### 4.1 Mock 模块

| mock | 行为 | 用途 |
|---|---|---|
| `mock-echo` | 回显输入，返回固定结构 | 正常调用/能力注册 |
| `mock-sleep` | 睡眠 N 毫秒后返回 | 超时、取消、并发 |
| `mock-crash` | 调用中 `os._exit(1)` | 崩溃恢复/on_demand 重启 |
| `mock-slow` | 超过调用超时；可选忽略 cancel | 强杀/取消宽限 |
| `mock-resident` | 常驻、心跳、周期性 emit | resident 生命周期/重启 |
| `mock-invalid-output` | 返回不符合 schema 的输出 | `invalid_output` |
| `mock-bad-manifest` | 非法 YAML/路径逃逸 | 扫描/启用失败 |
| `mock-secret-reader` | 检查 init 中 secret，不打印；验证 env/argv 无 secret | 密钥注入 |
| `mock-conflict` | 与已有模块声明同一能力 | `capability_conflict` |
| `mock-chain` | 调用另一个 mock 能力 | 调用链/深度/环 |

### 4.2 生命周期场景

- 启用/禁用 on_demand：能力绑定/解绑，状态 `active` → `no_provider`。
- 启用/禁用 resident：进程启动、心跳、停止；禁用后能力 `no_provider`。
- 冲突：第二个模块启用失败，第一个继续可用。
- 替换：停旧 → 启新；中间 `no_provider`；schema 不一致拒绝。
- 崩溃：on_demand 下次调用重启；resident 退避重启；5 次失败 disabled。
- 超时/取消/强杀：进程树被杀，无僵尸进程；后续调用可恢复。
- 全局子进程上限：并发调用被排队，不超限。
- manifest 变化：标记 `restart_required`，不热加载。

### 4.3 调用链

- A → B 正常返回；B `no_provider` → A 收到 `no_provider`。
- 深度 5 内允许，第 6 层 `depth_exceeded`。
- A → B → A 形成环 → `cycle_detected`。
- deadline 逐层递减；父超时取消子。
- 输入/输出 schema 校验；非法输入不拉起模块。
- 跨模块调用审计写入 `capability_calls`，trace_id 一致。

### 4.4 调度与任务

- cron 到点生成 job；时区正确。
- 手动触发 `POST /api/v1/rules/{id}/run`；重复触发按并发策略创建 skipped job。
- job → step 顺序执行；某步失败 → 后续步骤按 `on_error` 处理；重试策略生效。
- 错过补偿：停机跨过触发点，按策略 `skip`/`once`/`all`；`all` 最多 10 次。
- 规则禁用/修改后，下一次调度使用新版本；运行中的 job 仍绑定旧 `rule_version`。
- job/step 历史、错误码、耗时写入 DB。

### 4.5 事件与 ingress

- `POST /api/v1/ingress/{source}` 带合法 token → 事件落库 → 规则触发能力调用。
- 无 token/错误 scope/source 不匹配 → 401/403，事件不入库。
- 事件 body 超限/非 JSON → 413/400。
- resident 模块 `emit` → 事件落库 → 规则触发。
- 事件 at-most-once：进程崩溃可能丢一次触发，测试明确接受，不伪造 exactly-once。
- 事件保留 30 天清理（用假时钟/直接调用清理任务）。

### 4.6 状态

- 模块 A 写 `namespace=A`，模块 B 读不到；管理员 API 可查看。
- TTL：写入带 `ttl_seconds` 的 state，过期后 `state.get` 返回 `{"value":null,"version":0}`。
- 配额：单值超过 1 MiB → `state_value_too_large`；模块超过 100 MB / 10,000 keys → `state_quota_exceeded`，不影响其他模块。
- `state.delete` 幂等；删除不存在的 key 返回 `deleted:false`。
- 规则局部状态：单值 64 KiB、单规则 1000 keys / 10 MB；`__` 保留键不可访问；规则删除时级联删除。
- 状态不进入能力返回值；跨模块数据走能力。

### 4.7 API 与鉴权

- 登录成功/失败；失败限速；会话过期。
- CSRF：缺失/错误 token 的写操作被拒绝；正确 token 通过。
- token scope：`capability:call:<name>`/`capability:call:*` 按能力调用；`event:ingress:<source>` 只能写指定 source；`rules:run:<rule_id>` 只能触发指定规则。
- token 过期/撤销：请求立即 401。
- 能力目录/状态查询：任何有效 token 可读，但 token 视图不含 provider。
- async 能力调用产生的 job：owner token 可读/取消/重试，无需额外 scope。
- API token 访问 session-only 管理端点（如 `/api/v1/modules`、`/api/v1/tokens`、`/api/v1/rules`）→ 403。
- 管理 API 只接受管理员 session。
- 路径穿越/超大 body/异常 JSON → 4xx，不 500。

## 5. E2E

E2E 用 Docker Compose 启动真实中枢 + mock 模块 + 规则 + 临时数据库：

```text
docker compose -f docker-compose.test.yml up -d
pytest tests/e2e --base-url http://127.0.0.1:18080
```

验收场景（最少）：

1. **早间刷新**：cron 触发规则 → 调用 mock 数据能力 → 写规则局部 state（可选）→ 调用 mock 输出能力；job 成功，UI/API 能查到。
2. **工作日能力**：mock 模块提供 `workday.a.is_workday`，另一个模块/客户端调用成功；禁用后调用得到 `no_provider`，UI 告警出现。
3. **无提供者告警**：禁用 provider → `capability.unbound` 事件 → UI 告警键 `capability.no_provider` 可见。
4. **HA ingress**：用 `event:ingress:<source>` token POST 一个事件 → 事件表可见 → 规则触发 mock 能力。
5. **模块切换**：禁用旧 mock → 启用新 mock（同能力 schema）→ 调用成功；期间观察到 `no_provider`。
6. **UI smoke**：登录、模块页、能力页、规则页、任务页、日志页可打开且关键字段存在。

UI smoke 基线用 `pytest + httpx` 做 HTML 断言（状态码、关键文本、表单 CSRF）；不引入 Node/Playwright 作为 v1 硬依赖。若后续 UI 交互复杂，再增加浏览器测试。

## 6. 时钟与确定性

- 内核通过 `Clock` 协议注入时间；单元测试用 fake clock，不直接调用 `datetime.now()`。
- 需要按真实日期计算时用 `freezegun`；调度测试优先用 fake clock 手动推进。
- 禁止在调度测试里 `sleep(60)`；用可控时钟或毫秒级短超时。
- 随机数/ID 生成可注入 seed；事件 id、token 生成在测试中可预测。
- 时区固定为测试配置（`Asia/Shanghai`），另有专门用例测 UTC/DST。
- 并发测试使用确定性的 barrier/queue，不靠 sleep 猜时序。

## 7. 安全测试

- **认证**：错误密码、锁定/限速、session 过期、退出后 cookie 失效。
- **授权**：token scope 边界（能力精确名/`*`、ingress source、规则 id）；token 不能管理；模块不能通过 HTTP 管理 API。
- **CSRF**：缺失、错误、跨站来源；API token 不受 CSRF 影响。
- **路径**：`../`、绝对路径、符号链接、`/data/modules/a` vs `/data/modules/ab` 前缀绕过。
- **Schema 绕过**：额外字段、错误类型、`null`、超大数组、深度嵌套、NaN/Infinity。
- **日志泄密**：secret/token/Authorization 不出现在 stdout、stderr、DB logs、job summary。
- **输入限制**：超大 JSON body、超长协议行、超长日志行、超大 state。
- **密钥**：`secret.key` 权限；数据库无 secret 明文；init 不走 env/argv。
- **XSS**：规则名、模块名、任务输入在 UI 中转义；CSP 不被内联脚本绕过。
- **依赖**：`uv lock` 可复现；镜像构建无意外包；不运行未审核模块。

## 8. 性能与浸泡

| 场景 | 方法 | 通过标准 |
|---|---|---|
| 频繁拉起 | 100 次 on_demand spawn/invoke/idle | 无僵尸进程、无 fd 泄漏、内存回落到基线附近 |
| 事件洪峰 | 1 分钟内注入 1000 个事件 | 队列不无限增长；超限有告警；DB 可恢复 |
| 调用风暴 | 1000 次能力调用（含错误） | 审计表可控；P95 在可接受范围；无死锁 |
| 长跑 | 24h 浸泡（可选 nightly） | RSS 无持续线性增长；DB 大小在保留策略下稳定 |
| 子进程上限 | 并发 20 个调用 | 最多 4 个子进程；其余排队/超时，不 OOM |
| 日志洪峰 | mock 模块刷日志 | 1000 行/分钟限流生效，dropped 计数增加 |

性能测试不追求绝对数字，重点是“资源有界、失败可恢复、日志/审计不拖垮主流程”。

## 9. CI

| 阶段 | 内容 | 失败即阻断 |
|---|---|---|
| lint | `ruff check`、`ruff format --check` | 是 |
| type | `mypy nexus` | 是 |
| unit/contract | `pytest tests/unit tests/contract` | 是 |
| integration | Linux 上跑真实子进程/SQLite | 是 |
| e2e | Docker Compose + mock 模块 + UI smoke | 是 |
| image | `docker build` + 启动 + `/readyz` | 是 |
| coverage | 核心包 `--cov=nexus --cov-fail-under=80` | 是（核心） |
| security | 依赖审计（`pip-audit`/等价） | 建议阻断 |

CI 约束：

- 不访问真实外部 API；不读取开发者本地 `.env`。
- 所有测试用临时目录/临时 DB；端口随机或固定测试端口。
- Linux 是唯一集成测试基线；Windows 只做可选 lint/unit。
- 覆盖率不追求 100%；注册表、生命周期、协议、鉴权、调度必须有测试。

## 10. 验收矩阵（FR → 测试类型）

| 需求 | 验收点 | 单元 | 契约 | 集成 | E2E |
|---|---|---|---|---|---|
| FR-01 模块运行时 | 子进程、stdio、超时、并发、崩溃隔离 | ✅ | ✅ | ✅ | ✅ |
| FR-02 模块目录与清单 | manifest 严格校验、路径、自带依赖 | ✅ | ✅ | ✅ | — |
| FR-03 生命周期管理 | 启动/就绪/空闲/重启/心跳/禁用 | ✅ | ✅ | ✅ | ✅ |
| FR-04 能力声明与注册 | 静态声明、全局唯一、定义持久化 | ✅ | ✅ | ✅ | ✅ |
| FR-05 单提供者绑定 | 冲突拒绝、禁用解绑、停旧启新 | ✅ | ✅ | ✅ | ✅ |
| FR-06 能力调用 | 按名路由、schema 校验、deadline、冷启动 | ✅ | ✅ | ✅ | ✅ |
| FR-07 可用性与错误 | 三种不可用错误、预检、重试语义 | ✅ | ✅ | ✅ | ✅ |
| FR-08 调用链治理 | trace/depth/环检测/审计 | ✅ | ✅ | ✅ | — |
| FR-09 调度 | cron/interval/event/manual、错过补偿 | ✅ | — | ✅ | ✅ |
| FR-10 规则 DSL | YAML 校验、when/action、确定性 | ✅ | ✅ | ✅ | ✅ |
| FR-11 任务模型 | job/step 状态、重试、取消、历史 | ✅ | — | ✅ | ✅ |
| FR-12 事件 | emit/ingress、30 天、at-most-once | ✅ | — | ✅ | ✅ |
| FR-13 状态 | 模块隔离、TTL/配额；规则状态 | ✅ | — | ✅ | — |
| FR-14 双向交互 | 模块 call、外部 API、能力动作 | ✅ | ✅ | ✅ | ✅ |
| FR-15 数据处理与管道 | 能力链、表达式、引用 | ✅ | ✅ | ✅ | ✅ |
| FR-16 HTTP API | 统一错误、分页、SSE | — | ✅ | ✅ | ✅ |
| FR-17 鉴权 | session/CSRF、token scope、ingress | ✅ | — | ✅ | ✅ |
| FR-18 Web UI | 页面、表单、CSRF、HTMX | — | — | ✅ | ✅（smoke） |
| FR-19 可观测性 | 日志/job/调用审计/健康 | ✅ | — | ✅ | ✅ |
| FR-20 Docker 部署 | 启动、迁移、卷、健康检查 | — | — | ✅ | ✅ |
| FR-21 扩展性 | 新增 mock 模块不改内核/已有模块 | ✅ | ✅ | ✅ | ✅ |

非功能需求的最小验证：

| NFR | 验收点 | 主要测试 |
|---|---|---|
| NFR-01 可靠性 | 单模块崩溃不拖垮中枢；超时/取消/杀树 | 集成 |
| NFR-02 性能/资源 | 子进程上限、结果 1 MiB、冷启动预算 | 性能/浸泡 |
| NFR-03 安全 | 可信模块边界、token/CSRF、密钥不泄露 | 安全测试 |
| NFR-06 可观测性 | 日志/审计/健康端点、保留策略 | 集成 |
| NFR-08 容量基线 | 模块/能力/事件/任务包络 | 性能/浸泡 |

## 11. 手工 UI 检查清单

- [ ] 登录/退出；错误密码有提示；首次登录强制改密。
- [ ] 模块页：扫描、启用/禁用、查看 manifest/能力/日志。
- [ ] 能力页：列表/状态/schema；试调用成功与 `no_provider`。
- [ ] 规则页：新建/编辑/禁用/手动触发；DSL 校验错误可读。
- [ ] 任务页：状态、步骤、耗时、错误、重试；trace_id 可复制。
- [ ] 事件页：最近事件、ingress 失败、队列深度。
- [ ] 状态页：按模块/namespace 查看、清理（管理员只读，不代写）。
- [ ] 日志页：按级别/模块/时间过滤；secret 已脱敏。
- [ ] 设置页：token 创建/撤销、secret 管理、时区/保留策略。
- [ ] 总览/模块详情：模块状态、PID、重启次数、告警卡片、`/readyz` 结果。
- [ ] 移动端/窄屏：表格可横向滚动，不遮挡操作按钮。
- [ ] CSP 下无内联脚本报错；HTMX 交互正常。
- [ ] 404/403/500 页面不泄露堆栈和路径。

## 12. 测试数据与隔离

- 每个测试用独立临时 `data_dir`、独立 SQLite 文件；测试结束删除。
- mock 模块放 `tests/fixtures/modules/`，不写用户真实 `modules/`。
- 端口使用随机空闲端口或固定测试端口；避免与开发实例冲突。
- 测试中不使用真实 secret；使用 `test-secret-<uuid>`，断言日志不包含它。
- 需要“已有数据”的场景用 fixture/factory 构造，不依赖上一个测试的副作用。
- 进程/文件/句柄在 teardown 中清理；超时测试设置硬上限，防止 CI 卡死。
- E2E 容器使用独立 compose project name，结束 `down -v`。

## 13. 相关决策

- ADR-007 不做热切换：[16-decisions.md](16-decisions.md)
- ADR-011 生命周期与超时：[16-decisions.md](16-decisions.md)
- ADR-013 运行协议：[16-decisions.md](16-decisions.md)
- ADR-016 事件 at-most-once：[16-decisions.md](16-decisions.md)
- ADR-021 信任模型：[16-decisions.md](16-decisions.md)
- ADR-025 交付阶段：[16-decisions.md](16-decisions.md)
