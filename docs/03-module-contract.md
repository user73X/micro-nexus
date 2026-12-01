# 03 模块契约

> **状态**：设计基线 v1.0（2026-11-30）；V2 变更（2026-12-01）
> **V2 变更**：启用不再自动发布能力；新增 `requires` 硬依赖、按能力 publish/unpublish 与能力删除。V1 的启用/绑定流程以 [18-V2 能力生命周期](18-v2-capability-lifecycle.md) 为准。
> **相关文档**：[README](../README.md) · [01-需求分析](01-requirements.md) · [02-系统架构](02-architecture.md) · [04-运行协议](04-runtime-protocol.md) · [05-能力模型](05-capability-model.md) · [16-设计决策](16-decisions.md) · [18-V2 能力生命周期](18-v2-capability-lifecycle.md)

## 1. 适用范围

模块（module）与插件（plugin）同义，指放在 `modules/` 下、由中枢按 manifest 以子进程方式拉起、通过 stdio JSON Lines 通信的执行单元。

本文档定义模块作者需要遵守的静态契约：

- 模块目录布局；
- `module.yaml` 的字段与校验规则；
- 能力 schema 文件的写法；
- 模块/能力命名规则；
- 发现、启用、禁用、替换流程；
- 模块状态与作者职责；
- 三类版本号的区别。

运行期的消息格式、握手、调用、取消、生命周期细节见 [04-运行协议](04-runtime-protocol.md)；能力注册表、调用语义、多来源与内置函数见 [05-能力模型](05-capability-model.md)。本文档不描述任何具体模块的业务实现。

## 2. 目录布局

```text
modules/
└── workday-a/
    ├── module.yaml              # 必需：模块清单
    ├── schemas/                 # 推荐：能力/配置 schema
    │   ├── config.json
    │   ├── is_workday.input.json
    │   └── is_workday.output.json
    ├── workday_a/               # 模块代码（Python 示例）
    │   ├── __init__.py
    │   └── __main__.py
    ├── .venv/                   # Python 模块自带依赖（Linux）
    └── README.md                # 可选：模块说明
```

约定：

- 中枢扫描 `modules/*/module.yaml`，只扫描一层；隐藏目录、临时目录、没有 manifest 的目录被忽略。
- 模块目录在运行时视为**只读代码目录**；持久化数据写入 `init` 注入的 `data_dir`（默认 `/data/modules/<id>`），不要写模块代码目录。
- 模块自带 venv/依赖/可执行文件；中枢不安装依赖、不 import 模块代码。
- schema 文件、venv、`cwd` 必须位于模块目录内；中枢解析真实路径后拒绝符号链接逃逸。
- 模块目录名不要求等于 `id`；`id` 以 manifest 为准。

## 3. Manifest 规范

### 3.1 顶层字段

| 字段 | 必需 | 类型 | 说明 |
|---|---|---|---|
| `manifest_version` | 是 | integer | manifest 规范版本；v1 固定 `1` |
| `id` | 是 | string | 模块唯一标识；`^[a-z][a-z0-9-]{1,63}$`；不得使用保留字 |
| `name` | 是 | string | 显示名称，1–100 字符，可中文 |
| `version` | 是 | string | 模块 semver，如 `1.0.0`；仅用于展示/排障，不作为能力路由 |
| `description` | 否 | string | 模块说明，≤ 500 字符 |
| `protocol` | 是 | integer | 运行协议版本；v1 固定 `1` |
| `runtime` | 是 | object | 启动方式与生命周期，见 3.2 |
| `provides` | 是 | array | 能力声明；on_demand 模块至少 1 项；resident 事件源可为空数组 |
| `requires` | 否 | array | 硬依赖能力名；模块只能调用声明过的能力；enabled 期间阻塞这些能力的删除（V2） |
| `consumes` | 否 | array | V1 兼容字段；advisory，V2 不用于调用 ACL 或删除阻塞 |
| `config` | 否 | object | `{ schema: <path> }`；省略表示无配置 |
| `secrets` | 否 | array | 需要的密钥名；值不在 manifest 中 |
| `permissions` | 否 | object | 声明式权限说明，仅审计/展示 |

