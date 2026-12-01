# micro-nexus

一个独立、模块化、以能力契约为核心的通用调度中枢。

micro-nexus 不绑定任何具体平台。Todo、日历、笔记、AI、墨水屏、Home Assistant 等都以**模块**形式接入；中枢负责模块生命周期、能力注册与路由、调度、状态/事件、API 与管理界面。模块之间不直接依赖，只依赖中枢注册的稳定能力契约。

> **当前状态**：设计基线 v1.0（2026-11-30）、V2 能力生命周期（2026-12-01）与可运行实现。设计文档见 `docs/`；V2 变更见 [`18-v2-capability-lifecycle.md`](docs/18-v2-capability-lifecycle.md)。

## 快速开始

### 本机（Windows / Python 3.12）

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

$env:NEXUS_ADMIN_PASSWORD = "change-me-please-123"   # 首次启动用，至少 12 字符
$env:NEXUS_DATA_DIR = (Join-Path (Get-Location) "data")
$env:NEXUS_MODULES_DIR = (Join-Path (Get-Location) "modules")
.\.venv\Scripts\python.exe -m nexus serve --host 127.0.0.1 --port 8080
```

打开 <http://127.0.0.1:8080/ui>，用上述密码登录。首次启动后密码哈希写入 SQLite，
`NEXUS_ADMIN_PASSWORD` 不再需要；可在“设置”页改密或直接删除环境变量。

流程：登录 → “模块”页扫描 `modules/` → 启用 `demo-echo` / `demo-client` → 在模块详情里逐个“发布”能力
（启用本身不发布任何能力）→ “能力”页试调用 → “规则”页新建规则并运行 → “任务”页查看步骤与日志。

### V2 能力生命周期

- `enable` 只启用模块，不向中枢注册能力。
- 在模块详情中按能力 `publish` / `unpublish`；`publish` 会按 manifest schema 创建或校验定义。
- `requires` 是硬依赖：模块只能调用声明过的能力；启用中的模块会阻塞其依赖能力的删除。
- 能力只有在无 provider、无启用模块硬依赖、无启用规则引用时才可删除；禁用模块/规则和 token scope 只作告警。
- `disable` 会撤回该模块全部能力，但保留发布偏好；重新启用后需要显式重新发布。

### Docker

```bash
export NEXUS_ADMIN_PASSWORD='change-me-please-123'
docker compose up --build
```

访问 <http://127.0.0.1:8080/ui>。`modules/` 以只读卷挂载；`/data` 保存 SQLite、密钥与备份。
如果 Docker daemon 未启动，`docker compose` 会直接报连接失败，这不是应用错误。

### 测试

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check src tests
```

### 目录

```text
src/nexus/             内核、运行时、能力、调度、API、UI、SDK
modules/               demo-echo / demo-client 示例模块
tests/                 pytest 单元、集成、API 测试
docs/                  17 篇设计文档
Dockerfile             Python 3.12 + tini 单容器镜像
docker-compose.yml     单服务 + modules/data 卷
config.example.yaml    完整配置示例
scripts/dev.ps1        本机开发启动脚本
```

v1 管理台为 Jinja2 服务端渲染；HTMX 交互属于渐进增强，未引入 Node 构建链。实现范围与限制见
[`15-roadmap.md`](docs/15-roadmap.md) 和 [`16-decisions.md`](docs/16-decisions.md)。

## 核心原则

1. **模块独立**：模块是可独立部署/更新的子进程，自带依赖；中枢不 import 模块代码。
2. **能力唯一**：所有能力注册到中枢，名称全局唯一，同一能力同一时刻只有一个提供者，没有私有能力。
3. **契约稳定**：能力名就是契约，schema 冻结；任何变化都注册新能力名。
4. **统一调度**：内核持有调度时钟、任务队列与规则求值；触发源和动作可插拔。
5. **数据中心**：能力输入/输出是 JSON，按 JSON Schema 校验；大对象走引用。
6. **双向交互**：模块既能提供能力，也能通过中枢调用其它模块的能力；事件由规则转成能力调用。
7. **平台无关**：Home Assistant 只是一个普通模块，不享受任何内核特权。
8. **可扩展**：新增数据源、处理器、输出设备只需要新增模块并注册能力，不修改内核和已有模块。

## 一眼架构

```text
                      ┌────────────────────────────────────────────┐
                      │                micro-nexus                  │
                      │                                            │
  HTTP clients ──────▶│  API / Auth / SSE        Web UI (HTMX)      │
  (scripts, HA,       │        │                     │             │
   dashboards)        │        ▼                     ▼             │
                      │  ┌──────────────────────────────────────┐  │
                      │  │              内核 (Kernel)            │  │
                      │  │ 能力注册表 · 路由 · 契约校验 · 调度器  │  │
                      │  │ 规则引擎 · 任务队列 · 状态库 · 事件总线│  │
                      │  │ SQLite · 可观测性                     │  │
                      │  └───────────────┬──────────────────────┘  │
                      │                  │ stdio JSON Lines         │
                      │        ┌─────────┴─────────┐               │
                      │        ▼                   ▼               │
                      │   on_demand 模块       resident 模块        │
                      │   （调用时拉起）        （常驻/事件源）      │
                      └────────┬───────────────────┬───────────────┘
                               │                   │
                       外部 HTTP API          MQTT / WebSocket /
                       (Todo、日历、AI…)      HTTP 长连接 / 设备
```

## 关键决策摘要

