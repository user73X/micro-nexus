# 11. 安全模型

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [12 可观测性](12-observability.md) · [13 部署](13-deployment.md) · [16 设计决策](16-decisions.md)

## 1. 范围与信任边界

micro-nexus v1 是**单管理员、单容器、同用户**的自用系统。它的安全模型按“受信任的私有部署”设计，不按“托管多租户平台”设计。

```text
LAN / Tailscale
      │  HTTPS（Caddy / Nginx / Tailscale）
      ▼
┌─────────────────────────────────────────────────────┐
│ Docker 容器（内核与所有模块同一 UID）                │
│                                                     │
│  ┌──────────────────┐   stdio JSON Lines   ┌─────┐  │
│  │ Kernel + Web UI  │◀────────────────────▶│ 模块 │  │
│  │ API / Auth / SSE │                      └─────┘  │
│  └────────┬─────────┘                         ...   │
│           │                                         │
│  /data：SQLite · secret.key · 模块数据 · 备份        │
└─────────────────────────────────────────────────────┘
```

三条边界必须先说清楚：

1. **模块是可信代码**。模块由管理员自行编写或审核后放入 `modules/`，v1 不运行不可信的第三方模块。
2. **子进程是故障隔离，不是安全沙箱**。模块与内核同用户、同容器，能读写 `/data`、能访问网络；进程边界只防止崩溃、死循环、内存泄漏直接影响内核。
3. **网络默认只在内网**。v1 不提供“公网裸奔”加固，必须通过反向代理或 Tailscale 暴露，并启用 TLS。

安全目标：保护管理员账户、API token、模块密钥、数据库与备份；让破坏性操作可审计；限制常见 Web 与路径攻击。非目标：多用户/RBAC、第三方模块沙箱、多租户隔离、公网 DDoS 防护。

## 2. 威胁模型

| 威胁 | 场景 | 影响 | v1 缓解 |
|---|---|---|---|
| 管理员误操作 | 误删规则、误禁模块、误建宽 scope token、误替换 provider | 服务中断、权限过大 | 破坏性操作二次确认；审计；替换走“停旧→启新”；token 默认最小 scope；备份 |
| 模块 bug | 死循环、内存泄漏、崩溃、输出不合法、启动失败 | 单模块不可用，严重时拖垮容器 | 启动/调用/空闲超时；杀进程树；全局子进程上限 4；日志限流；resident 退避与自动禁用 |
| API token 泄露 | token 被写入脚本、日志、仓库 | 未授权调用能力/写事件 | `nx_` token 只显示一次；SHA-256 哈希存储；按能力/来源精确 scope；过期/撤销；审计 |
| Web 暴露 | 端口直接映射公网、弱密码、暴力破解 | 管理台被接管 | 默认内网；TLS 反代；Argon2id；登录限速；强密码；不暴露指标端点 |
| 路径穿越 | manifest 的 schema/venv 路径含 `..`，或符号链接指向模块目录外 | 读取任意文件 | 模块根目录 `realpath` 约束；只允许模块目录内路径；拒绝符号链接逃逸 |
| 日志泄密 | 模块把 token、密码、secret 打进 stderr | 凭据进入日志/备份 | 密钥不通过 env/argv；日志脱敏；已知 secret 值 best-effort 擦除；日志仅管理员可读 |
| 备份泄露 | `/data` 备份含数据库密文和 `secret.key` | 等价于明文凭据泄露 | 备份目录 0700/0600；异地备份必须再加密；备份访问审计；泄露后撤销 token、轮换模块 secret、按灾难恢复重建密钥 |
| 依赖漏洞 | Python 包、基础镜像存在已知漏洞 | 容器被利用 | 锁定依赖（uv lock）；固定基础镜像；定期重建；v1 不运行第三方模块 |
| CSRF / XSS | 管理员浏览器被诱导提交操作，或页面注入脚本 | 以管理员身份操作 | 会话 cookie + CSRF token；CSP；模板转义；SameSite |
| 密钥文件泄露 | `/data/secret.key` 被同容器进程或宿主机用户读取 | 所有模块 secret 可解密 | 文件 0600、目录 0700；宿主卷权限；备份加密；最小化同容器进程 |

## 3. 密钥与敏感配置

### 3.1 存储与注入

- manifest 的 `secrets` **只写名字**，不写值；值由管理员在 UI/API 写入。
- secret 值用 **Fernet** 加密后存 SQLite；密钥文件 `/data/secret.key`，权限 `0600`，`/data` 目录 `0700`。
- 模块启动时，内核只解密该模块 manifest 中声明的 secret，通过 `init` 消息的 `params.secrets` 注入。
- **不走环境变量、不走 argv**：环境变量和命令行在 `/proc`、`docker inspect`、崩溃转储中更容易泄露。
- `init` 消息不写日志、不进入任务历史、不进入审计详情；模块 SDK 必须保证不把 `secrets` 原样打印。
- 模块内部日志若出现已注册 secret 的值，内核做 best-effort 脱敏；这不是强保证，模块作者仍需避免打印敏感值。

