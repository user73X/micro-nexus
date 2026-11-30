# 13. 部署

> 状态：设计基线 v1.0（2026-11-30）
>
> 相关文档：[README](../README.md) · [02 系统架构](02-architecture.md) · [03 模块契约](03-module-contract.md) · [04 运行协议](04-runtime-protocol.md) · [08 API 与鉴权](08-api-and-auth.md) · [10 存储设计](10-storage.md) · [11 安全模型](11-security.md) · [12 可观测性](12-observability.md) · [14 测试策略](14-testing.md) · [16 设计决策](16-decisions.md)

## 1. 目标环境

| 项 | v1 设计基线 |
|---|---|
| 操作系统 | Linux x86_64（NAS、家用服务器、VPS 均可） |
| 运行方式 | Docker 单容器，中枢与模块同容器 |
| 模块目录 | 宿主机 `./modules` 挂载到 `/app/modules`，每个模块一个子目录 |
| 数据目录 | `/data`（SQLite、`secret.key`、模块数据、备份） |
| 对外端口 | 一个 HTTP 端口，默认 `8080` |
| 反向代理 | Caddy / Nginx / Tailscale，负责 TLS 与访问控制 |
| 资源预算 | 默认 1 GiB 内存、2 CPU；全局子进程上限 4 |

不支持：Windows 容器、多容器编排、Kubernetes、多中枢/分布式部署。Windows 只作为开发环境，建议用 Docker Desktop 或 WSL2 跑 Linux 容器。

## 2. 镜像与目录布局

镜像基于 `python:3.12-slim`，包含 `uv`、`tini` 和中枢代码；模块不打进镜像，由挂载目录提供。

```text
/app
├── nexus/                 # 中枢代码（镜像内）
├── modules/               # 模块目录（宿主机挂载，只读）
│   └── workday-a/
│       ├── module.yaml
│       ├── schemas/
│       └── .venv/         # Linux 下构建
└── ...

/data                      # 持久卷
├── nexus.db               # SQLite（WAL）
├── secret.key             # Fernet key，0600
├── config.yaml            # 可选配置
├── backups/               # 每日备份
├── modules/               # 模块私有 data_dir
│   └── workday-a/
└── tmp/                   # 临时文件，0600，清理
```

- 镜像工作目录 `/app`；模块根目录 `/app/modules`，数据目录 `/data`。
- 容器入口使用 `tini` 作为 PID 1，负责信号转发和僵尸回收。
- 默认以 root 运行以便挂载卷；也可以切换到非 root（见 2.1），但要先处理好 `/data` 和模块目录的 UID/GID。
- 模块目录只读挂载；模块持久化只写 `/data/modules/<module_id>/`。

### 2.1 非 root（可选）

```dockerfile
# 镜像内示意
RUN useradd -r -u 10001 -g nexus nexus \
 && mkdir -p /data && chown -R nexus:nexus /data
USER nexus
```

使用非 root 时：

- 宿主机 `./modules` 对 UID 10001 可读、可执行；
- `nexus-data` 卷的属主为 10001；
- 若要在宿主机上构建模块 `.venv`，构建用户与运行用户不要求一致，但文件权限必须可读/可执行；
- 备份目录、`secret.key` 的 `0600` 归属该用户。

## 3. docker-compose 示例

```yaml
services:
  nexus:
    image: ghcr.io/your-org/micro-nexus:1.0.0
    container_name: micro-nexus
    restart: unless-stopped
    init: true
    ports:
      - "8080:8080"
    environment:
      TZ: Asia/Shanghai
      NEXUS_ADMIN_PASSWORD: "${NEXUS_ADMIN_PASSWORD}"
      NEXUS_TIMEZONE: Asia/Shanghai
      NEXUS_LOG_LEVEL: INFO
      # 仅内网 HTTP 时为 false；放在 TLS 反代后面时改为 true
      NEXUS_COOKIE_SECURE: "false"
    volumes:
      - ./modules:/app/modules:ro
      - nexus-data:/data
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 30s
    mem_limit: 1g
    cpus: 2.0

volumes:
  nexus-data:
```

说明：

