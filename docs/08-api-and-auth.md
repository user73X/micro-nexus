# 08 API 与鉴权

> 状态：设计基线 v1.0，2026-11-30  
> 相关文档：[04 运行协议](04-runtime-protocol.md) · [05 能力模型](05-capability-model.md) · [06 调度与规则](06-scheduling-and-rules.md) · [07 状态与事件](07-state-and-events.md) · [09 Web UI](09-web-ui.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md)

本文定义 micro-nexus 的 HTTP 管理 API、能力调用 API、事件 ingress、SSE 流和鉴权模型。模块与内核之间走 stdio 协议（见 [04 运行协议](04-runtime-protocol.md)），不使用 HTTP token；HTTP API 只面向管理 UI、脚本、外部系统和异步调用方。

## 1. API 约定

### 1.1 基础

- 基础路径：`/api/v1`；管理 UI 在 `/ui`（见 [09 Web UI](09-web-ui.md)）。
- 请求/响应：`application/json; charset=utf-8`；文件上传/下载不在 v1。
- 所有时间输入输出使用 RFC3339；输出统一 UTC（`Z`），输入接受带偏移的时间。
- ID 前缀：`job_`、`evt_`、`tok_`、`tr_`；规则 id 由用户定义；模块 id/capability 名按各自规范。
- 请求可带 `X-Trace-Id`；没有则服务端生成。响应头返回 `X-Trace-Id`，错误体也带 `trace_id`。
- 成功响应直接返回资源或列表对象；失败统一使用错误信封。

### 1.2 错误信封

```json
{
  "error": {
    "code": "no_provider",
    "message": "capability has no provider",
    "details": {"capability": "eink.refresh"},
    "retryable": false,
    "trace_id": "tr_01J..."
  }
}
```

| 字段 | 说明 |
|---|---|
| `code` | 稳定字符串错误码，见各模块文档；新增是加法兼容 |
| `message` | 人类可读说明，不保证稳定 |
| `details` | 可选结构化细节，如 capability、job_id、字段名 |
| `retryable` | 调用方是否可安全重试；非幂等副作用不自动重试 |
| `trace_id` | 关联 trace |

HTTP 状态码与内部错误码分离：HTTP 表示传输/资源语义，`code` 表示业务/能力语义。映射见 4.5。

### 1.3 分页

- 一般列表：`limit`（默认 50，最大 200）+ `offset`；响应 `{"items":[...],"total":123,"next_offset":50}`。
- 事件列表：append-only，使用 `after_seq`（升序）或 `before_seq`（降序）+ `limit`；响应带 `next_after_seq` / `next_before_seq`。
- 非法 `limit`/`offset` 返回 422。

### 1.4 时区

- API 时间戳统一 UTC；规则调度按规则 `timezone`。
- 中枢默认时区 `Asia/Shanghai`，来自设置；仅影响 cron/日期函数/UI 展示，不影响存储。

## 2. 鉴权模型

### 2.1 主体

| 主体 | 凭证 | 权限 |
|---|---|---|
| 管理员（单用户） | 会话 cookie + CSRF | 全部管理 API；可调用能力、触发规则、读事件/状态、管理 token |
| API token | `Authorization: Bearer nx_...` | 按 token scopes 限制；无管理权限 |
| 模块 | stdio 管道 | 不经过 HTTP；可信代码，见 [04 运行协议](04-runtime-protocol.md) |

同一请求同时带 session 和 bearer 时，以 bearer 为准；管理端点不接受 bearer，返回 403 `admin_required`。

### 2.2 管理员会话

- 登录：`POST /api/v1/auth/login`，请求 `{"password":"..."}`；服务端用 Argon2id 校验密码。
- 首次启动：部署必须提供 `NEXUS_ADMIN_PASSWORD`（兼容 `NX_ADMIN_PASSWORD` 别名）；缺失或为空时启动失败，没有默认密码、不生成随机口令。首次登录后必须修改密码（见 [13 部署](13-deployment.md)）。
- 登录成功后设置 **签名 cookie** `nx_session`：
  - `HttpOnly`、`SameSite=Lax`、`Path=/`；TLS 下加 `Secure`（由 `NEXUS_COOKIE_SECURE` 控制，反代后设为 `true`）。
  - payload 包含 `sub=admin`、`csrf`、`iat`、`exp`、`auth_time`、`epoch`，用 HMAC 签名。
  - 签名密钥由 `/data/secret.key` 经 HKDF-SHA256 派生（`info="nexus-session-v1"`）；不建数据库 session 表。