| 主题 | 决策 |
|---|---|
| 运行形态 | 同容器子进程；v1 不做进程内插件、不做外部模块运行时 |
| 生命周期 | `on_demand` + `resident`；启动 10s、调用 30s、空闲 60s、并发 1、全局子进程 4 |
| 能力 | 全局唯一、全部注册、单提供者、无私有能力；能力名即契约，schema 冻结 |
| 能力生命周期 | V2：启用不发布；按能力 publish/unpublish；无 provider 且无消费者才可删除 |
| 提供者 | 不做热切换；冲突拒绝；替换 = 停旧 → 启新；无提供者返回 `no_provider` |
| 多来源 | 多能力名（如 `workday.a.is_workday`），中枢不做聚合 |
| 调用 | 逻辑直连、物理经中枢；模块通过 stdio `call`，外部客户端走 HTTP |
| 事件 | 模块只 `emit`，不订阅；事件由规则转成能力调用 |
| 状态 | 模块私有持久化，不是跨模块契约；跨模块数据走能力 |
| 协议 | JSON Lines over stdio；自定义信封；JSON + JSON Schema 2020-12 |
| 部署 | Docker 单容器；`modules/` + `/data`；tini；SQLite WAL |
| 技术栈 | Python 3.12 + uv + FastAPI + Pydantic + SQLite + HTMX |
| UI | 内核自带管理客户端，不是运行期模块；模块 UI 面板二期 |

完整决策与理由见 [`16-decisions.md`](docs/16-decisions.md)。

## 文档地图

| 编号 | 文档 | 内容 |
|---|---|---|
| 01 | [需求分析](docs/01-requirements.md) | 目标、非目标、场景、功能/非功能需求、约束、验收标准 |
| 02 | [系统架构](docs/02-architecture.md) | 系统上下文、内核/模块边界、运行时、数据流、技术栈 |
| 03 | [模块契约](docs/03-module-contract.md) | manifest 规范、能力声明、schema、发现/启用/禁用 |
| 04 | [运行协议](docs/04-runtime-protocol.md) | JSON Lines 协议、握手、调用、取消、生命周期、错误码 |
| 05 | [能力模型](docs/05-capability-model.md) | 注册/绑定、调用语义、无提供者、多来源、内置函数 |
| 06 | [调度与规则](docs/06-scheduling-and-rules.md) | 调度器、触发器、任务模型、规则 DSL、表达式 |
| 07 | [状态与事件](docs/07-state-and-events.md) | 模块私有状态、事件总线、ingress、保留策略 |
| 08 | [API 与鉴权](docs/08-api-and-auth.md) | HTTP API、令牌、scope、SSE、错误格式 |
| 09 | [Web UI](docs/09-web-ui.md) | 管理台页面、HTMX、表单、规则编辑器 |
| 10 | [存储设计](docs/10-storage.md) | SQLite 表结构、迁移、保留、备份、加密 |
| 11 | [安全模型](docs/11-security.md) | 信任边界、密钥、权限、审计、网络暴露 |
| 12 | [可观测性](docs/12-observability.md) | 日志、任务历史、调用审计、指标、排障 |
| 13 | [部署](docs/13-deployment.md) | Docker Compose、卷、模块环境、升级、备份 |
| 14 | [测试策略](docs/14-testing.md) | 单元/契约/集成/E2E、mock 模块、CI |
| 15 | [路线图](docs/15-roadmap.md) | 阶段、MVP、验收标准、风险、未来工作 |
| 16 | [设计决策](docs/16-decisions.md) | ADR 列表与理由 |
| 17 | [术语表](docs/17-glossary.md) | 中英文术语与约定 |
| 18 | [V2 能力生命周期](docs/18-v2-capability-lifecycle.md) | requires 硬依赖、按能力发布/撤回、删除校验、V1→V2 迁移 |

## 建议阅读顺序

1. 先读本文和 [`01-requirements.md`](docs/01-requirements.md)，理解边界与非目标。
2. 再读 [`02-architecture.md`](docs/02-architecture.md) 和 [`16-decisions.md`](docs/16-decisions.md)，理解为什么这样分层。
3. 模块作者读 [`03-module-contract.md`](docs/03-module-contract.md)、[`04-runtime-protocol.md`](docs/04-runtime-protocol.md)、[`05-capability-model.md`](docs/05-capability-model.md)。
4. 平台开发者读 [`06-scheduling-and-rules.md`](docs/06-scheduling-and-rules.md)、[`07-state-and-events.md`](docs/07-state-and-events.md)、[`10-storage.md`](docs/10-storage.md)。
5. 运维/部署读 [`13-deployment.md`](docs/13-deployment.md)、[`11-security.md`](docs/11-security.md)、[`12-observability.md`](docs/12-observability.md)。

## 非目标（v1）

多用户/RBAC、多中枢/分布式调度、第三方模块安全沙箱、能力热切换、二进制能力返回、可视化规则编排器、模块自定义 UI 页面、外部 HTTP 模块运行时、事件重放/精确一次投递、多提供者能力与中枢级聚合。完整列表见 [`16-decisions.md`](docs/16-decisions.md#adr-024-v1-非目标)。

## 文档约定

- 文档使用中文；YAML/JSON 字段、能力名、错误码使用英文。
- 所有示例为接口/契约示意，不代表最终实现代码。
- 术语“模块”与“插件”同义，统一使用“模块”。
- 设计文档只描述契约与行为，不包含具体业务模块的实现细节（如何请求 Todo API、如何渲染墨水屏等属于模块自己的事）。
