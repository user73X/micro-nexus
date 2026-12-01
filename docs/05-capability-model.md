# 05 能力模型

> **状态**：设计基线 v1.0（2026-11-30）；V2 变更（2026-12-01）
> **V2 变更**：启用不再自动注册能力；新增 `requires` 硬依赖、按能力 publish/unpublish、能力定义删除与删除阻塞。本文的注册/绑定流程按 [18-V2 能力生命周期](18-v2-capability-lifecycle.md) 修订。
> **相关文档**：[README](../README.md) · [01-需求分析](01-requirements.md) · [02-系统架构](02-architecture.md) · [03-模块契约](03-module-contract.md) · [04-运行协议](04-runtime-protocol.md) · [16-设计决策](16-decisions.md) · [18-V2 能力生命周期](18-v2-capability-lifecycle.md)

## 1. 定义与原则

**能力（capability）**是中枢中一个有名字、有输入/输出 schema、可被调用的操作或查询。能力是契约，提供者（provider）是实现；模块只是能力的当前提供者。

核心原则：

| 原则 | 含义 |
|---|---|
| 全局唯一 | 能力名在整个中枢唯一；不允许重名 |
| 全部注册 | 只有注册到中枢的能力才能被调用；没有私有能力、没有隐藏能力 |
| 单提供者 | 同一能力同一时刻最多一个模块提供；不允许多 provider |
| 无版本路由 | 能力名就是契约标识；没有用于路由的版本号 |
| schema 冻结 | 输入/输出 schema、`side_effects`、`idempotent` 首次注册后冻结 |
| 无热切换 | 冲突拒绝；替换 = 停旧 → 启新，接受短暂 `no_provider` |
| 多来源 = 多能力 | 同一领域多个来源用不同能力名；中枢不聚合 |
| 逻辑直连、物理经中枢 | 调用方只写能力名；中枢做路由/校验/超时/审计 |
| 内置函数不是能力 | 时间、星期、格式化等纯函数由 SDK/表达式提供，不注册 |

能力与模块的关系：

```text
模块 workday-a  ──提供──▶  能力 workday.a.is_workday
                                   │
消费方模块 ──call(name)──▶ 中枢 ──▶ 当前 provider（唯一）
```

- 消费方不知道 provider 是谁、在哪、是否 on_demand。
- provider 可以替换；只要能力名和 schema 不变，消费方无需修改代码（替换窗口内可能短暂 `no_provider`）。
- 能力定义在 provider 被禁用/移除后仍然存在，只是变成 `no_provider`。

## 2. 注册表数据模型

### 2.1 能力定义

`capabilities` 表（逻辑模型；SQLite 细节见 [10-存储设计](10-storage.md)）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | TEXT PK | 能力名；全局唯一；见命名规则 |
| `input_schema` | TEXT | 输入 JSON Schema（规范化 JSON 文本） |
| `output_schema` | TEXT | 输出 JSON Schema（规范化 JSON 文本） |
| `schema_hash` | TEXT | 规范化输入+输出+语义标记（`side_effects`/`idempotent`）的 SHA-256 |
| `side_effects` | TEXT | `read` / `write` / `control`；冻结 |
| `idempotent` | INTEGER | 0/1；冻结 |
| `description` | TEXT | 能力说明；不参与兼容性判定 |
| `defined_by_module_id` | TEXT | 首个创建定义的 provider（审计用；模块移除后保留） |
| `status` | TEXT | `active` / `no_provider` / `degraded` / `deprecated` |
| `created_at` | TEXT | ISO 8601 |
| `deprecated_at` | TEXT NULL | 非空表示已废弃；`status` 可显示为 `deprecated` |
| `updated_at` | TEXT | 管理员修订 description 等元数据时更新 |

约束：