- 同时设置非 HttpOnly 的 `nx_csrf` cookie 供页面读取，并在登录响应返回 `csrf_token`。CSRF token 也存在签名 session 中；所有 cookie 写请求必须带 `X-CSRF-Token` 或表单 `csrf_token`，服务端用常量时间比较。
- 会话有效期：空闲 12 小时、绝对 7 天；活跃请求重新签发滑动 cookie；`settings.auth.session_epoch` 与 cookie 中的 `epoch` 不一致即失效。
- 登录失败限流：每 IP 5 次/分钟；失败不区分“密码错误/账户锁定”。
- 登出：`POST /api/v1/auth/logout`，需要 CSRF；清除 `nx_session`/`nx_csrf`。
- 修改密码：`POST /api/v1/auth/password`，需要当前密码 + 新密码 + CSRF；成功后递增 `session_epoch`，所有旧 cookie 失效。
- 单管理员，无多用户/RBAC（v1 非目标）。

### 2.3 API token

格式：

```text
nx_<32 bytes random, base64url without padding>
```

- 生成：`secrets.token_urlsafe(32)`，展示一次，之后只存 SHA-256 哈希。
- 数据库保存：`token_prefix`、`last4`、`token_hash`、`scopes_json`、`created_at`、`last_used_at`、`expires_at`、`revoked_at`。
- 默认有效期 90 天，最长 365 天；可在创建时指定更短时间。
- 校验：对 bearer 值算 SHA-256，常量时间比较；同时检查过期/撤销。
- `last_used_at` 最多每分钟更新一次，避免写放大。
- 撤销立即生效；撤销不自动取消已运行的 async job（管理员可取消）。
- token 不出现在 URL、日志、错误消息、UI 列表明文里；UI 只展示前缀和 `last4`。

### 2.4 scope

scope 是字符串，token 创建时由管理员选择；不允许 `admin:*` 发给 token（服务端拒绝）。

| scope | 允许 |
|---|---|
| `capability:call:<name>` | 调用指定能力（精确匹配） |
| `capability:call:*` | 调用任意已注册能力 |
| `event:ingress:<source>` | 向指定 source 写入事件（精确匹配） |
| `rules:run:<rule_id>` | 手动触发指定规则 |

规则：

- 不支持前缀通配（除了 `capability:call:*`）；不支持正则。
- 能力目录/状态查询对任何已认证主体开放（会话或任意有效 token），不需要额外 scope；返回中不包含提供者身份（管理员除外）。
- async 能力调用产生的 job 归调用 token 所有；owner token 可读/取消/重试自己的 job，不需要额外 scope。
- token 不能读事件列表、状态、模块、规则、设置；这些是管理员 API。

### 2.5 模块不使用 HTTP token

模块与中枢同容器、通过 stdin/stdout 通信，管道本身是信任边界。模块调用其他能力走协议 `call`，不经 HTTP，不需要 token；这样避免在模块里分发/轮换 token。只有外部客户端、脚本、UI 使用 HTTP 鉴权。

## 3. 端点总表

`Auth` 列：`public`、`session`（管理员会话）、`token`（bearer，按 scope）、`any`（session 或 token）、`internal`（默认关闭，由网络/反代限制，不依赖应用会话）。