- `./modules` 设为 `:ro`。如果需要在容器内执行 `uv sync` 构建模块 `.venv`，可临时改为读写，构建完再改回只读；更推荐在宿主机/WSL 的 Linux 环境里构建。
- `nexus-data` 必须落在本地磁盘，不要用 SMB/NFS。
- `NEXUS_ADMIN_PASSWORD` 建议放在 `.env` 或 Docker secret，不要提交到仓库。
- `NEXUS_COOKIE_SECURE` 必须与访问协议一致；HTTPS 下为 `true`，纯内网 HTTP 下为 `false`，否则登录 cookie 不会被浏览器发送。
- 如果镜像已内置 `tini`，`init: true` 是双保险；两者保留一个即可，但不要去掉 PID 1 的信号处理。

## 4. 配置

### 4.1 优先级

```text
内置默认值  <  /data/config.yaml  <  环境变量 NEXUS_*
```

- 配置文件路径可由 `NEXUS_CONFIG` 覆盖，默认 `/data/config.yaml`；文件不存在时使用默认值。
- 环境变量优先级最高，适合 Docker Compose 覆盖少量部署参数。
- 配置在启动时读取；修改后重启容器生效（v1 不做热加载）。

### 4.2 关键配置项

| 配置（config.yaml） | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `server.host` | `NEXUS_HOST` | `0.0.0.0` | 监听地址 |
| `server.port` | `NEXUS_PORT` | `8080` | HTTP 端口 |
| `data_dir` | `NEXUS_DATA_DIR` | `/data` | 数据目录 |
| `modules_dir` | `NEXUS_MODULES_DIR` | `/app/modules` | 模块根目录 |
| `timezone` | `NEXUS_TIMEZONE` | `Asia/Shanghai` | 调度/展示时区 |
| `database.url` | `NEXUS_DATABASE_URL` | `sqlite:////data/nexus.db` | SQLite 路径 |
| `secret_key_path` | `NEXUS_SECRET_KEY_PATH` | `/data/secret.key` | Fernet key |
| `auth.session_ttl_hours` | `NEXUS_SESSION_TTL_HOURS` | `12` | 会话空闲过期（小时） |
| `auth.session_absolute_days` | `NEXUS_SESSION_ABSOLUTE_DAYS` | `7` | 会话绝对过期（天） |
| `auth.login_rate_limit` | `NEXUS_LOGIN_RATE_LIMIT` | `5/1m` | 登录失败限速 |
| `auth.require_password_change` | `NEXUS_REQUIRE_PASSWORD_CHANGE` | `true` | 首次登录必须改密 |
| `limits.max_child_processes` | `NEXUS_MAX_CHILD_PROCESSES` | `4` | 全局子进程上限 |
| `limits.startup_timeout_ms` | `NEXUS_STARTUP_TIMEOUT_MS` | `10000` | 模块启动超时 |
| `limits.call_timeout_ms` | `NEXUS_CALL_TIMEOUT_MS` | `30000` | 默认调用超时 |
| `limits.idle_timeout_ms` | `NEXUS_IDLE_TIMEOUT_MS` | `60000` | on_demand 空闲退出 |
| `limits.log_lines_per_minute` | `NEXUS_LOG_RATE_LIMIT` | `1000` | 模块日志限流 |
| `retention.logs_days` | `NEXUS_LOG_RETENTION_DAYS` | `7` | 日志保留 |
| `logs.level` | `NEXUS_LOG_LEVEL` | `INFO` | stdout 日志级别 |
| `logs.db_level` | `NEXUS_LOG_DB_LEVEL` | `INFO` | 落库供 UI 查询的最低级别 |
| `retention.capability_calls_days` | `NEXUS_CALL_AUDIT_RETENTION_DAYS` | `14` | 调用审计保留 |
| `retention.events_days` | `NEXUS_EVENT_RETENTION_DAYS` | `30` | 事件保留 |
| `retention.jobs_days` | `NEXUS_JOB_RETENTION_DAYS` | `30` | 任务保留 |
| `retention.audit_days` | `NEXUS_AUDIT_RETENTION_DAYS` | `180` | 安全审计保留 |
| `backup.enabled` | `NEXUS_BACKUP_ENABLED` | `true` | 每日备份 |
| `backup.hour` | `NEXUS_BACKUP_HOUR` | `3` | 本地时间 03:00 |
| `backup.keep` | `NEXUS_BACKUP_KEEP` | `7` | 保留份数 |
| `metrics.enabled` | `NEXUS_METRICS_ENABLED` | `false` | Prometheus 指标 |
| `monitoring.disk_low_percent` | `NEXUS_DISK_LOW_PERCENT` | `10` | 磁盘告警阈值 |
| `monitoring.slow_job_ms` | `NEXUS_SLOW_JOB_MS` | `30000` | UI 慢任务阈值 |
| `security.cookie_secure` | `NEXUS_COOKIE_SECURE` | `false` | TLS 下设 true |