保留模块 ID：`kernel`、`core`、`hub`、`nexus`、`system`、`admin`。manifest 中出现未知顶层字段、重复键、类型错误时，模块启用失败（`manifest_invalid`）。

### 3.2 runtime

| 字段 | 必需 | 适用 | 默认 | 说明 |
|---|---|---|---|---|
| `type` | 是 | 全部 | — | `python` 或 `exec` |
| `entry` | 是 | python | — | Python 模块路径，传给 `python -m <entry>` |
| `venv` | 否 | python | `.venv` | 相对模块目录；必须存在；中枢解析 `bin/python` 或 `Scripts/python.exe` |
| `command` | 是 | exec | — | argv 数组；不经过 shell；相对路径按模块目录解析 |
| `cwd` | 否 | 全部 | `.` | 相对模块目录；必须解析到模块目录内 |
| `env` | 否 | 全部 | `{}` | 非密环境变量；键不得以 `NEXUS_` 开头 |
| `lifecycle` | 否 | 全部 | `on_demand` | `on_demand` 或 `resident` |
| `idle_timeout_ms` | 否 | on_demand | `60000` | 空闲退出时间；1000–3600000 |
| `startup_timeout_ms` | 否 | 全部 | `10000` | 启动/握手超时；1000–60000 |
| `call_timeout_ms` | 否 | 全部 | `30000` | 单次调用默认超时；1000–300000 |
| `concurrency` | 否 | 全部 | `1` | v1 只允许 `1`；其他值 `runtime_invalid` |
| `restart` | 否 | resident | 见下 | 崩溃重启策略；on_demand 出现该字段即 `runtime_invalid` |
| `health` | 否 | resident | 见下 | 心跳策略；on_demand 出现该字段即 `runtime_invalid` |

`restart`：

| 字段 | 默认 | 说明 |
|---|---|---|
| `max_attempts` | `5` | 窗口内最大失败次数；1–20 |
| `window_ms` | `300000` | 失败统计窗口；≥ 1000 |
| `backoff_ms` | `[1000, 2000, 4000, 8000, 16000]` | 非递减正整数数组；超过长度后取最后一个值；上限由内核限制为 60000 |

`health`：

| 字段 | 默认 | 说明 |
|---|---|---|
| `interval_ms` | `30000` | 心跳间隔；1000–300000 |
| `failures` | `3` | 连续失败次数达到后重启；1–10 |

`type: python` 与 `type: exec` 互斥：python 不得同时给 `command`，exec 不得同时给 `entry`/`venv`。中枢不执行 shell 展开、管道、重定向；`command` 的每个元素按字面 argv 处理。

### 3.3 provides

每个能力声明：

| 字段 | 必需 | 类型 | 说明 |
|---|---|---|---|
| `name` | 是 | string | 全局唯一能力名；见第 5 节命名规则 |
| `input_schema` | 是 | string | 相对模块目录的 JSON Schema 文件路径 |
| `output_schema` | 是 | string | 相对模块目录的 JSON Schema 文件路径 |
| `timeout_ms` | 否 | integer | provider 侧超时提示；默认 `runtime.call_timeout_ms`；1000–300000；**不是冻结契约** |
| `idempotent` | 是 | boolean | 是否可安全重复调用；冻结语义 |
| `side_effects` | 是 | string | `read`、`write`、`control`；冻结语义 |
| `description` | 否 | string | 能力说明，≤ 500 字符；不参与兼容性判定 |

约束：

- 同一 manifest 内能力名不得重复。
- `on_demand` 模块至少声明 1 个能力；没有入口的 on_demand 模块没有意义。
- `resident` 模块可以声明 0 个能力，作为纯事件源（例如 MQTT 桥）存在。
- 能力名全局唯一性在启用时校验，而不是扫描时；见第 6 节。

### 3.4 requires 与 consumes

`requires`（V2，硬依赖）：