| 方法 | 路径 | Auth | 说明 |
|---|---|---|---|
| GET | `/healthz` | public | 进程存活；不查 DB |
| GET | `/readyz` | public | DB、迁移、关键子系统就绪；不返回敏感详情 |
| GET | `/api/v1/openapi.json` | session | OpenAPI 文档 |
| GET | `/api/v1/docs` | session | Swagger UI（可选） |
| POST | `/api/v1/auth/login` | public | 密码登录，限流 |
| POST | `/api/v1/auth/logout` | session | 登出，需 CSRF |
| GET | `/api/v1/auth/me` | any | 当前主体/权限 |
| POST | `/api/v1/auth/password` | session | 修改密码，需 CSRF |
| GET | `/api/v1/modules` | session | 模块列表 |
| GET | `/api/v1/modules/{id}` | session | 模块详情、manifest、状态、最近错误 |
| POST | `/api/v1/modules/scan` | session | 重新扫描 `modules/` |
| POST | `/api/v1/modules/{id}/enable` | session | 只启用模块，不发布能力，需 CSRF |
| POST | `/api/v1/modules/{id}/disable` | session | 禁用模块并撤回全部 provider，需 CSRF |
| POST | `/api/v1/modules/{id}/forget` | session | 立即移除 missing 模块及其配置/密钥/状态（V2.1），需 CSRF |
| POST | `/api/v1/modules/{id}/capabilities/{name}/publish` | session | 发布单个能力（V2），需 CSRF |
| POST | `/api/v1/modules/{id}/capabilities/{name}/unpublish` | session | 撤回单个 provider，能力定义保留（V2），需 CSRF |
| GET | `/api/v1/modules/{id}/config` | session | 读取配置（不含 secrets 值） |
| PUT | `/api/v1/modules/{id}/config` | session | 保存配置（JSON Schema 校验），需 CSRF |
| GET | `/api/v1/modules/{id}/logs` | session | 模块日志，支持 level/since/limit |
| GET | `/api/v1/capabilities` | any | 能力目录；token 视图不含 provider |
| GET | `/api/v1/capabilities/{name}` | any | 能力详情（schema/status）；token 视图不含 provider |
| GET | `/api/v1/capabilities/{name}/status` | any | `active/no_provider/degraded/deprecated` |
| GET | `/api/v1/capabilities/{name}/dependents` | session | required_by、规则引用、token scope、删除阻塞（V2） |
| DELETE | `/api/v1/capabilities/{name}` | session | 删除能力定义；无 provider/无启用消费者才允许（V2），需 CSRF |
| POST | `/api/v1/capabilities/{name}/invoke` | any | 同步/异步调用能力（scope 见 2.4） |
| GET | `/api/v1/rules` | session | 规则列表（当前版本） |
| POST | `/api/v1/rules` | session | 新建规则（生成 v1），需 CSRF |
| GET | `/api/v1/rules/{id}` | session | 规则当前版本 + 元数据 |
| PUT | `/api/v1/rules/{id}` | session | 保存新版本，需 CSRF |
| DELETE | `/api/v1/rules/{id}` | session | 软删除并禁用，需 CSRF |
| POST | `/api/v1/rules/validate` | session | 只校验 YAML/表达式/能力，不保存，需 CSRF |
| POST | `/api/v1/rules/{id}/run` | any | 手动触发；session 或 `rules:run:<id>` |
| GET | `/api/v1/rules/{id}/runs` | session | 该规则的 job 列表 |
| GET | `/api/v1/rules/{id}/versions` | session | 历史版本（可选） |
| GET | `/api/v1/jobs` | any | 管理员看全部；token 只看自己的 async invoke job |
| GET | `/api/v1/jobs/{id}` | any | admin 或 owner token |
| POST | `/api/v1/jobs/{id}/cancel` | any | admin 或 owner token；session 需 CSRF |
| POST | `/api/v1/jobs/{id}/retry` | any | admin 或 owner token；session 需 CSRF |
| GET | `/api/v1/jobs/{id}/logs` | any | admin 或 owner token |
| GET | `/api/v1/events` | session | 事件查询，`after_seq`/`before_seq` |
| GET | `/api/v1/events/{id}` | session | 事件详情 |
| POST | `/api/v1/ingress/{source}` | any | 事件写入；session 或 `event:ingress:<source>` |
| GET | `/api/v1/stream` | session | SSE 实时刷新（UI 用） |
| GET | `/api/v1/state` | session | 模块状态列表（不含 value） |
| GET | `/api/v1/state/{module_id}/{namespace}/{key}` | session | 状态详情 |
| DELETE | `/api/v1/state/{module_id}/{namespace}/{key}` | session | 管理员清理，需 CSRF |
| POST | `/api/v1/state/cleanup` | session | 批量清理，需 CSRF |
| GET | `/api/v1/tokens` | session | token 列表（前缀/末 4 位/scope/时间） |
| POST | `/api/v1/tokens` | session | 创建 token，明文只返回一次，需 CSRF |
| DELETE | `/api/v1/tokens/{id}` | session | 撤销 token，需 CSRF |
| GET | `/api/v1/settings` | session | 设置（敏感值脱敏） |
| PUT | `/api/v1/settings` | session | 修改设置，需 CSRF |
| GET | `/metrics` | internal | 可选 Prometheus 文本；由 `NEXUS_METRICS_ENABLED` 开启，只允许内网/反代内部访问 |