配置文件示例：

```yaml
server:
  host: 0.0.0.0
  port: 8080

data_dir: /data
modules_dir: /app/modules
timezone: Asia/Shanghai

auth:
  session_ttl_hours: 12
  session_absolute_days: 7
  login_rate_limit: 5/1m
  require_password_change: true

limits:
  max_child_processes: 4
  startup_timeout_ms: 10000
  call_timeout_ms: 30000
  idle_timeout_ms: 60000
  log_lines_per_minute: 1000

retention:
  logs_days: 7
  capability_calls_days: 14
  events_days: 30
  jobs_days: 30
  audit_days: 180

logs:
  level: INFO
  db_level: INFO

backup:
  enabled: true
  hour: 3
  keep: 7

metrics:
  enabled: false

monitoring:
  disk_low_percent: 10
  slow_job_ms: 30000
```

## 5. 首次启动

1. 确认 `/data` 可写、`./modules` 可读；使用非 root 时先修好 UID/GID。
2. 生成 `/data/secret.key`（不存在时）：32 字节 urlsafe Fernet key，`0600`。
3. 执行数据库迁移（幂等），建表并写入默认设置。
4. 创建管理员：必须提供 `NEXUS_ADMIN_PASSWORD`（兼容 [08 API 与鉴权](08-api-and-auth.md) 中的 `NX_ADMIN_PASSWORD` 别名）；缺失或为空时启动失败，不生成默认口令。首次登录后强制改密。
5. 扫描 `modules/`：解析 manifest，登记模块元数据；**新模块默认 `disabled`**，不注册能力。
6. 启动调度器、事件总线和 HTTP 服务；`/readyz` 通过。
7. 登录管理台 → 修改密码 → 在设置页确认时区/保留策略 → 启用模块 → 配置 secret → 创建 API token。

首次启动后建议立即：

- 备份一次 `/data`；
- 确认 `secret.key` 和 `/data` 权限；
- 从内网访问并确认反代/TLS 正常；
- 把 `NEXUS_ADMIN_PASSWORD` 从 compose 文件移除，后续靠数据库中的密码哈希。

## 6. 模块环境

### 6.1 目录与运行时

```text
modules/workday-a/
├── module.yaml
├── schemas/
│   ├── is_workday.input.json
│   └── is_workday.output.json
├── workday_a/
│   └── __main__.py
└── .venv/                 # Linux 下构建，含 Python 解释器
```

- 推荐 `runtime.type: python`：中枢解析 `modules/<id>/.venv/bin/python`，以 `-m <entry>` 启动。
- 其他语言用 `runtime.type: exec`，`command` 为 argv 数组，路径相对模块目录。
- **中枢不创建/安装 venv**；模块作者负责依赖。这样内核不碰模块生态，也不会因某个模块的依赖升级污染其他模块。
- 模块目录只读；需要持久化时写内核注入的 `data_dir`（`/data/modules/<id>/`）。

### 6.2 Windows 开发注意事项

- 在 Windows 上创建的 `.venv` 不能直接挂进 Linux 容器（解释器路径和二进制不兼容）。
- 推荐本机用 Docker Compose 或 WSL2 开发；模块 `.venv` 在 Linux 环境构建。
- 如果必须 Windows 原生开发，只用于编辑代码；运行/集成测试放在 Linux 容器。
- `.venv` 不要提交到 git；用 `uv.lock`/`requirements.txt` 重建。