- 元素为能力名；允许引用尚未注册或暂时 `no_provider` 的能力。
- 模块调用能力时，该能力必须在 `requires` 中，否则返回 `undeclared_dependency`。
- 模块 enabled 期间，其 `requires` 阻塞对应能力定义的删除；disabled 模块只告警。
- 缺失依赖不阻塞 enable，但模块状态为 `degraded`，`missing_requirements` 记录缺失项。

`consumes`（V1 兼容，advisory）：

- 可选数组，元素为能力名；仅用于说明/依赖图提示。
- V2 不使用它做调用 ACL 或删除阻塞；新模块应使用 `requires`。
- 同名项不得重复。

### 3.5 config

```yaml
config:
  schema: ./schemas/config.json
```

- 省略表示模块没有配置，Hub 向 `init` 传 `{}`。
- 提供时，`schema` 必须是模块目录内的 JSON Schema 文件；配置值由管理员通过管理 API/UI 写入，Hub 校验后持久化。
- 配置修改需要重启模块（禁用/启用或单独 restart）；模块不得自己监听配置文件。
- 配置 schema 同样要求自包含（允许 `$defs`，不允许外部 `$ref`）。

### 3.6 secrets

```yaml
secrets:
  - name: HOLIDAY_API_TOKEN
    required: true
```

- `name`：`^[A-Z][A-Z0-9_]{1,63}$`；同一 manifest 内唯一。
- `required`：默认 `true`；缺少必需密钥时启用/启动失败（`secret_missing`）。
- 值不在 manifest 中；由中枢保存，通过 `init` 注入。模块不得把密钥写入日志、argv、env 或持久化文件（除非模块自己的安全存储明确需要）。
- 密钥存储与加密细节见 [11-安全模型](11-security.md)。

### 3.7 permissions

```yaml
permissions:
  network: true
  filesystem:
    - data
```

- 仅审计/展示；v1 不强制执行。
- 允许的键：`network`（boolean）、`filesystem`（字符串数组）。
- 模块是可信代码；不要用 permissions 表达真正的安全边界。第三方模块需要容器化/沙箱，属于后续阶段。

### 3.8 完整示例：workday-a

```yaml
# modules/workday-a/module.yaml
manifest_version: 1
id: workday-a
name: A 公司工作日
version: 1.0.0
description: 判断指定日期是否为 A 公司工作日
protocol: 1

runtime:
  type: python
  entry: workday_a
  venv: .venv
  lifecycle: on_demand
  cwd: .
  env:
    TZ: Asia/Shanghai
  idle_timeout_ms: 60000
  startup_timeout_ms: 10000
  call_timeout_ms: 30000
  concurrency: 1

provides:
  - name: workday.a.is_workday
    input_schema: ./schemas/is_workday.input.json
    output_schema: ./schemas/is_workday.output.json
    timeout_ms: 10000
    idempotent: true
    side_effects: read
    description: 判断指定日期是否为 A 公司工作日

consumes: []

config:
  schema: ./schemas/config.json

secrets:
  - name: HOLIDAY_API_TOKEN
    required: true

permissions:
  network: true
```

resident 事件源变体（无能力，仅维持外部连接并 `emit` 事件）：

```yaml
runtime:
  type: python
  entry: mqtt_bridge
  venv: .venv
  lifecycle: resident
  startup_timeout_ms: 10000
  concurrency: 1
  restart:
    max_attempts: 5
    window_ms: 300000
    backoff_ms: [1000, 2000, 4000, 8000, 16000]
  health:
    interval_ms: 30000
    failures: 3

provides: []
```

### 3.9 严格校验

- YAML 必须无重复键；未知字段拒绝；类型、范围、正则不匹配拒绝。
- schema/venv/cwd 路径必须存在、位于模块目录内、解析后不逃逸。
- `id` 不得为保留字；同一 `modules/` 根下 `id` 唯一。
- `version` 必须符合 semver。
- `protocol`、`manifest_version` 必须为 Hub 支持的版本。
- `runtime.type` 与 `entry`/`command` 组合必须合法；on_demand 不得出现 `restart`/`health`。
- `provides` 内能力名不得重复；schema 文件必须能通过 JSON 解析和 JSON Schema 元校验。

## 4. 能力 schema 文件