路由细节：

- `/rules/validate`、`/state/cleanup` 等静态段优先于 `{id}`/`{key}` 参数路由。
- capability 名包含点号（如 `eink.refresh`），按路径段原样传递，不做 URL 解码拆段。
- `source`、`rule_id`、`module_id` 做格式校验，非法返回 422。

## 4. 能力调用 API

### 4.1 请求

```http
POST /api/v1/capabilities/eink.refresh/invoke
Authorization: Bearer nx_...
Content-Type: application/json
Idempotency-Key: 9f6f...

{
  "input": {"device_id": "desk", "reason": "manual"},
  "mode": "sync",
  "timeout_ms": 30000,
  "idempotency_key": "9f6f..."
}
```

| 字段 | 说明 |
|---|---|
| `input` | 能力输入；按注册的 input schema 校验 |
| `mode` | `sync`（默认）或 `async` |
| `timeout_ms` | 可选；sync 上限 60000；async 由 job 超时管理 |
| `idempotency_key` | 可选；也可用 `Idempotency-Key` 头；v1 只透传，不做中枢去重 |

scope：`capability:call:<name>` 或 `capability:call:*`；管理员 session 可调用任意能力。

### 4.2 同步响应

```json
HTTP/1.1 200 OK
{
  "ok": true,
  "output": {"device_id":"desk","page_hash":"abc123"},
  "trace_id": "tr_01J...",
  "duration_ms": 842
}
```

- sync 最大 60 秒；请求 `timeout_ms` 超过上限按 60 秒；能力声明的 provider 超时也会参与取最小值。
- 客户端断开连接时，服务端尝试取消该次调用并记录 `cancelled`；有副作用的操作建议用 async。
- 输出按 output schema 校验；不合法返回 `invalid_output`（502），不把半成品当成功。

### 4.3 异步响应

```json
HTTP/1.1 202 Accepted
{
  "job_id": "job_01J...",
  "status": "queued",
  "trace_id": "tr_01J..."
}
```

- async 创建一个 `kind=invoke` 的 job，只有一个 step（调用目标能力）；job 持久化，可查询/取消/重试。
- 能力契约本身仍然是**同步请求/响应**；async 只是 API 层的 job 包装，provider 侧仍只收到一次同步 `invoke`，不是“异步能力”契约。
- 调用方用 `GET /api/v1/jobs/{job_id}` 轮询，或用 SSE 看 UI 刷新；v1 不提供 webhook 回调。
- job 归调用 token 所有；owner token 可读取/取消/重试；管理员可管理全部。
- async 适合超过 60 秒、需要持久记录或客户端可能断开的调用。

### 4.4 幂等

- `idempotency_key` 透传给能力提供者；中枢不做去重（v1）。
- 能力 manifest 的 `idempotent` 标记决定规则引擎是否自动重试；HTTP 调用方应自行判断是否重试有副作用的能力。
- 异步 job 重试会重新调用能力；提供者若能按 `idempotency_key` 去重，应自行实现。

### 4.5 错误映射

