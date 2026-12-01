# 18. V2 能力生命周期与依赖

> 状态：V2 设计基线（2026-12-01）
> 相关文档：[03 模块契约](03-module-contract.md) · [05 能力模型](05-capability-model.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [16 设计决策](16-decisions.md)

V2 在 V1 的“能力注册表 + 单提供者”基础上，补齐两件事：

1. 模块启用不再自动发布全部能力，改为**按能力 publish/unpublish**；
2. 模块可以声明硬依赖 `requires`，能力定义只有在**无 provider、无启用模块硬依赖、无启用规则引用**时才允许删除。

本文是 V2 的权威说明；与 V1 文档冲突时，以本文为准。

## 1. 能力状态

| 状态 | 含义 | 可调用 | 可删除 |
|---|---|---|---|
| `declared` | 模块 manifest 声明了 `provides`，但从未发布 | 否（定义可能不存在） | 不适用 |
| `published` | 某模块是当前 provider | 是 | 否 |
| `unpublished` | 无 provider，定义保留 | 否，返回 `no_provider` | 仅当无硬消费者 |
| `deleted` | 定义从注册表移除 | 否，`capability_not_found` | — |

`enable` / `disable`、`publish` / `unpublish`、`delete` 是四组不同操作：

```text
enable(module)      只启用模块，不创建定义、不绑定 provider
publish(cap)        创建定义（若不存在）+ 绑定 provider + 记录发布选择
unpublish(cap)      解绑 provider，定义保留；手动撤回会清除该模块的发布选择
disable(module)     解绑该模块全部 provider，保留定义和发布选择
delete(cap)         无 provider 且无硬消费者时，硬删除定义 + 审计
```

## 2. Manifest：`requires`

`requires` 是模块级硬依赖列表，元素为能力名：

```yaml
id: eink-gw
# ...
provides:
  - name: eink.refresh
    # ...
requires:
  - workday.a.is_workday
```

- `requires` 只声明“我需要这个能力”，不声明提供者；provider 可以换人。
- 模块调用能力时，V2 **强制**该能力必须在自己的 `requires` 中；否则返回 `undeclared_dependency`。这样删除校验才有意义。
- `requires` 允许引用尚未注册/暂时 `no_provider` 的能力；模块启用不会被阻塞，但状态为 `degraded`，`missing_requirements` 记录缺失项。
- 硬依赖在模块 **enabled** 期间阻塞能力删除；disabled 模块只作告警，不阻塞。
- V1 的 `consumes` 保留为兼容字段，语义仍是 advisory；V2 不使用它做调用 ACL 或删除阻塞。新模块应使用 `requires`。

## 3. 发布与撤回

### 3.1 enable

```text
enable(module):
  校验 manifest / runtime / config / secrets / schemas
  module.enabled = true
  resident: 启动进程；on_demand: 等待首次调用
  不创建能力定义、不绑定 provider
  根据 requires 计算 ready / degraded
```

- 发布选择（`module_capability_selections`）保留，但**不会自动发布**。
- Hub 重启不会重新 enable；已存在的 provider 绑定保持，不因重启掉线。

### 3.2 publish

```text
publish(module, capability):
  模块必须 enabled，且 capability 在 manifest.provides 中
  BEGIN
    能力定义不存在 -> 用 manifest schema 创建
    定义存在   -> schema_hash/语义必须一致，否则 schema_mismatch
    已有 provider:
      同一模块 -> 幂等成功
      其他模块 -> capability_conflict
    绑定 provider
    记录发布选择
  COMMIT
  发送 capability.published 事件；刷新依赖该能力的模块状态
```

- 发布不启动 on_demand 模块进程；首次调用才拉起。
- 发布选择持久化；disable 后重新 enable 仍需管理员显式重新发布。

### 3.3 unpublish

- 只能撤回本模块的 provider；provider 属于其他模块时返回 `capability_conflict`。
- 删除 `capability_providers` 行，定义保留，状态 `no_provider`。
- 手动 unpublish 清除该模块的发布选择（`module_capability_selections`）。
- 已启用且 `requires` 该能力的模块会变为 `degraded`，但 **unpublish 不被阻塞**——provider 故障时仍应允许撤回。

### 3.4 disable

- 解绑该模块全部 provider（能力变 `no_provider`），停止进程，模块 disabled。
- 能力定义保留，发布选择保留；依赖这些能力的其他模块变为 degraded。
- 重新 enable 不自动发布；需要显式 publish（发布选择仅用于 UI 提示“已选”）。

## 4. 删除与依赖校验

### 4.1 删除前置条件

`delete(capability)` 必须同时满足：

1. 能力定义存在；
2. 没有 `capability_providers` 行（包括 stale provider；先解绑/修复）；
3. 没有 **enabled** 模块的 `requires` 引用；
4. 没有 **enabled** 规则（current version）的 `call` 动作引用。

以下只产生告警，不阻塞删除：

- disabled 模块的 `requires`：删除后模块重新启用会变 degraded；
- disabled 规则的引用：规则重新启用时校验失败；
- 未撤销 token 的 `capability:call:<name>` scope：调用会得到 404，可提示管理员撤销；
- 历史 job/step/capability_call 记录：保留名称字符串，不影响删除。

### 4.2 错误

| 情况 | 错误码 |
|---|---|
| 能力不存在 | `capability_not_found` |
| 仍有 provider | `capability_has_provider` |
| 仍被启用模块/规则使用 | `capability_in_use`（details 带 blockers） |
| 模块调用了未声明的能力 | `undeclared_dependency` |

删除是**硬删除**：删除 `capabilities` 行、清理该能力的发布选择，写 `capability.delete` 审计和 `capability.deleted` 事件。删除后模块仍可在 manifest 中声明该能力；再次 publish 会重新创建定义（同名可能使用不同 schema，因为删除前已保证无消费者）。

### 4.3 原子性与陈旧绑定

- 删除在 SQLite 事务中重新校验 provider 和启用消费者，避免 publish/enable 与 delete 的竞态。
- `scan` 发现模块目录/ manifest 消失时，除标记 `missing` 外必须解绑其 provider 并停止进程，否则陈旧 provider 会卡住删除。
- 发布/撤回/删除/模块启用应由模块级锁串行化（同一模块不并发执行这些操作）。

## 5. provider 替换

```text
disable(calendar)       → workday 变 no_provider
enable(A)               → 不发布
publish(A, workday)     → schema 一致则绑定
```

- 消费方只按能力名调用，不感知 provider 变化。
- A 的 schema/语义必须与已注册定义完全一致；否则 `schema_mismatch`，不能“同名换契约”。若不一致，应使用新能力名并迁移消费方。

## 6. 模块状态与依赖

- `ready`：enabled，且所有 `requires` 满足（provider 存在）。
- `degraded`：enabled，但至少一个 `requires` 无定义或无 provider；`missing_requirements` 列出缺失项。provider 存在但健康异常时由运行时状态另行体现。
- 能力 publish/unpublish/disable 后会刷新受影响的 enabled 模块状态。
- 模块详情页展示：
  - `declared_capabilities`：manifest 声明的全部能力、定义是否存在、是否发布、是否被选、provider；
  - `requirements`：requires 列表、满足状态、provider；
  - `missing_requirements`。

## 7. 存储与迁移

V2 迁移 `0002_v2_capability_lifecycle.sql` 新增：

| 表 | 用途 |
|---|---|
| `module_requirements(module_id, capability_name)` | 硬依赖边；用于调用 ACL 和删除阻塞 |
| `module_capability_selections(module_id, capability_name, selected_at_ms)` | 发布偏好；与 active provider 分离 |

迁移会把 V1 已有的 `capability_providers` 回填为发布选择；V1 已启用的 provider 绑定保持不变，不因升级自动撤回。V2 新的 enable 行为只影响升级后的启用操作。

## 8. API 与 UI

新增/变更：

- `POST /api/v1/modules/{id}/capabilities/{name}/publish`
- `POST /api/v1/modules/{id}/capabilities/{name}/unpublish`
- `GET /api/v1/capabilities/{name}/dependents`
- `DELETE /api/v1/capabilities/{name}`
- `GET /api/v1/modules/{id}` 返回 declared/published/requirements/missing_requirements
- 模块页：每个声明能力显示“发布/撤回”；requires 表显示满足状态
- 能力页：显示 required_by、规则引用、token 提示，只有可删除时显示删除按钮

## 9. 兼容性

- `manifest_version` 仍为 `1`；`requires` 是可选新增字段，旧 manifest 可继续加载。
- 旧模块若不声明 `requires` 却调用能力，V2 会返回 `undeclared_dependency`；这是有意的行为变更，模块需要补声明。
- 旧的 `consumes` 不影响 V2 删除/调用，不建议新模块使用。
- 现有测试覆盖：启用不发布、选择性发布、冲突、撤回、硬依赖阻塞删除、规则阻塞删除、undeclared 调用、缺依赖 degraded、发布偏好持久化、restart 保持绑定。

## 10. 运维补充（V2.1）

### 10.1 模块目录丢失

- 运行中的 `POST /modules/scan` 发现目录/manifest 消失：模块标记 `missing`、解绑 provider、停止进程；配置、密钥和私有状态暂时保留，便于排查。
- Hub 启动时扫描会**移除** missing 模块行及其配置、密钥、私有状态；能力定义保留为 `no_provider`，可手动删除或由其他模块重新发布。
- 启动扫描有 manifest 解析错误时，不执行自动移除，避免把临时损坏的模块目录当成删除。
- 模块详情/列表对 missing 模块显示“从系统移除”，调用 `POST /api/v1/modules/{id}/forget` 立即清理；missing 模块的 enable/restart 返回 `module_missing`，不再进入加载/启动流程。
- 清理会删除模块配置；若只是临时移走模块，应先移回再重启或重新扫描。

### 10.2 模块配置持久化

- 模块配置存于 `module_configs`，`set_config` 通过 UPSERT 持久化；Hub 重启后 `get_config` 和模块 `init.config` 都从数据库读取。
- 生产环境必须把 `NEXUS_DATA_DIR` 指向持久化卷（Docker 默认 `/data`）。`docker-compose.yml` 中使用 `./data` 会把数据库写进容器可写层，容器重建后配置和数据库一起丢失。

### 10.3 修改密码

- Web UI“设置”页提供当前密码、新密码、确认新密码；调用现有 `AuthService.change_password`，至少 12 字符。
- 修改成功后 session epoch 递增，所有既有会话失效，跳转登录页并提示使用新密码。