### 3.2 缺失、轮换与删除

- `required: true` 的 secret 缺失时，模块启用/启动失败，错误码 `secret_missing`；可选 secret 缺失时从注入对象中省略。
- secret 值轮换：停模块 → 更新 secret → 重启模块。内核不向运行中的模块热推送新 secret。
- v1 **不做 Fernet 主密钥轮换**（与 [10 存储设计](10-storage.md) 一致）。若 `secret.key` 怀疑泄露：停止中枢、生成新的密钥文件，并重新录入所有模块 secret（旧密文不可再解密）；这是灾难恢复，不是常规轮换。后续版本再支持“重新加密全部 secret”的在线轮换。
- 删除 secret：先确认没有模块声明引用，否则阻止或要求先禁用相关模块；删除动作写审计。
- `secret.key` 丢失时密文不可恢复；只能重置 secret 并重启模块。因此密钥文件必须和数据库一起备份，但备份必须按最高敏感级别保护。

## 4. 认证

### 4.1 管理员账户

- v1 只有一个管理员账户，没有注册、邀请、多用户或 RBAC。
- 密码使用 **Argon2id** 哈希存储（`argon2-cffi`），参数按部署机器调整，默认内存 64 MiB、时间成本 3、并行度 4。
- 首次启动必须由部署提供 `NEXUS_ADMIN_PASSWORD`（兼容 `NX_ADMIN_PASSWORD` 别名）；没有默认密码，缺失时启动失败并记录明确错误，不生成随机默认口令。首次登录后必须改密；密码最短 12 字符。
- 登录失败按 IP 限速（默认 5 次/分钟），失败写审计；成功登录也写审计。

### 4.2 会话与 CSRF

- 登录成功后签发签名 session cookie，名称 `nx_session`，`HttpOnly`、`SameSite=Lax`、`Path=/`；TLS 下加 `Secure`。
- 另设非 HttpOnly 的 `nx_csrf` cookie 供页面读取，并同时在登录响应返回 `csrf_token`。
- 签名密钥从 `/data/secret.key` 通过 HKDF-SHA256 派生（`info="nexus-session-v1"`）。v1 不做加密密钥轮换；密钥重建会使现有会话失效，属于可接受的恢复操作。
- 会话有效期：空闲 12 小时、绝对 7 天；退出登录立即清除。
- 所有使用 cookie 的写操作必须带 CSRF token：token 存在 session 中，页面通过隐藏字段/`X-CSRF-Token` 提交，服务端用 `hmac.compare_digest` 比较。
- API token（Bearer）不使用 cookie，因此不适用 CSRF；仍要求 `Content-Type: application/json`，并默认关闭跨域 CORS。
- 管理页面设置 `Cache-Control: no-store`，避免浏览器缓存敏感页面。

### 4.3 API token

- 格式：`nx_` + 32 字节随机值的 base64url 编码；只在创建时显示一次，之后不可取回。
- 存储：数据库只存 SHA-256 哈希、`token_prefix`（用于识别）和 `last4`；不存明文。
- 创建时必须设置 `expires_at`；建议 90 天，硬上限 365 天。到期自动失效；支持立即撤销。
- 记录 `last_used_at`、创建时间、撤销时间；创建和撤销都写审计。
- Bearer token 只放 `Authorization` 头，禁止放在 URL query、cookie 或日志里。

scope 列表（v1，与 [08 API 与鉴权](08-api-and-auth.md) 一致）：

| scope | 允许的操作 | 说明 |
|---|---|---|
| `capability:call:<name>` | 调用指定能力（精确匹配） | 最小权限的首选 |
| `capability:call:*` | 调用任意已注册能力 | 宽权限，按需使用 |
| `event:ingress:<source>` | 向指定 ingress source 写事件 | 一个 token 绑定一个 source；默认 60 事件/分钟 |
| `rules:run:<rule_id>` | 手动触发指定规则 | 精确匹配 |

- 能力目录/状态查询对任何已认证主体开放（session 或任意有效 token），不需要额外 scope；token 视图不包含 provider 身份。
- async 能力调用产生的 job 归调用 token 所有；owner token 可读/取消/重试自己的 job，不需要额外 scope。
- token 不能读事件列表、模块状态、规则、设置或管理端点；这些是管理员 session-only API。
- ingress token 的 scope 必须带上具体 source（如 `event:ingress:eink-gw`），请求路径的 `{source}` 必须完全匹配；不能用一个 token 跨多个 source 写入。
- 事件列表/详情默认只对管理员 session 开放；v1 不提供外部 token 的事件读 scope，避免把内部事件数据当成通用数据接口（事件读取见 07/08）。
- **API token 不能访问管理 API**。模块启停、token 管理、规则修改、secret 管理只接受管理员 session。
- 没有“admin scope” token；如果脚本需要管理操作，应由管理员在 UI 执行，或后续版本再设计受限管理 token。