| 内部错误码 | HTTP | 说明 |
|---|---|---|
| `capability_not_found` | 404 | 能力未注册 |
| `no_provider` | 503 | 能力已注册但无提供者 |
| `provider_unavailable` | 503 | 提供者存在但不可用（启动失败/重启中/被禁用） |
| `invalid_input` | 422 | 输入不符合 schema |
| `invalid_output` | 502 | 提供者输出不符合 schema |
| `timeout` | 504 | 超过 deadline |
| `cancelled` | 409 | 被调用方/超时取消 |
| `provider_error` | 502 | 提供者返回错误 |
| `depth_exceeded` / `cycle_detected` | 400 | 调用链问题 |
| `capability_conflict` / `schema_mismatch` | 409 | 模块启用/注册冲突（管理 API） |
| `storage_full` | 503 | 磁盘/数据库达到上限 |
| `rate_limited` | 429 | 超过速率/队列上限，带 `Retry-After` |
| 鉴权失败 | 401 | 缺少/无效凭证 |
| scope 不足 | 403 | 有效凭证但无权限 |

错误响应必须使用 1.2 的信封，并带 `trace_id`。

## 5. SSE 事件流

`GET /api/v1/stream?topics=jobs,events,modules,capabilities`，仅管理员会话（EventSource 不能自定义 Authorization 头；cookie 可用）。

响应 `text/event-stream`：

```text
event: job.updated
id: 12345
data: {"job_id":"job_...","status":"running","rule_id":"morning-eink"}

event: event.received
id: 12346
data: {"event_id":"evt_...","seq":6789,"source":"eink-gw","type":"eink.status.changed"}

: ping
```

- 事件名：`module.updated`、`capability.updated`、`rule.updated`、`job.updated`、`event.received`、`state.updated`、`system.alert`。
- `id` 是 SSE 序号，不是业务 seq；v1 忽略 `Last-Event-ID`，不支持断线重放。
- 心跳注释每 15 秒；建议客户端 `retry: 3000`。
- 连接上限 5（单管理员）；断开后 UI 重新拉取快照。
- SSE 只是 UI 刷新通道，不是模块事件订阅；模块没有 `subscribe`（ADR-010）。

## 6. 速率、大小与并发

| 项 | 默认 | 说明 |
|---|---|---|
| 请求体 | 1 MiB | JSON；超出 413 |
| 能力 sync 超时 | 60s | 上限 |
| 普通 API 并发 | 100 | 全局 |
| 登录 | 5 次/分钟/IP | 失败也计数 |
| token 鉴权失败 | 20 次/分钟/IP | 超出 429 |
| 能力调用 | 60 次/分钟/token | 超出 429 |
| ingress | 60 事件/分钟/source | 超出 429 |
| SSE 连接 | 5 | 超出 429 |
| 事件队列 | 10000 | 满时 ingress 429 |
| 响应输出 | 能力结果 ≤ 1 MiB | 大对象走引用 |

- 429 响应带 `Retry-After`（秒）。
- 所有限制可在设置中调整；硬上限由实现固定，不允许无限放大。
- 日志、trace、错误详情不记录 secrets/token 明文。

## 7. OpenAPI 与版本

- `/api/v1/openapi.json` 由 FastAPI 生成，管理员会话可访问；`/api/v1/docs` 为可选 Swagger UI。
- v1 内只做加法兼容：新增字段、端点、错误码；已有字段语义不变。
- 破坏性变更开 `/api/v2`；v1 至少保留一个发布周期，通过 `Deprecation`/`Sunset` 响应头提示。
- 能力契约独立于 API 版本：能力名就是契约，schema 冻结（ADR-006）。
- 错误码是 API 契约的一部分，新增错误码不视为破坏性变更。

## 8. 安全注意