### 4.1 基本要求

- 使用 JSON Schema **Draft 2020-12**；`$schema` 如出现必须是 `https://json-schema.org/draft/2020-12/schema`。
- 输入、输出分开两个文件。
- **自包含**：允许 `$defs` 和本地引用（`#/$defs/...`）；不允许外部 `$ref`（HTTP、文件路径、`$id` 远程解析）。
- `$id` 可选；Hub 不解析远程 `$id`，仅用于诊断。
- 文件必须是 UTF-8 JSON；不支持 YAML schema。
- 单文件建议 ≤ 256 KiB。

### 4.2 哈希与冻结

- Hub 对输入/输出 schema 和语义标记（`side_effects`、`idempotent`）做规范化序列化：对象键按 Unicode 码点排序、紧凑分隔符 `,`/`:`、UTF-8、禁止 `NaN`/`Infinity`。
- 按规范化字节计算 SHA-256，作为 `schema_hash`。
- `schema_hash` 覆盖输入、输出、`side_effects`、`idempotent`；这些字段同时单独存储，便于查询/展示；`description` 不参与。
- 首次注册后 schema/语义冻结；替换模块必须提交相同的 `schema_hash`（覆盖 schema 与语义标记），否则 `schema_mismatch`。
- 任何 schema/语义变化（包括新增可选字段、修改 `side_effects`/`idempotent`）都注册新的能力名；旧名 deprecated。不要依赖“向后兼容地改 schema”。

### 4.3 校验行为

- Hub 在注册时做 schema 元校验（是否合法 JSON Schema、引用是否自包含）。
- 每次调用前用输入 schema 校验输入；调用后用输出 schema 校验输出。
- v1 启用以下 `format` 断言：`date`、`date-time`、`time`、`uuid`、`uri`、`email`。其它 `format` 视为注解，不做强制校验。
- 不做类型强制/默认值填充；模块收到的 JSON 与调用方提交的一致。
- 建议输入/输出都使用 `additionalProperties: false`；由于契约冻结，新增字段应注册新能力名。

### 4.4 示例

```json
// schemas/is_workday.input.json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "date": { "type": "string", "format": "date" }
  },
  "additionalProperties": false
}
```

```json
// schemas/is_workday.output.json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "required": ["date", "is_workday", "day_type"],
  "properties": {
    "date": { "type": "string", "format": "date" },
    "is_workday": { "type": "boolean" },
    "day_type": {
      "enum": ["workday", "weekend", "holiday", "makeup_workday"]
    },
    "name": { "type": "string" }
  },
  "additionalProperties": false
}
```

## 5. 命名规则

### 5.1 模块 ID

- 正则：`^[a-z][a-z0-9-]{1,63}$`。
- 小写字母开头；允许小写字母、数字、连字符；长度 2–64。
- 保留字：`kernel`、`core`、`hub`、`nexus`、`system`、`admin`。
- 模块 ID 不进入能力名；不要用模块 ID 做能力前缀来制造“私有命名空间”。

### 5.2 能力名

- 正则：`^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$`。
- 小写字母开头；点分至少两段；段内允许小写字母、数字、下划线；不允许连字符；总长 ≤ 128。
- 能力名是全局公开契约，不是模块内部函数名；不要包含 URL、端口、类名、供应商 SDK 名称等实现细节。
- 多来源用不同能力名区分：

```text
workday.a.is_workday
workday.b.is_workday
```

- 不要写 `workday.v1` / `workday.v2` 这种“版本后缀”做路由；能力没有版本号。破坏性变化直接注册新名字，旧名 deprecated。
- 说明性文字放在 `description`，不要塞进名字。

### 5.3 名字即契约

- 能力名一旦注册，就是公开契约；重命名等价于新契约。
- 同一能力同一时刻只能有一个 provider；不允许通过改名绕过冲突来制造“多提供者”。
- 多来源是“多能力”，不是“同一能力多 provider”；消费方自行选择或合并，或由一个聚合模块提供新的单一能力。

## 6. 发现、启用、禁用、替换