- `name` 唯一。
- `schema_hash` 覆盖规范化输入、输出和语义标记（`side_effects`、`idempotent`）；`side_effects`/`idempotent` 同时单独存储，便于查询/展示，但兼容性以 `schema_hash` 为准。
- `description` 是说明性元数据：首次注册时写入；管理员可通过管理 API 修订并记审计；替换 provider 时保留注册表中的描述，不因新 provider 的文案不同而改变。
- `timeout_ms` 不属于能力定义，而是 provider 的调用提示（见 2.2）。
- `deprecated_at` 非空 ≠ 不可调用；废弃是迁移信号，删除才是移除。
- `status=deprecated` 是 `deprecated_at` 非空时的展示状态；实际调用是否可行仍取决于 provider 绑定（有 provider 仍可调用，无 provider 返回 `no_provider`）。

### 2.2 Provider 绑定

`capability_providers` 表：

| 字段 | 类型 | 说明 |
|---|---|---|
| `capability_name` | TEXT PK/FK | 一个能力最多一行 |
| `module_id` | TEXT | 当前提供者模块 ID |
| `bound_at` | TEXT | 绑定时间（ISO 8601） |
| `provider_timeout_ms` | INTEGER NULL | 提供者侧超时提示；不属于冻结契约 |

约束：

- `capability_name` 唯一：同一能力最多一个 provider。
- `module_id` 必须存在且处于 enabled 状态；禁用/移除时解绑。
- provider 的 `timeout_ms` 来自其 manifest 的能力声明；它是调用提示，不是冻结契约；替换 provider 可以有不同的超时。
- 一个模块可以提供多个能力；一个能力只能绑定一个模块。

### 2.3 关系

```text
modules 1 ──── N capabilities（通过 manifest provides 声明）
capabilities 1 ──── 0..1 capability_providers
capabilities 1 ──── N capability_calls（审计，见 12-可观测性）
```

- 能力定义独立于模块：模块被禁用/移除，定义仍在。
- 能力目录查询（`capabilities.list` / 管理 API）来自 `capabilities` + 绑定状态。
- 能力定义不会因为 provider 离线而删除。

### 2.4 能力状态

| 状态 | 条件 | 调用结果 |
|---|---|---|
| `no_provider` | 无绑定 | `no_provider` |
| `active` | 有绑定，provider 模块 ready/可用 | 正常路由 |
| `degraded` | 有绑定，provider 启动失败/重启中/近期错误 | 可能 `provider_unavailable`/`timeout` |
| `deprecated` | `deprecated_at` 非空 | 有 provider 仍可调用；无 provider 返回 `no_provider` |

- `degraded` 是 provider 健康问题，不是契约问题；provider 恢复后回到 `active`。
- `deprecated_at` 是废弃时间；`status=deprecated` 是展示状态，不阻止调用。
- 实际可用性仍由 provider 绑定决定：有 provider 且可用即正常路由；无 provider 返回 `no_provider`；provider 不健康返回 `provider_unavailable`。
- 管理 API 也可只返回 `deprecated_at` 而不把 `deprecated` 作为独立可用性状态；两种展示等价，调用语义不变。
- `capability_conflict` 不是能力状态；它发生在模块启用失败时，能力本身仍由原 provider 服务。

## 3. 注册/启用流程

### 3.1 原子注册

能力注册发生在模块**启用**时（不是扫描、不是进程启动），并与 provider 绑定在同一个事务里：

```text
BEGIN
  for each provided capability in manifest:
    1. 校验 name / schema / 语义标记
    2. 计算 schema_hash
    3. if capability 不存在:
         创建定义：status=no_provider, description 来自 manifest
       else:
         if schema_hash 不一致: fail schema_mismatch   # hash 已覆盖 schema + side_effects/idempotent
    4. if capability 已有 provider:
         fail capability_conflict
    5. 绑定 provider（capability_providers 插入一行）
COMMIT
```