- **同源**：默认不启用 CORS；如需跨域，显式配置 allowlist，不允许 `*` 携带凭证。
- **TLS**：由反向代理终止；代理设置 `X-Forwarded-Proto`；HTTPS 下 cookie 加 `Secure`；代理层开 HSTS。
- **CSRF**：所有 session 的 POST/PUT/DELETE 必须带 `X-CSRF-Token` 或表单 `csrf_token`，并与签名 session 中的 CSRF 值常量时间比较；bearer 请求不需要 CSRF。`nx_csrf` cookie 只供页面读取，不单独构成认证。
- **会话**：`nx_session` 是签名 cookie，不在服务端保存 session id；登出清除 cookie；修改密码递增 `session_epoch` 使所有旧 cookie 失效；签名密钥从 `secret.key` 派生。
- **token**：只存哈希；只显示一次；不在 URL/日志/错误中回显；支持过期和撤销。
- **管理 API**：只接受管理员会话；token 永远没有 `admin:*`；模块不持有 HTTP token。
- **输入**：所有路径参数、JSON body、YAML 规则做格式/大小校验；拒绝未知字段（规则/manifest）或忽略未知字段（API 输入按各端点 schema）。
- **输出**：错误消息不泄露内部路径/密钥；设置和模块配置中的 secrets 只返回名称/是否已设置，不返回值。
- **审计**：登录成功/失败、token 创建/撤销、模块启停、规则保存/运行、设置修改、状态清理写入日志/审计；记录主体、IP、trace_id。
- **安全头**：CSP、`X-Content-Type-Options: nosniff`、`Referrer-Policy: same-origin`、`X-Frame-Options: DENY`；HSTS 由反代负责。
- **数据库**：API 不直接暴露 SQLite；所有访问经 repository；不返回 DB 错误原文。

## 9. curl 示例

### 9.1 登录

```bash
curl -c cookies.txt -X POST http://localhost:8080/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"password":"your-admin-password"}'
```

响应：

```json
{"ok":true,"csrf_token":"...","expires_at":"2026-12-07T12:00:00Z"}
```

### 9.2 创建 token

```bash
CSRF="..."
curl -b cookies.txt -X POST http://localhost:8080/api/v1/tokens \
  -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' \
  -d '{
    "name":"eink-gateway",
    "scopes":["capability:call:eink.refresh","event:ingress:eink-gw"],
    "expires_at":"2027-01-01T00:00:00Z"
  }'
```

响应中的 `token` 只出现一次，请立即保存。

### 9.3 同步调用能力

```bash
curl -X POST http://localhost:8080/api/v1/capabilities/eink.refresh/invoke \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{"input":{"device_id":"desk"},"mode":"sync"}'
```

### 9.4 异步调用并轮询

```bash
curl -X POST http://localhost:8080/api/v1/capabilities/eink.refresh/invoke \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{"input":{"device_id":"desk"},"mode":"async"}'
# => {"job_id":"job_...","status":"queued","trace_id":"tr_..."}

curl -H 'Authorization: Bearer nx_...' \
  http://localhost:8080/api/v1/jobs/job_...
```

### 9.5 写入事件

```bash
curl -X POST http://localhost:8080/api/v1/ingress/eink-gw \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{
    "type":"eink.status.changed",
    "occurred_at":"2026-11-30T20:00:00+08:00",
    "payload":{"device_id":"desk","page_hash":"abc123","refresh_status":"success"}
  }'
```

### 9.6 手动触发规则

```bash
curl -X POST http://localhost:8080/api/v1/rules/manual-eink-refresh/run \
  -H 'Authorization: Bearer nx_...' \
  -H 'Content-Type: application/json' \
  -d '{"input":{"device_id":"desk"}}'
```

## 10. v1 非目标与未来

v1 不做：

- 多用户、RBAC、OIDC/LDAP、第三方登录。
- 对外公开的 OpenAPI 发现端点（管理员可访问）。
- 外部 token 的事件读取、状态读取、SSE 订阅。
- 能力调用的 webhook 回调、批量调用、GraphQL。
- API 级幂等去重（只透传 `idempotency_key`）。
- 多实例 API/共享 session。

未来可以考虑：

- 只读/运维 token 与更细 scope。
- 事件/状态只读 token。
- webhook 回调与批量调用。
- OpenAPI 生成客户端 SDK。
- 多用户与审计增强。