> **V2 行为变更**：本节描述 V1 的“启用即全量注册”；V2 改为“启用不发布、按能力 publish/unpublish”，并增加 `requires` 删除保护。以 [18-V2 能力生命周期](18-v2-capability-lifecycle.md) 为准。

### 6.1 启动扫描与 rescan

- Hub 启动时扫描 `modules/` 根目录（默认 `/app/modules`，可配置）；只扫描一层。
- 新发现的模块状态为 `disabled`，不会自动注册能力、不会自动启动。
- 管理员可通过管理 UI/API/CLI 触发 rescan；v1 不做文件系统 watcher。
- 扫描时记录 manifest 哈希；模块启用后 manifest 变化不会被热加载，模块标记 `restart_required`，旧进程/旧绑定继续服务，直到管理员禁用/启用。
- 模块目录消失：模块标记 `missing`，解除能力绑定并停止进程；能力定义保留。
- 两个目录声明相同 `id`：两个模块都标记 `conflict`，都不允许启用，直到管理员修正。
- 模块代码变更但 manifest 未变：Hub 无法可靠检测；管理员应主动重启模块。

### 6.2 启用流程

启用是一个**原子操作**：

```text
enable(module):
  1. 加载并严格校验 module.yaml
  2. 校验 runtime / 路径 / config / secrets
  3. 校验能力 schema 文件（JSON、JSON Schema、自包含）
  4. BEGIN
       for cap in provides:
         计算 schema_hash 与语义标记
         if 能力不存在:
             创建能力定义（status=no_provider）
         else:
             if schema_hash 或 idempotent/side_effects 不一致:
                 fail schema_mismatch
         if 已有其他 provider:
             fail capability_conflict
         bind provider
     COMMIT
  5. module.enabled = true
  6. resident: 启动进程；on_demand: 标记可用，等待首次调用
```

- 任一步失败：整次启用回滚（包括本事务内新建的能力定义），模块保持 `disabled`，记录 `last_error`。
- 能力冲突不会影响已有 provider；第二个模块启用失败。
- resident 启动失败发生在注册提交之后：模块保持 enabled，`runtime_state=failed/degraded`，能力仍绑定，调用返回 `provider_unavailable`；按重启策略重试。达到失败阈值后转为 `disabled` 并解绑（能力变为 `no_provider`）。
- on_demand 首次调用启动失败：模块保持 enabled，绑定保留，当前调用返回 `provider_unavailable`；下次调用可重试。
- 配置/密钥缺失在注册前失败，不产生绑定。

### 6.3 禁用流程

```text
disable(module):
  1. 立即解绑该模块的全部能力（新调用得到 no_provider）
  2. 停止接受新的 invoke
  3. 等待在途调用结束（默认 3s 宽限）
  4. 发送 shutdown；3s 未退出则杀进程树
  5. module.enabled = false，状态 disabled
  6. 能力定义保留；事件/审计记录
```

- 解绑是立即的：禁用开始后，新调用不应再命中即将停止的 provider。
- 在途调用可以完成；超过宽限被取消/杀掉。
- 禁用不删除能力定义；能力只是变为 `no_provider`。

### 6.4 替换流程

v1 不做热切换，替换是两步运维操作：

```text
disable(old-provider)   → 能力变为 no_provider
enable(new-provider)    → schema 一致则绑定；否则 schema_mismatch
```

- 中间存在短暂 `no_provider` 窗口；消费方应处理该错误。
- 第二个 provider 不能在旧 provider 仍绑定时启用（`capability_conflict`）。
- 新 provider 启用失败时，可重新启用旧 provider 恢复；旧的能力定义/绑定信息仍在。
- 未来如需要，可做显式 `replace` 事务（校验新模块 → 原子换绑 → 排空旧模块 → 失败回滚），但不属于 v1。

### 6.5 失败与回滚