- 全部能力成功才提交；任一失败回滚整个启用事务（包括本次新建的定义）。
- 模块保持 `disabled`；`last_error` 记录错误码。
- 已有 provider 不受影响；第二个模块启用失败。
- 成功后在途状态：能力 `active`（provider 已绑定）；模块进入 enabled/starting。

### 3.2 首次注册与替换

- 能力定义由**第一个成功启用的 provider** 创建；之后任何 provider 都必须提交相同的 `schema_hash`（覆盖 schema 与语义标记）。
- 能力名、schema、语义标记冻结；改变任何一项都注册新能力名。
- `description` 不由 provider 后续覆盖；管理员可修订。
- `timeout_ms` 是 provider 提示，不参与冻结比较；替换 provider 可以调整自己的超时。
- 能力定义创建后，即使 provider 被禁用/移除也不删除（见第 4 节）。

### 3.3 启用失败

| 失败点 | 错误码 | 结果 |
|---|---|---|
| manifest/schema 非法 | `manifest_invalid` | 回滚，模块 disabled |
| schema/语义与已注册不一致 | `schema_mismatch` | 回滚，模块 disabled |
| 能力已有 provider | `capability_conflict` | 回滚，模块 disabled；原 provider 继续 |
| 模块 ID 重复 | `module_id_conflict` | 冲突模块不可启用 |
| 配置/密钥问题 | `config_invalid` / `secret_missing` | 回滚，模块 disabled |
| runtime 非法 | `runtime_invalid` | 回滚，模块 disabled |