## 5. 授权

| 调用方 | 允许范围 | 限制 |
|---|---|---|
| 管理员 session | 全部管理 API + UI + 客户端 API | 单账户；CSRF；登录限速 |
| 外部 API token | 按 scope：能力调用、ingress、规则手动触发 | 不能管理模块/token/规则/secret；不能读事件/状态 |
| 模块（stdio） | 调用任意已注册能力；读写自己的 state namespace；emit 事件 | 无细粒度 ACL；依赖可信模型 |
| 模块（manifest `consumes`） | 仅声明用途 | 不是 ACL；运行时调用图以审计为准 |
| 内核 ingress | 接收带 `event:ingress:<source>` 的 HTTP 事件 | 按 token/source 校验；默认 60 事件/分钟 |

- 模块之间“可信放行”：v1 不按模块做能力 ACL，因为所有模块都是管理员审核过的可信代码。`consumes` 只用于依赖图和禁用告警。
- state 是模块私有数据：模块只能读写自己的 namespace；管理员可通过管理 API 查看，外部 token 不授予 state 读写。
- 没有多用户角色、没有按用户隔离；不要把这个系统暴露给不受信任的多人使用。

## 6. 路径与文件安全

### 6.1 模块根目录

- 配置项 `modules_dir` 默认 `/app/modules`；扫描时对根目录做 `realpath`，每个模块必须是根目录下的**直接子目录**。
- manifest 中的 `input_schema`、`output_schema`、`config.schema`、`venv`、`cwd` 等相对路径，解析后必须仍位于该模块目录内；拒绝 `..`、绝对路径、符号链接逃逸。
- 模块目录在容器内以只读方式挂载（`:ro`）；模块需要持久化时写 `data_dir`，不写代码目录。
- 模块 `data_dir` 为 `/data/modules/<module_id>/`，创建时 `0700`；不同模块目录互不重叠。

### 6.2 上传、临时文件与日志

- v1 不提供通用文件上传；如果后续增加模块包/备份导入，文件只落到 `/data/tmp/`，`0600`，文件名使用生成的 UUID，不使用用户原始文件名，任务结束删除。
- 日志不写入模块代码目录；应用日志走 stdout，结构化日志写入数据库 `logs` 表；Docker 负责 stdout 轮转。
- 备份写到 `/data/backups/`，目录 `0700`，文件 `0600`；备份文件名只含日期时间，不含用户输入。
- 任何路径拼接都先 `resolve` 再做前缀检查，不能只靠字符串 `startswith`（避免 `/data/modules/a` 匹配 `/data/modules/ab`）。

### 6.3 符号链接

- 模块目录内的符号链接若指向模块目录外，一律拒绝。
- `venv` 中的符号链接由 Python 虚拟环境自身创建；解析时允许其指向镜像内系统 Python，但只允许执行解释器，不允许把任意路径当作 schema/config 读取。
- 备份/恢复时不解压到模块根目录，避免通过压缩包路径穿越覆盖代码。

## 7. 进程与资源

- 所有模块调用都有超时：启动 10s、调用默认 30s（能力可覆盖）、取消宽限 2s、强杀 3s。
- 超时由内核独立的 watchdog 线程强制执行；不能依赖模块自己报告超时。
- 杀进程必须杀整棵进程树：POSIX 用进程组，Windows 用 Job Object/taskkill；父进程死亡时模块通过 stdin EOF 退出作为兜底。
- 全局子进程上限默认 4；每模块并发默认 1；超出排队，排队时间计入调用 deadline。
- 容器级 memory/CPU 限制是第一道资源边界（见 [13-deployment.md](13-deployment.md)）；cgroup/Job Object 的细粒度限制留到后续。
- 原生扩展崩溃（segfault）通常只杀死该子进程；但同一容器的内存/文件描述符耗尽会影响整个容器，因此仍需日志限流、子进程上限和容器限制。

## 8. 网络与 Web 安全

- 默认只监听内网；容器只暴露一个 HTTP 端口（8080）。不要把 8080 直接映射到公网。
- 推荐拓扑：`Caddy/Nginx（TLS） → 127.0.0.1:8080`，或 Tailscale/WireGuard 内网访问。
- 不在应用内实现 TLS；证书、HSTS、HTTP→HTTPS 跳转由反向代理负责。
- 应用层安全响应头：