| 情况 | 结果 |
|---|---|
| manifest/schema 非法 | 启用失败 `manifest_invalid`；无绑定；模块 disabled |
| schema 与已注册能力不一致 | 启用失败 `schema_mismatch`；无绑定；模块 disabled |
| 能力已有 provider | 启用失败 `capability_conflict`；原 provider 不受影响 |
| 模块 ID 重复 | 扫描/启用失败 `module_id_conflict`；相关模块 conflict/disabled |
| runtime 配置非法 | 启用失败 `runtime_invalid` |
| 配置/密钥缺失 | 启用失败 `config_invalid` / `secret_missing` |
| resident 启动失败 | 注册已提交；模块 failed/degraded；调用 `provider_unavailable`；按策略重试 |
| on_demand 首次启动失败 | 当前调用 `provider_unavailable`；绑定保留，下次可重试 |

## 7. 模块状态

模块状态用于管理台/API 展示；能力绑定与可调用性随之变化。

| 状态 | 含义 | 能力绑定 | 可调用 | 说明 |
|---|---|---|---|---|
| `disabled` | 已安装但未启用 | 无 | 否 | 调用得到 `no_provider`；可启用 |
| `starting` | 已启用，进程启动/握手中 | 有 | 排队 | 在 deadline 内等待 ready；超时/失败返回错误 |
| `ready` | 已启用且可用 | 有 | 是 | on_demand 可能当前没有进程（idle）；resident 进程存活 |
| `degraded` | 已启用，provider 不健康/重启中 | 有 | 可能失败 | 调用可能 `provider_unavailable`/`timeout`；UI 告警 |
| `failed` | 已启用，启动失败/重试中 | 有 | 否 | 调用 `provider_unavailable`；达到阈值转 `disabled` |
| `stopping` | 正在停止（禁用/关闭/重启） | 通常已解绑 | 否 | 新调用按 `no_provider`；在途最多等 3s |
| `conflict` | 扫描/启用发现无法自动解决的冲突 | 无 | 否 | 例如模块 ID 重复；需管理员修正 |
| `missing` | 模块目录消失 | 无 | 否 | 自动解绑；能力定义保留 |

补充：