### 6.3 安装/更新模块

1. 把模块目录放到 `./modules/<module_id>/`（或更新已有目录）。
2. 在 Linux 环境构建 `.venv`（或在临时 rw 容器内构建）。
3. 在管理台点“重新扫描”；新模块默认 disabled。
4. 启用模块；若能力 schema 与已有定义不一致，会 `schema_mismatch`；若已被占用，会 `capability_conflict`。
5. manifest 变化不热加载：已启用模块会标记 `restart_required`，需禁用/启用。

## 7. 升级与迁移

### 7.1 中枢升级

```text
备份 /data 与模块目录
  → 拉取新镜像（固定 tag，不用 latest）
  → 停止旧容器
  → 启动新容器（自动执行迁移）
  → 等 /readyz 通过
  → 登录/抽查模块、能力、规则、任务
  → 失败则回滚镜像 + 恢复数据库备份
```

- 迁移脚本必须幂等、向前兼容；迁移前自动备份数据库（至少保留最近一份）。
- 大版本升级前阅读 release notes；不要跳过多个大版本。
- 模块目录与 `/data` 独立于镜像，升级中枢不要求重装模块，但需验证协议版本兼容。

### 7.2 模块升级

- 替换模块目录 → 提升 `version` → 重新扫描 → 禁用/启用。
- 能力 schema 冻结：任何字段变化都注册新能力名；旧能力名保留到调用方迁移完成。
- 不热切换：同名能力已有提供者时，新模块启用失败；先停旧再启新。

## 8. 备份与恢复

### 8.1 每日备份

- 内置备份任务默认每天 03:00（`backup.hour`）执行：
  - `VACUUM INTO '/data/backups/nexus-YYYYMMDD-HHMMSS.db'`（SQLite 一致性快照）；
  - 复制 `/data/secret.key`、`/data/config.yaml` 到同一备份目录；
  - 生成 `manifest.json`（版本、时间、文件列表、SHA-256）。
- 保留最近 7 份（`backup.keep`）；备份目录 `0700`，文件 `0600`。
- 备份包含数据库密文和密钥，敏感级别等同明文；异地备份必须再加密（age/GPG），解密密钥不要放在同一台 NAS。

### 8.2 完整备份

每日 DB 备份不保证模块数据目录的一致性。建议每周停容器做一次完整 `/data` 归档：

```bash
docker compose stop nexus
tar -C / -czf /backup/nexus-full-$(date +%F).tar.gz data app/modules
docker compose start nexus
```

（模块目录通常已在 git/独立备份中，可按需排除。）

### 8.3 恢复

1. 停止容器。
2. 恢复 `/data/nexus.db`、`secret.key`、`config.yaml`、模块数据目录；确认权限 `0600/0700`。
3. 恢复匹配版本的模块目录（能力 schema 必须与数据库中的定义一致）。
4. 启动容器，等待迁移和 `/readyz`。
5. 登录检查模块/能力/规则；必要时撤销并重建 API token。
6. 若怀疑备份泄露，恢复后撤销/重建 API token、轮换模块 secret；若密钥文件也泄露，按灾难恢复生成新的 `secret.key` 并重新录入所有 secret。

## 9. 网络与 TLS

- 只暴露 `8080`；不要把 `8080` 直接映射到公网。
- 推荐用 Caddy 自动 HTTPS：

```caddyfile
nexus.example.com {
    encode gzip
    reverse_proxy 127.0.0.1:8080
}
```

- 或用 Nginx：