| Header | 值 |
|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'` |
| `X-Frame-Options` | `DENY` |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `same-origin` |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=()` |
| `Cross-Origin-Opener-Policy` | `same-origin` |
| `Cross-Origin-Resource-Policy` | `same-origin` |

- HSTS 仅在确认全站 HTTPS 后由反向代理开启。
- CORS 默认关闭；若确需跨域，只允许显式 origin 列表，禁止 `*` 与 credentials 组合。
- 请求体默认上限 1 MiB（与协议单行上限一致）；登录、ingress、能力调用分别做限速。
- 指标端点（`/api/v1/metrics`，可配置 `/metrics` 别名）只允许内网/反代内部访问，不暴露给公网；健康端点 `/healthz`、`/readyz` 不返回敏感信息。
- 管理台与 API 使用同一端口；反向代理不要额外暴露调试端点。

## 9. 审计

审计分为两类：

1. **安全/管理审计**（`audit_log`，保留 180 天）：登录成功/失败、退出、模块启用/禁用、token 创建/撤销、规则创建/修改/删除、secret 创建/轮换/删除、配置修改、备份恢复。
2. **能力调用审计**（`capability_calls`，保留 14 天）：trace_id、caller、capability、provider、status、duration_ms、error_code。详见 [12-observability.md](12-observability.md)。

`audit_log` 建议字段：`id`、`ts`、`actor_type`（admin/token/system）、`actor_id`、`action`、`target`、`result`、`ip`、`details`（脱敏 JSON）、`trace_id`。

- 审计写入只追加，不提供删除单条记录的 UI；按保留策略清理。
- 登录失败记录 IP 和用户名，但不记录密码。
- token 只记录 `token_prefix`/`token_id`，不记录明文。
- capability 调用审计不记录完整输入输出；只记录摘要和错误码，避免敏感数据进入审计表。

## 10. 备份安全

- **完整备份**默认包含 `/data/nexus.db`（secret 密文）、`/data/secret.key`、`config.yaml` 和模块数据；每日 DB 备份只含数据库/密钥/配置，不含模块数据目录（见 [10 存储设计](10-storage.md) 7.2 与 [13 部署](13-deployment.md) 8.2）。因此备份的敏感级别等同于“数据库 + 解密密钥”。
- 备份目录 `0700`，文件 `0600`；不要把备份放进公开仓库、聊天工具或未加密网盘。
- 异地备份必须再用 `age`/GPG 等加密，解密密钥不要和备份放在同一台 NAS 上。
- 恢复操作写审计；恢复后建议撤销并重建 API token，并轮换模块 secret；若密钥文件也丢失，按灾难恢复重新录入 secret。
- 如果备份泄露：立即撤销所有 token、轮换模块 secret、停止中枢并生成新的 `secret.key` 后重新录入 secret、检查审计；不要只删备份文件。

## 11. 第三方模块（未来）

v1 的“模块可信”结论只适用于自写/审核过的模块。引入第三方模块前必须补齐：

- 每模块独立容器或强沙箱（只读文件系统、网络 allowlist、seccomp/AppArmor、资源限制）；
- manifest 签名/来源校验；
- 能力级权限模型与用户授权；
- 独立的数据目录和密钥命名空间；
- 供应链扫描与版本锁定。

这些不纳入 v1；在那之前，不要把来源不明的模块放进 `modules/`。

## 12. 安全检查清单

部署与每次升级后建议核对：

- [ ] 只在内网/Tailscale 暴露，公网入口有 TLS 反代。
- [ ] `NEXUS_ADMIN_PASSWORD` 不是默认值，首次登录已改密。
- [ ] `/data` 权限不是 world-readable；`secret.key` 为 `0600`。
- [ ] 模块目录只读挂载，模块数据目录为 `0700`。
- [ ] API token 按用途拆分，scope 最小，设置了过期时间。
- [ ] 不再使用的 token 已撤销；离职/换机后已轮换。
- [ ] 日志中没有明文 secret/token；备份已加密并异地保存。
- [ ] 模块来源可信；没有运行未审核的第三方模块。
- [ ] Docker 镜像为固定版本，升级前有备份。
- [ ] 审计表有近期登录和模块启停记录。
- [ ] 指标端点（`/api/v1/metrics` 或 `/metrics` 别名）、`/healthz`、`/readyz` 没有被公网反代直接暴露。
- [ ] 已知晓：子进程不是安全沙箱，同容器模块可读 `/data`。

## 13. 相关决策

- ADR-002 同容器子进程、ADR-019 Docker 单容器：[16-decisions.md](16-decisions.md)
- ADR-021 信任模型：[16-decisions.md](16-decisions.md)
- ADR-022 模块默认禁用、显式启用：[16-decisions.md](16-decisions.md)
- ADR-024 v1 非目标：[16-decisions.md](16-decisions.md#adr-024-v1-非目标)