resident 启动失败发生在事务提交之后：能力已绑定，模块进入 failed/degraded；调用返回 `provider_unavailable`，按策略重试；达到阈值后 disabled 并解绑。详见 [03-模块契约](03-module-contract.md#62-启用流程)。

## 4. Provider 生命周期

| 事件 | 能力绑定 | 能力状态 | 调用结果 |
|---|---|---|---|
| 模块启用成功 | 绑定 | `active` | 正常 |
| 模块禁用 | 立即解绑 | `no_provider` | `no_provider` |
| 模块移除/目录消失 | 解绑 | `no_provider` | `no_provider` |
| resident 崩溃/重启中 | 保留绑定 | `degraded` | `provider_unavailable`（或排队后 timeout） |
| resident 达到失败阈值被禁用 | 解绑 | `no_provider` | `no_provider` |
| on_demand 首次启动失败 | 保留绑定 | `degraded` | `provider_unavailable`；下次可重试 |
| on_demand 下一次调用成功 | 保留绑定 | `active` | 正常 |
| 管理员替换 provider | 旧解绑 → 新绑定 | 短暂 `no_provider` → `active` | 窗口内 `no_provider` |

要点：

- **解绑是立即的**：模块开始禁用时，新调用不应再路由到即将停止的 provider；在途调用可完成或取消。
- **绑定可以保留但不可用**：resident 崩溃/重启期间保留绑定，能力状态 `degraded`，调用得到 `provider_unavailable`，而不是 `no_provider`。这样调用方能区分“从未有人提供”和“暂时不可用”。
- **on_demand 启动失败不回滚绑定**：模块仍 enabled，下次调用可重试；避免一次冷启动失败就把能力变成 `no_provider`。
- **disabled 才解绑**：模块被管理员禁用或达到失败阈值后才变 `no_provider`。
- 能力定义始终保留；孤立能力由管理员决定删除（见第 13 节）。

### 4.1 预检

- 模块侧：`capabilities.list` 返回能力名、状态、schema、`side_effects`、`idempotent`、`description`、`deprecated_at`；**不返回 provider 身份**。
- SDK：`capability_status(name)` 是 `capabilities.list` 的便捷封装，返回 `{defined, status, deprecated_at}`。
- 管理侧：管理 API/UI 额外展示 provider 模块、绑定时间、最近调用/错误；仅管理员可见。
- 预检不能替代调用时校验：状态可能在预检与调用之间变化；调用仍可能 `no_provider`/`provider_unavailable`。

## 5. 调用流程

### 5.1 调用方类型

| 调用方 | 入口 | 身份/审计 |
|---|---|---|
| 模块 | stdio `call`（必须在处理 `invoke` 期间） | 模块 ID |
| 规则动作 | 内核规则引擎 | 规则 ID + 任务 ID |
| 外部客户端 | HTTP API + bearer token | token/client ID + scope |
| 管理员 | 管理 UI/API 试调用 | 管理员会话 |

所有调用最终进入同一套能力路由与审计；没有“模块专用后门”。

### 5.2 处理步骤

```text
1. 查找能力
   - 未注册 → capability_not_found
2. 解析 provider
   - 无绑定 → no_provider
   - 模块不可用 → provider_unavailable
3. 校验输入（输入 schema）
   - 不合法 → invalid_input
4. 确保 provider 可执行
   - on_demand: 未运行则拉起/冷启动；忙则排队
   - resident: 检查健康；必要时等待重启
   - 排队/冷启动计入 deadline
5. 发送 invoke（携带剩余 timeout_ms + trace_id）
6. 等待结果；处理 cancel/timeout/进程退出
7. 校验输出（输出 schema）
   - 不合法 → invalid_output
8. 记录审计；返回结果
```

约束：

- 调用方不能指定 provider；能力唯一。
- 能力名是唯一寻址方式；不要用模块 ID 或 URL 调用。
- 输入/输出 JSON；单次结果 ≤ 1 MiB；大对象返回引用。
- 单模块并发 1；全局子进程上限 4；排队/冷启动都计入 deadline。
- `trace_id` 由 Hub 生成并传播；模块 SDK 自动带入后续 `call`。
- 深度上限 5；同一 trace 中 capability+provider 重复判定为环。

### 5.3 调用链示例

```text
模块 A（处理 invoke）        中枢                    模块 B（provider）
      │  call(workday.b.is_workday)    │                          │
      │ ──────────────────────▶│                          │
      │                        │ 查找/校验/选 provider     │
      │                        │ 计算深度/剩余超时          │
      │                        │ ──invoke────────────────▶│
      │                        │                          │ 执行
      │                        │ ◀────result──────────────│
      │                        │ 校验输出/审计             │
      │ ◀────result────────────│                          │
      │ 继续处理               │                          │
      │ ──response(A)─────────▶│                          │
```

- A 只写能力名；B 不知道 A 是谁；A 不知道 B 是谁。
- A 的 `timeout_ms` 在进入 B 前被扣减；B 收到的是剩余预算。
- 如果 B 又调用 C，深度 +1；到 5 拒绝；环检测覆盖 A→B→A。
- 模块 A 不得在 `init` 期间调用；也不得自己调用自己。

### 5.4 超时与取消

- 调用方 deadline 决定总预算；默认 30s；能力 `timeout_ms` 是 provider 提示。
- on_demand 冷启动、排队、init 都计入预算。
- 超时/取消：Hub 向 provider 发 `cancel`；2s 后杀进程（on_demand）或重启（resident）。
- 调用方收到 `timeout`；若取消由调用方发起，收到 `cancelled`。
- 有副作用的能力被取消后可能处于“不确定是否执行”的状态；调用方必须按 `idempotent`/`side_effects` 决定是否重试。

### 5.5 审计

每次跨模块/客户端调用记录：

- `trace_id`、`caller_type`、`caller_id`（模块/规则/客户端）、`capability`、`provider_module`、`started_at`、`duration_ms`、`status`（ok/error code）、`error_code`、`job_id`（如来自规则）。
- 审计用于调用图、排障、能力废弃影响分析；保留策略见 [12-可观测性](12-observability.md)。
- 审计不记录完整输入/输出（可能含敏感数据）；只记录摘要/哈希或 schema 校验结果。

## 6. 错误与重试

### 6.1 为什么用错误，而不是特殊返回值

无提供者/不可用时返回**结构化错误**，不返回 `null`、`false`、空数组或 `{available:false}` 之类的哨兵值：

- 哨兵值会污染每个能力的输出 schema；调用方必须在所有地方判断“这是真数据还是占位符”。
- 错误是调用协议的一部分；SDK 可以自然抛出/返回异常；规则/客户端可以统一处理。
- 能力输出 schema 可以保持严格（如 `additionalProperties:false`），不需要为“不可用”预留字段。
- 需要预检时用 `capabilities.list`/`capability_status`，而不是伪造返回值。

### 6.2 错误语义

| 错误码 | 触发 | 可重试 | 调用方建议 |
|---|---|---|---|
| `capability_not_found` | 能力从未注册 | 否 | 检查名字/版本/拼写；可能需要安装模块 |
| `no_provider` | 能力已注册但无 provider | 否 | 启用/安装 provider；降级或使用备用能力 |
| `provider_unavailable` | 有 provider 但启动失败/重启中/未就绪 | 是 | 退避重试；预检；告警 |
| `timeout` | 排队/冷启动/执行超过 deadline | 是 | 扩大 deadline、减少排队、异步化；注意副作用 |
| `invalid_input` | 输入不符合 schema | 否 | 修正输入 |
| `invalid_output` | 模块输出不符合 schema | 否 | 模块 bug；记录并告警 |
| `provider_error` | 模块返回业务错误 | 由 `error.retryable` | 看 `details.provider_code`；不要盲目重试 |
| `cancelled` | 调用被取消 | 由调用方决定 | 判断是否已产生副作用 |
| `depth_exceeded` | 调用深度 > 5 | 否 | 拆分调用链 |
| `cycle_detected` | 调用链成环 | 否 | 修复模块依赖 |

`no_provider` 与 `provider_unavailable` 的区别是能力模型的核心可观测性：

- `no_provider`：定义存在，但当前没有模块绑定（未安装/未启用/被移除）。
- `provider_unavailable`：有绑定，但 provider 暂时不可用（启动失败/重启中/健康失败）。

### 6.3 重试策略

- 中枢**不自动重试**能力调用；重试由调用方/规则显式决定。
- 只有 `provider_unavailable`、`timeout`、以及标记 `retryable` 的 `provider_error` 适合重试。
- 有副作用的能力（`side_effects` 为 `write`/`control`）默认不重试；除非 `idempotent: true` 或调用方提供幂等键。
- 重试要有退避和上限；不要形成调用风暴。
- v1 不提供 exactly-once；重试可能重复执行，幂等性由能力设计保证。

## 7. 冲突、替换与无热切换

### 7.1 冲突

- 同名能力已有 provider 时，第二个模块启用失败（`capability_conflict`），整个启用事务回滚。
- 已有 provider 不受影响；不会静默抢占、不会自动切换。
- 模块保持 disabled；管理台显示冲突双方（provider 归属、模块状态），要求管理员先停一个。

### 7.2 替换

v1 的替换是显式两步：

```text
disable(old-provider)  → 能力 no_provider
enable(new-provider)   → schema/语义一致则绑定；否则启用失败
```

- 中间存在短暂不可用窗口；调用方会收到 `no_provider`。
- 新 provider 必须提交相同 `schema_hash`（覆盖 schema 与语义标记）；`description` 保留旧值（管理员可改）。
- 替换失败时，旧 provider 可以重新启用恢复；能力定义和审计记录不会丢。
- 不需要重启中枢；也不做“后启动模块自动顶替”。

### 7.3 不做热切换的理由

- 热切换需要候选实例、健康检查、原子换绑、在途调用排空、失败回滚、注册表 `retiring` 过渡态。
- 自用场景替换是低频运维操作；短暂 `no_provider` 可接受，规则/消费方应处理该错误。
- 自动抢占风险高：误启用一个模块就可能改变生产行为；显式两步更安全。
- 未来如需要，做显式 `replace` 事务，而不是让第二个 provider 自动接管。

## 8. 多来源

### 8.1 多能力名

同一领域有多个来源时，注册为不同能力名，而不是同一能力的多个 provider：

```text
workday.a.is_workday
workday.b.is_workday
```

- 每个能力各自唯一 provider；互不冲突。
- 消费方需要一个结果时，自行决定调用哪个、是否合并、如何降级。
- 中枢不做扇出、合并、优先级、去重。

### 8.2 消费方合并

```text
消费方
  ├─ call(workday.a.is_workday) ──▶ 结果 A
  ├─ call(workday.b.is_workday) ──▶ 结果 B
  └─ 本地合并/选择（例如 A 优先，失败用 B）
```

- 合并逻辑属于消费方模块或规则表达式。
- 如果合并逻辑复杂、被多个消费方复用，可以写一个**聚合模块**：它调用 A/B，提供一个新的单一能力（如 `workday.is_workday`），消费方只依赖聚合能力。
- 聚合模块是普通模块，不是内核行为；它需要声明自己的能力，并按能力契约调用 A/B。

### 8.3 取舍

- 优点：注册表简单；无多 provider 歧义；能力名就是来源选择；不会出现“默认 provider 是谁”的隐式配置。
- 代价：消费方要知道有哪些来源；多来源选择/合并逻辑可能重复；没有内核级“全部来源”视图。
- v1 接受这个代价；能力组/中枢级聚合不在范围内。

## 9. 内置函数 vs 能力

### 9.1 判定规则

| 特征 | 内置函数（SDK/表达式） | 能力（模块） |
|---|---|---|
| 纯函数、无 I/O、无副作用 | 是 | 否 |
| 结果只依赖输入 | 是 | 未必 |
| 需要外部数据（节假日、日历、待办） | 否 | 是 |
| 需要副作用（写数据、控制设备、发通知） | 否 | 是 |
| 需要跨进程隔离/独立替换 | 否 | 是 |
| 高频、低延迟、无可用性依赖 | 是 | 未必 |

内置函数包括：时间/日期/星期/时区、格式化、字符串、集合、数学、简单 JSON 变换。它们由表达式引擎和模块 SDK 提供，不注册、不可替换、没有 provider。

### 9.2 示例

| 需求 | 归属 | 原因 |
|---|---|---|
| 今天星期几 | 内置 `weekday()` | 纯函数，本地可算 |
| 日期格式化 | 内置 `format_date()` | 纯函数 |
| 今天是否工作日 | 能力 `workday.a.is_workday` | 依赖法定假日/调休数据 |
| 今天有哪些日历事件 | 能力 `calendar.events` | 依赖外部数据 |
| 刷新墨水屏 | 能力 `eink.refresh` | 有副作用、控制设备 |
| 发送通知 | 能力 `notify.send` | 有副作用、依赖外部服务 |

不要把“星期几”注册成能力：那会让消费方为一个纯函数付出进程调用、冷启动和 provider 可用性依赖；也不要用模块能力去包装 SDK 已经提供的函数。

如果某个模块作者想暴露便利函数，应该把它留在模块内部，或推动 SDK/表达式增加内置函数；不要注册为能力。

## 10. `consumes` 与调用图

- `consumes` 是 manifest 的可选声明，列出模块预期调用的能力名。
- 它不是 ACL：v1 模块是可信代码，可以调用任何已注册能力；`consumes` 不阻止调用。
- 用途：UI 依赖图、禁用 provider 前的影响提示、模块文档。
- 实际调用关系以运行时审计为准；审计记录 caller → capability → provider 的边。
- `consumes` 可以缺失/不完整；UI 标注“声明依赖”与“实际调用”的差异。
- 管理员禁用某模块前，UI 可以提示“哪些能力/模块可能受影响”；这是 advisory，不是硬阻断。
- 外部客户端的权限由 token/scope 控制，不由 `consumes` 控制。

## 11. 能力设计指南

### 11.1 命名

- 使用 `domain.operation` 或 `domain.qualifier.operation`；至少两段。
- 小写、点分、下划线；不要连字符；不要版本后缀。
- 名字表达**领域语义**，不表达实现：用 `calendar.events`，不要用 `google_calendar_api_v3_events`。
- 多来源用来源限定符：`workday.a.is_workday`、`workday.b.is_workday`；限定符要稳定、可读。
- 不要用模块 ID 做前缀来制造私有能力；所有能力都是公开契约。
- 别名/缩写要谨慎；名字一旦注册就是契约。

### 11.2 输入

- 接受显式参数，不要把“今天/当前用户/当前设备”硬编码在能力名里；例如 `workday.a.is_workday` 接受 `date`，缺省今天。
- 时间相关能力显式接受日期/时间/时区，或在 `description` 中明确默认时区。
- 输入用对象，不用裸字符串/数字，便于扩展字段。
- 必填字段尽量少；校验严格；`additionalProperties:false`。
- 不要把内部实现参数（重试次数、HTTP header、SQL）暴露为能力参数。

### 11.3 输出

- 返回对象，不返回裸布尔/裸数组；对象可携带 `id`、`status`、时间戳、来源等上下文。
- 核心字段稳定、命名清晰；为未来可能的展示/排障留必要字段。
- schema 冻结，所以字段要一次想清楚；新增字段 = 新能力名。
- 输出不要包含 secrets、完整 token、内部堆栈。
- 大对象返回引用，不返回 base64/二进制。

### 11.4 语义标记

- `side_effects` 必须诚实：`read` 只读；`write` 会改数据；`control` 会控制设备/外部状态。
- `idempotent: true` 只用于可安全重复执行的操作；有副作用但可幂等的，应在输入中支持幂等键。
- 有副作用的能力要说明失败/取消后的语义：是否可能部分执行、调用方如何补偿。
- 错误边界：能力只返回“业务上可预期”的错误；基础设施错误由 Hub/协议层处理。`provider_error.details` 可携带业务错误码，但不要滥用。

### 11.5 schema 与超时

- schema 自包含、严格、带示例；不要引用外部文件/URL。
- 输入/输出都用 `additionalProperties:false`；格式用标准 `format`。
- `timeout_ms` 要现实：包含模块内部主要 I/O；长任务拆成任务/异步引用，不靠无限延长超时。
- 不要设计“chatty”能力（一次只查一个字段）；粗粒度可以减少进程调用和冷启动。
- 也不要把整个业务系统塞进一个万能能力；能力应可组合、可替换。

### 11.6 版本与废弃

- 破坏性/语义变化：新能力名；旧名 deprecated。
- 新旧能力可以共存；消费方逐步迁移。
- 新能力不要复用旧名字；名字被删除后重新注册视为新契约，需管理员确认。
- 在 `description` 中写清楚用途、输入输出、副作用、失败语义；管理台展示。

## 12. 示例：`workday.a.is_workday`

> 示例仅说明能力模型，不代表最终业务字段；实际能力在实现阶段定义。

### 12.1 定义

```yaml
name: workday.a.is_workday
input_schema: ./schemas/is_workday.input.json
output_schema: ./schemas/is_workday.output.json
timeout_ms: 10000
idempotent: true
side_effects: read
description: 判断指定日期是否为 A 公司工作日（含法定假日/调休）
```

```json
// input
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": { "date": { "type": "string", "format": "date" } },
  "additionalProperties": false
}
```

```json
// output
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "required": ["date", "is_workday", "day_type"],
  "properties": {
    "date": { "type": "string", "format": "date" },
    "is_workday": { "type": "boolean" },
    "day_type": { "enum": ["workday", "weekend", "holiday", "makeup_workday"] },
    "name": { "type": "string" }
  },
  "additionalProperties": false
}
```

### 12.2 正常调用

```text
墨水屏模块（处理 invoke）
  │ call("workday.a.is_workday", {"date":"2026-11-30"})
  ▼
中枢
  │ 查找 -> provider=workday-a（on_demand，未运行）
  │ 冷启动 + init（计入 deadline）
  │ invoke(workday.a.is_workday)
  ▼
workday-a
  │ 读取节假日数据（模块内部 HTTP/缓存）
  │ 返回 {"date":"2026-11-30","is_workday":true,"day_type":"workday"}
  ▼
中枢校验输出 -> 返回给墨水屏模块
```

### 12.3 无提供者

```json
{
  "ok": false,
  "error": {
    "code": "no_provider",
    "message": "capability has no provider",
    "retryable": false,
    "details": { "capability": "workday.a.is_workday" }
  }
}
```

消费方处理：

- 预检 `capability_status("workday.a.is_workday")`，若 `no_provider`，UI 显示“工作日数据不可用”；
- 或调用时捕获 `no_provider`，使用缓存/默认展示，不要伪造 `false`。

### 12.4 不可用

```json
{
  "ok": false,
  "error": {
    "code": "provider_unavailable",
    "message": "provider is starting",
    "retryable": true,
    "details": {
      "capability": "workday.a.is_workday",
      "provider_state": "starting"
    }
  }
}
```

消费方可以退避重试；若在渲染路径上，应有超时/降级策略，避免阻塞整个页面。

### 12.5 多来源

```text
workday.a.is_workday   provider=workday-a
workday.b.is_workday   provider=workday-b
```

消费方按需调用 A/B 并合并；或由 `workday` 聚合模块提供新的 `workday.is_workday`，内部调用 A/B。聚合是模块行为，不是中枢行为。

## 13. 废弃与删除

### 13.1 废弃

- 管理员/维护者将能力标记 `deprecated_at`；能力仍可调用，provider 可以继续服务。
- 管理 UI/`capabilities.list` 显示 deprecated；SDK 可告警但默认不阻止调用。
- 推荐流程：注册新能力名 → 消费方迁移 → 旧能力无调用 → 删除。
- 废弃期间不要修改旧能力的 schema/语义；它已经冻结。

### 13.2 删除

- 只有管理员可删除；要求无 provider，并确认无近期调用方（或强制删除并记审计）。
- 删除定义后，调用返回 `capability_not_found`；审计保留。
- 删除是永久操作；同名能力之后重新注册视为新定义，需要管理员确认并记审计。更推荐的做法是保留 deprecated 名称，而不是删除后复用。
- 能力定义删除不影响模块 manifest；如果模块再次启用并声明该能力，会重新创建定义（schema 必须一致）。

## 14. 未来扩展（不纳入 v1）

以下方向已识别，但不属于 v1：

- **显式 replace 事务**：候选实例校验 → 原子换绑 → 在途排空 → 失败回滚；不是自动抢占。
- **能力组/中枢级聚合**：多来源扇出、优先级、去重；v1 用多能力名 + 消费方/聚合模块代替。
- **provider 侧异步协议**：长任务在模块协议内异步化（流式/回调）；v1 的模块 `invoke` 仍是同步请求/响应。HTTP 客户端可用 `mode: async` 把一次调用包成 `kind=invoke` job（见 [08-API 与鉴权](08-api-and-auth.md)），这不是能力协议异步化，也不改变 provider 的同步语义。
- **能力级 ACL**：按模块/客户端限制可调用的能力；v1 模块可信，客户端用 token/scope。
- **能力错误 schema**：每个能力声明业务错误结构；v1 使用统一错误 + `details`。
- **外部 provider 运行时**：跨机/跨容器模块；v1 只支持同容器子进程。