- `busy` 是单次调用的瞬时状态，不作为模块持久状态。
- `conflict` 主要用于扫描级冲突（例如两个目录声明同一模块 ID）；能力冲突通常使启用失败并让模块停留在 `disabled`，在 UI 的 `last_error` 中显示 `capability_conflict`。
- `restart_required` 是标志位，不是状态：manifest 变化后置位，旧绑定/旧进程继续服务；禁用/启用后清除。
- `disabled` 的模块不绑定能力；能力定义仍可被其他模块绑定或保持 `no_provider`。
- 能力级状态（`active`/`no_provider`/`degraded`/`deprecated`）与模块状态相关但不等同；`deprecated` 不阻止调用；见 [05-能力模型](05-capability-model.md#24-能力状态)。

## 8. 模块作者职责

### 8.1 运行与依赖

- 自带依赖/venv/可执行文件；不要依赖中枢的 Python 环境。
- 使用 Linux 构建 venv；Windows 下构建的 venv 不能直接挂入 Linux 容器。
- 实现 [04-运行协议](04-runtime-protocol.md)：stdout 只写协议，stderr 写日志；不要 print 调试信息到 stdout。
- 使用官方 Python SDK（v1）处理 framing、握手、dispatch、`call`、`emit`、state、ping、shutdown、EOF；不要手写半套协议。
- 初始化要快；重依赖延迟到首次调用或后台加载，避免冷启动超时。
- 模块可以被随时杀死（on_demand 空闲/超时）；需要跨调用保留的数据写入 `data_dir`，并在返回前完成持久化。

### 8.2 能力实现

- 严格实现 manifest 声明的 schema；不要输出 schema 之外的结构。
- `idempotent: true` 只用于确实可安全重复执行的操作；有副作用的能力要诚实标记 `side_effects`。
- 处理取消：收到 `cancel` 后尽快停止并返回 `cancelled`；不要吞掉取消信号。
- 不依赖调用方身份；不感知 provider 身份；不要从能力名推断“谁在调用”。
- 不在模块内部直接连接另一个模块；所有跨模块调用经中枢 `call`。
- 不在 `init` 阶段调用其他模块；避免启动期环路。
- v1 单模块同时只有 1 个 `invoke`；但模块可以在处理 `invoke` 时发起 `call`，SDK 需要支持双向消息。
- 避免自己调用自己；避免 A→B→A 的环（内核会检测并拒绝，但模块设计应避免）。

### 8.3 配置、密钥与数据

- 配置由 Hub 校验后通过 `init` 传入；模块不要监听/解析配置文件。
- 密钥通过 `init` 注入；不要写入日志、argv、env 或代码目录。
- 使用 `init` 注入的 `data_dir` 做持久化；不要写模块代码目录；自行清理/限额。
- 状态只能通过 `state.set/get/delete` 操作自己的模块作用域；`module_id` 由 Hub 注入，`namespace` 由模块自选；不要把状态当跨模块数据通道。TTL、配额、清理规则见 [07-状态与事件](07-state-and-events.md)。
- 日志走 stderr；避免高频刷屏（内核对日志限流 1000 行/分钟）。
- 网络请求、重试、限流、认证由模块自己负责；Hub 不代理外部系统中的业务请求。

### 8.4 健康与关闭

- resident 模块必须响应 `ping`；维护外部连接并在断线后自行重连。
- resident 进程崩溃后由内核按退避重启；模块应保证启动可重复（不要依赖残留内存状态）。
- 处理 `shutdown`：停止接收新工作、释放连接、落盘、退出；不要无限阻塞。
- 处理 stdin EOF：父进程退出时立即退出，避免孤儿进程。
- 生命周期内不要自行 fork 出脱离父进程的子进程；如果必须，确保能被信号/进程树清理。

### 8.5 安全边界

- 模块是可信代码；子进程不是安全沙箱。不要读取中枢数据库、密钥文件或其它模块的 `data_dir`。
- 不要绕过中枢直接连接其他模块；这会被视为破坏契约（内核无法拦截，但属于违约）。
- `permissions` 只是声明/展示；不要把它当运行时保护。

## 9. 版本

三类版本号互不替代：

| 名称 | 位置 | 含义 | 兼容性 |
|---|---|---|---|
| `manifest_version` | `module.yaml` | manifest 规范版本 | Hub 只接受支持的版本（v1 = 1） |
| `protocol` | `module.yaml` / 协议信封 `v` | 运行协议版本 | Hub 与模块必须一致（v1 = 1） |
| 模块 `version` | `module.yaml` | 模块实现 semver | 仅展示/排障；Hub 不做依赖求解 |
| 能力版本 | 无 | 能力名即契约 | 没有版本路由；变化注册新名字 |

规则：

- Hub 拒绝不支持的 `manifest_version`/`protocol`（`manifest_invalid`/`protocol_mismatch`）。
- 模块升级：替换目录 → `restart_required` → 禁用/启用；不做热加载。
- 模块升级如果修改能力 schema/语义：必须注册新能力名；旧名 deprecated，等消费方迁移后删除。
- 能力名不能靠“升 module version”悄悄改变语义；契约稳定性由 schema_hash + 语义标记 + 哈希比较保证。

## 10. 最小检查清单

模块提交前自检：

- [ ] `module.yaml` 无重复键、无未知字段、字段范围合法
- [ ] `id` 符合正则且不与已有模块冲突
- [ ] `protocol`/`manifest_version` 为 1
- [ ] 能力名符合点分小写规则，manifest 内不重复
- [ ] 输入/输出 schema 为 JSON Schema 2020-12、自包含、无外部 `$ref`
- [ ] schema 文件路径在模块目录内且存在
- [ ] `idempotent`/`side_effects` 与实现一致
- [ ] 模块自带 Linux venv/依赖，`runtime.entry`/`command` 可执行
- [ ] stdout 只输出协议 JSON；日志走 stderr
- [ ] `init` 在 10s 内完成；能处理 config/secrets/data_dir
- [ ] 单次 `invoke` 在能力超时内完成；能响应 `cancel`
- [ ] resident 能响应 `ping`、能处理 `shutdown` 和 stdin EOF
- [ ] 不打印密钥；不写模块代码目录；不直接连接其他模块
- [ ] 用 mock Hub/契约测试验证成功、错误、超时、取消路径