```nginx
server {
    listen 443 ssl;
    server_name nexus.example.com;
    # ssl_certificate / ssl_certificate_key ...
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

- 纯内网可用 Tailscale/WireGuard；不要把“内网”当成“无认证”。
- TLS 下设置 `NEXUS_COOKIE_SECURE=true`；HTTP 下保持 `false`。
- 指标端点（`/api/v1/metrics`，可配 `/metrics` 别名）若启用，反代层限制访问；不要和主站一起公开。

## 10. 资源、存储与日志

- 容器默认 1 GiB 内存、2 CPU；可按模块数量调整。模块 venv 每个约几十到几百 MiB。
- 全局子进程上限 4；单模块并发 1；不要为了省内存把上限调到 1，否则一次规则链会排队到超时。
- SQLite 必须放本地卷；WAL 模式；不要把数据库放 SMB/NFS，否则锁和崩溃恢复不可靠。
- 磁盘低于 10% 触发 `disk.low` 告警；日志/事件/调用审计保留策略见 [12-observability.md](12-observability.md)。
- Docker 日志轮转：

```yaml
logging:
  driver: json-file
  options:
    max-size: "10m"
    max-file: "5"
```

- 应用日志同时落 SQLite `logs` 表供 UI 查询；stdout 由 Docker 轮转。

## 11. NAS 注意事项

- 使用本地 SSD/HDD 卷，不要用 SMB/NFS 挂载 `/data`。
- 确认 NAS 的 Docker 支持 `healthcheck`、`mem_limit`、`cpus`；老版本可能忽略部分字段。
- 设置容器 `TZ` 和 `NEXUS_TIMEZONE` 为同一 IANA 时区（如 `Asia/Shanghai`）。
- 非 root 运行时，NAS 的共享目录权限经常是 1000:1000；先 `chown` 再启动。
- 建议给 NAS 配 UPS；SQLite 在突然断电下虽然 WAL 可恢复，但仍应避免频繁硬断电。
- x86_64 是基线；ARM NAS 未验证，不建议作为 v1 生产环境。

## 12. 开发环境

```bash
# 本机（Linux 容器）
docker compose up --build

# 跑测试（见 14-testing.md）
uv run pytest
```

- Windows 原生差异：进程组、信号、`taskkill`、venv 路径与 Linux 不同；不要用 Windows 原生环境验证超时/杀进程/ resident 行为。
- 推荐 Windows 上用 Docker Desktop 或 WSL2，代码挂载进 Linux 容器；CI 也在 Linux 跑集成测试。
- 修改依赖后重建镜像；修改模块代码后重建模块 `.venv` 并重启模块。
- 本地开发不要把真实 token/secret 写入 `.env` 提交；用测试 fixture。

## 13. 卸载与清理

```bash
docker compose down            # 停止并删除容器，保留 /data 与 modules
docker compose down -v         # 同时删除 nexus-data 卷（不可恢复）
```

- 卸载前导出备份；撤销所有 API token；删除模块目录前确认不再需要其数据。
- 删除 `nexus-data` 会丢失数据库、密钥、模块数据和备份；先确认已异地保存。
- 如果只是迁移机器：复制 `/data` 和 `modules/`，保持相同 UID/GID 与路径，启动后检查 `/readyz`。

## 14. 部署验收清单

- [ ] `docker compose config` 通过，镜像 tag 固定。
- [ ] `./modules` 只读挂载，`/data` 为本地卷。
- [ ] `secret.key` 为 `0600`，`/data` 为 `0700`。
- [ ] 首次登录已改密，`NEXUS_ADMIN_PASSWORD` 已从 compose 移除。
- [ ] 反代 TLS 正常，`NEXUS_COOKIE_SECURE` 与协议一致。
- [ ] `/healthz`、`/readyz` 正常，Docker healthcheck 为 healthy。
- [ ] 模块扫描到且默认 disabled；启用一个 mock/真实模块并通过能力测试。
- [ ] 创建最小 scope API token，验证可调用、不可管理。
- [ ] 每日备份已生成，`/data/backups` 权限正确，异地备份已加密。
- [ ] Docker 日志轮转生效，磁盘剩余充足。

## 15. 相关决策

- ADR-002 同容器子进程：[16-decisions.md](16-decisions.md)
- ADR-012 manifest YAML + JSON Schema：[16-decisions.md](16-decisions.md)
- ADR-019 Docker 单容器：[16-decisions.md](16-decisions.md)
- ADR-020 技术栈：[16-decisions.md](16-decisions.md)
- ADR-022 模块默认禁用：[16-decisions.md](16-decisions.md)
