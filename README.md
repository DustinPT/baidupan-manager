# 百度网盘个人管理服务（bdm）

一套自托管的百度网盘个人管理工具，由一个 **Web 控制面** 与一个 **CLI 数据面** 组成：

- **Web 控制面**（`bdm-web`）：管理员登录、百度账号目录授权、Access Token 状态与续期、CLI 设备授权与撤销。**不提供网盘文件浏览**。
- **CLI 数据面**（`bdm-cli`）：登录、查看账号与设备、上传下载与文件管理。**文件内容直连百度网盘 API，不经过 Web 服务**，因此大文件传输不受服务端带宽影响。

> 完整需求与设计以 [需求规格说明书](百度网盘个人管理服务与%20CLI%20需求规格说明书.md) 为准；实现规格与任务清单见 [.trae/specs/build-baidupan-manager-v1/](.trae/specs/build-baidupan-manager-v1/)。

## 功能概览

- 百度账号**目录授权**：授权页携带 `show_dir=1`，由用户在百度侧选择授权目录，服务端以 `authorized_paths` 为访问边界。
- **Token 生命周期管理**：服务端加密存储 Token、按过期时间提前续期、刷新失败重试；CLI 侧 Token 失效自动刷新后重试。
- **CLI 设备授权**：Web 生成 API Key 并绑定设备，支持轮换、重命名与撤销；撤销后设备会被立即阻止继续获取新 Token，但已签发的百度 Access Token 不会因此立即失效。
- **文件操作**：`ls / tree / search / stat / mkdir / rm / mv / cp / rename`。
- **上传下载**：分片上传、秒传、断点续传、并发、冲突策略（`fail / overwrite / rename`）、下载完整性校验（大小 + MD5）。
- **本地 S3 网关**：`bdm-cli s3 serve` 可暴露本地 S3 兼容 endpoint，供 `rclone`、`aws cli`、`restic` 等客户端访问；Bucket 与 S3 凭据由 Web 控制面统一管理，文件数据仍由本机直连百度网盘。
- **安全**：凭证加密存储、密钥不下发 CLI、日志脱敏、登录与 API Key 失败限流、审计日志。
- **运维**：SQLite 与密钥在线备份/恢复、健康检查（`/healthz`）、审计日志。

## 架构与目录结构

采用 `uv` workspace 单仓多包，四个可独立发布的包：

```
apps/
  web/      bdm-web    Web 控制面（FastAPI + Jinja2 + SQLite，APScheduler 续期调度）
  cli/      bdm-cli    CLI 数据面（Typer + Rich，直连百度 API）
packages/
  core/     bdm-core   公共库（配置、错误码、加密、日志脱敏）
  baidu_sdk/ bdm-baidu 百度网盘 SDK（OAuth、文件、上传、下载、用户信息）
tests/      单元与集成测试
```

## 环境要求

- Python `3.12`
- [uv](https://docs.astral.sh/uv/)（用于依赖与虚拟环境管理）

## 运行方式（PyPI + uvx）

本项目统一通过 PyPI 分发，并使用 `uvx` 直接运行（不提供独立可执行文件或容器镜像）：

```bash
uvx bdm-web
uvx bdm-cli version
uvx bdm-cli login --server https://<your-domain> --api-key <API_KEY>
```

说明：

- `uvx bdm-web` 会从 PyPI 安装 `bdm-web` 并启动 Web 控制面。
- CLI 分发包与命令名均为 `bdm-cli`，可直接通过 `uvx bdm-cli ...` 运行。
- `bdm-core` 与 `bdm-baidu` 作为内部依赖包，会随同 `bdm-cli`、`bdm-web` 一起发布到 PyPI。

## 快速开始

以下步骤适用于**源码开发 / 本地调试**。

### 1. 安装依赖

```bash
uv sync --all-packages
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

生成并填写关键密钥（其余项见下文「配置说明」）：

```bash
# 凭证加密密钥（Fernet，44 位 base64）
uv run python -m bdm_core.crypto
```

必填/建议项：

- `BDM_BAIDU_APP_KEY`、`BDM_BAIDU_SECRET_KEY`：百度开放平台应用凭证（仅服务端持有）。
- `BDM_PUBLIC_BASE_URL`：对外可访问的地址，用于拼接 OAuth `redirect_uri`（需与百度应用配置一致）。
- `BDM_SECRET_KEY`：会话签名密钥。
- `BDM_ENCRYPTION_KEY`：Token 加密密钥。
- `BDM_INIT_ADMIN_USERNAME` / `BDM_INIT_ADMIN_PASSWORD`：**仅在数据库无管理员时生效**，创建后应清空。
- `BDM_SETUP_TOKEN`：生产环境下访问 `/setup` 的一次性初始化口令；不打算开放网页初始化时可不配置，改用 `BDM_INIT_ADMIN_*` 预置管理员。
- `BDM_TRUSTED_PROXY_IPS`：受信代理 IP 白名单，仅这些来源的 `X-Forwarded-For` / `X-Forwarded-Proto` 会被采信。
- `BDM_ALLOWED_HOSTS`：允许访问的 Host 白名单，逗号分隔；未配置时会自动放行 `BDM_PUBLIC_BASE_URL` 的主机名及本地调试常用 Host。

### 3. 启动 Web 控制面

```bash
uv run bdm-web            # 或：uv run python -m bdm_web
```

默认监听 `BDM_HOST:BDM_PORT`（模板为 `0.0.0.0:8000`）。首次访问会引导到 `/setup` 创建管理员；也可通过 `BDM_INIT_ADMIN_*` 预置。健康检查：`GET /healthz`。

### 4. 绑定百度账号

登录后在 **账号** 页面发起「绑定百度账号」，浏览器会跳转到百度授权页并**展示目录选择**；选定授权目录后回调完成绑定，服务端仅能访问 `authorized_paths` 内的目录。

### 5. 授权 CLI 设备并登录

1. 在 **设备** 页面创建 CLI 设备，获得 API Key。
2. 在命令行导入凭证：

```bash
uv run bdm-cli login --server https://<your-domain> --api-key <API_KEY>
uv run bdm-cli auth status
```

也支持通过环境变量非交互式使用：`BDM_SERVER`、`BDM_API_KEY`。

## CLI 使用

全局参数：`--json`、`--quiet/-q`、`--verbose`、`--server/-s`、`--timeout`、`--no-progress`、`--yes/-y`、`--overwrite`、`--resume`、`--parallel`。

| 命令 | 说明 |
| --- | --- |
| `bdm-cli login / logout` | 导入 / 清除本地凭证 |
| `bdm-cli auth status` | 查看登录状态、设备信息、Token 状态与授权目录 |
| `bdm-cli version` | 查看 CLI 版本 |
| `bdm-cli whoami` | 查看百度账号信息 |
| `bdm-cli quota` | 查看容量配额 |
| `bdm-cli ls [path]` | 列出目录 |
| `bdm-cli tree [path]` | 以树形展示目录 |
| `bdm-cli search <keyword>` | 搜索文件 |
| `bdm-cli stat <path>` | 查看路径详情 |
| `bdm-cli mkdir <path...>` | 创建目录 |
| `bdm-cli rm <path...>` | 删除 |
| `bdm-cli mv / cp <src...> <dest>` | 移动 / 复制 |
| `bdm-cli rename <path> <newname>` | 重命名 |
| `bdm-cli upload <src...> [dest]` | 上传（支持 `--recursive`、`--ondup fail/overwrite/rename`） |
| `bdm-cli download <remote...> <local>` | 下载（大文件流式，输出为临时文件，校验通过后原子落盘） |
| `bdm-cli device list` | 查看当前设备信息 |

示例：

```bash
# 递归上传目录，重名自动改名
uvx bdm-cli upload ./photos /backup --recursive --ondup rename

# 下载多个文件到本地目录
uvx bdm-cli download /temp/a.pdf /temp/b.pdf ./downloads
```

**退出码**（需求 8.5）：`0` 成功、`1` 通用错误、`2` 用法错误、`3` 未认证、`4` 无权限、`5` 未找到、`6` 冲突、`7` 网络错误、`8` 传输失败、`9` 已取消。

## S3 网关使用

`bdm-cli` 可以启动一个本地 S3 兼容网关，供 `aws cli`、`rclone`、`restic` 等客户端访问：

```bash
uv run bdm-cli s3 serve --host 127.0.0.1 --port 19141
```

使用前提：

1. 已在 Web 控制面创建 S3 凭据与 Bucket
2. 本机已执行 `bdm-cli login`
3. S3 客户端指向本地 endpoint `http://127.0.0.1:19141`

### rclone 示例

```text
[bdm-local]
type = s3
provider = Other
access_key_id = <access_key>
secret_access_key = <secret_key>
endpoint = http://127.0.0.1:19141
region = us-east-1
force_path_style = true
use_server_modtime = true
```

常用操作：

```bash
rclone ls bdm-local:backups
rclone copy ./demo.txt bdm-local:backups/demo.txt
rclone copy bdm-local:backups/demo.txt ./demo.txt
```

### 当前语义与限制

- 网关运行时是**无状态**的：不再为 S3 网关额外持久化本地 SQLite 状态。
- `Last-Modified` 使用百度返回的服务端时间；不保留源文件原始 `mtime`。对 `rclone` 建议开启 `use_server_modtime = true`。
- Multipart 上传会话仅保存在当前网关进程内；网关重启后，未完成的 multipart 上传需要由客户端重新发起。
- 分片内容在超过内存阈值后会暂时溢出到本地 spool 文件，但仅作为当前进程生命周期内的临时缓冲。

## 配置说明

配置统一由 `bdm_core.config` 从环境变量 / `.env` 读取，常用项：

| 变量 | 说明 |
| --- | --- |
| `BDM_HOST` / `BDM_PORT` | Web 监听地址与端口 |
| `BDM_ENV` / `BDM_DEBUG` | 运行环境（`development` / `production`）与调试开关 |
| `BDM_PUBLIC_BASE_URL` | 对外访问地址，用于 OAuth 回调 |
| `BDM_DATA_DIR` | 数据目录（SQLite、日志、密钥） |
| `BDM_SECRET_KEY` / `BDM_ENCRYPTION_KEY` | 会话签名密钥 / Token 加密密钥 |
| `BDM_SETUP_TOKEN` | 生产环境访问 `/setup` 所需的一次性初始化口令 |
| `BDM_BAIDU_APP_KEY` / `BDM_BAIDU_SECRET_KEY` | 百度开放平台应用凭证 |
| `BDM_BAIDU_AUTHORIZE_URL` | 授权页地址（默认 `https://pan.baidu.com/union/oauth/authorize`） |
| `BDM_BAIDU_TOKEN_URL` / `BDM_BAIDU_REFRESH_TOKEN_URL` | Code 兑换 / Token 续期端点 |
| `BDM_BAIDU_SCOPE` | 授权范围（默认 `nd_open_read,nd_open_write`） |
| `BDM_BAIDU_SHOW_DIR` | 置 `1` 时要求用户选择授权目录 |
| `BDM_TOKEN_REFRESH_AHEAD` | 提前续期阈值（秒） |
| `BDM_SESSION_MAX_AGE` / `BDM_SESSION_IDLE_TIMEOUT` | Web 会话有效期 / 空闲超时（秒） |
| `BDM_LOGIN_MAX_ATTEMPTS` 等 | 登录与 API Key 失败限流 |
| `BDM_TRUSTED_PROXY_IPS` | 受信代理 IP 白名单，仅这些来源的转发头会被采信 |
| `BDM_ALLOWED_HOSTS` | 允许访问的 Host 白名单，逗号分隔 |

> `.env` 含密钥，已被 `.gitignore` 排除，切勿提交。

## 开发与质量

```bash
uv run ruff check .            # 代码风格与静态检查
uv run mypy apps packages      # 类型检查
uv run pytest                  # 运行测试
```

CI（[.github/workflows/ci.yml](.github/workflows/ci.yml)）在推送 `main`、打 `v*` 标签与 PR 时执行上述静态检查与测试。

## 发版流程

1. 运行发版辅助脚本，自动同步所有包版本号、内部依赖版本、`CHANGELOG.md` 新版本占位和 `uv.lock`：

```bash
uv run --script tools/bump_version.py --part patch
```

也可以显式指定版本号：

```bash
uv run --script tools/bump_version.py 0.3.0
```

脚本执行后会在 `CHANGELOG.md` 中插入新版本段落，请将其中的 `- 待补充` 替换为本次发布内容。

2. 运行质量检查与测试：

```bash
uv run ruff check .
uv run mypy apps packages
uv run --all-packages pytest
```

3. 提交后打标签并推送：`git tag v0.1.0 && git push origin main && git push origin v0.1.0`。
4. CI 在 `v*` 标签触发，校验静态检查与测试。
5. PyPI 发布工作流会同步构建并发布 `bdm-core`、`bdm-baidu`、`bdm-cli`、`bdm-web` 四个包。
6. 发布完成后，最终用户可直接使用 `uvx bdm-web` 与 `uvx bdm-cli ...` 运行。

如需本地手工发布，可执行：

```bash
uv build --package bdm-core --out-dir dist
uv build --package bdm-baidu --out-dir dist
uv build --package bdm-cli --out-dir dist
uv build --package bdm-web --out-dir dist
uv publish dist/*
```

## 部署与运维

本项目统一通过 PyPI + `uvx` 运行（不提供独立可执行文件或容器镜像）。生产环境建议锁定版本，并由 systemd 等进程管理器托管：

```bash
uvx bdm-web==0.1.1      # 锁定版本；去掉版本号则跟随最新版
```

### 生产环境变量

`BDM_ENV=production` 时，服务会强制 HTTPS（明文请求 308 重定向）、启用 HSTS、关闭 `/docs` 与 `/openapi.json`，并在启动时校验必填项，缺失即拒绝启动。

必填：

| 变量 | 说明 |
| --- | --- |
| `BDM_ENV` | 设为 `production` |
| `BDM_PUBLIC_BASE_URL` | 对外公网 **https** 地址；OAuth 回调为 `<该值>/api/v1/admin/baidu-oauth/callback`，须与百度开放平台应用后台配置的 `redirect_uri` 完全一致 |
| `BDM_BAIDU_APP_KEY` / `BDM_BAIDU_SECRET_KEY` | 百度开放平台应用凭证，仅服务端持有 |

建议显式提供：

| 变量 | 说明 |
| --- | --- |
| `BDM_SECRET_KEY` | 会话签名密钥 |
| `BDM_ENCRYPTION_KEY` | Token 加密密钥（Fernet，44 位 base64），可用 `uvx --from bdm-web python -m bdm_core.crypto` 生成 |
| `BDM_DATA_DIR` | 数据目录（SQLite、日志、密钥），请挂载到持久卷并定期备份 |
| `BDM_SETUP_TOKEN` | 若保留网页 `/setup` 初始化入口，生产环境必须提供该口令；若仅使用 `BDM_INIT_ADMIN_*` 初始化，可留空 |
| `BDM_TRUSTED_PROXY_IPS` | 受信反向代理 IP，逗号分隔；仅这些来源的 `X-Forwarded-*` 会被采信 |
| `BDM_ALLOWED_HOSTS` | 允许访问的 Host 白名单，建议显式列出公网域名与内网探测域名 |

> 密钥留空时，服务会自动生成并 0600 持久化到数据目录；但多副本与迁移场景务必显式固定，避免重建实例后 Token 无法解密。

### 最小 .env 示例

```dotenv
BDM_ENV=production
BDM_HOST=0.0.0.0
BDM_PORT=8000
BDM_DEBUG=false
BDM_PUBLIC_BASE_URL=https://pan.example.com
BDM_DATA_DIR=/data
BDM_SECRET_KEY=<随机生成>
BDM_ENCRYPTION_KEY=<Fernet 密钥>
BDM_SETUP_TOKEN=<仅在需要网页初始化时设置>
BDM_TRUSTED_PROXY_IPS=127.0.0.1,::1
BDM_ALLOWED_HOSTS=pan.example.com
BDM_BAIDU_APP_KEY=<百度 App Key>
BDM_BAIDU_SECRET_KEY=<百度 Secret Key>
BDM_INIT_ADMIN_USERNAME=admin
BDM_INIT_ADMIN_PASSWORD=<强密码>
```

其余有默认值的项（会话时长、限流、Token 续期、百度端点等）一般无需改动，完整清单见 [.env.example](.env.example) 与下文「配置说明」。

> **`.env` 的加载位置**：`bdm-web` 按**当前工作目录**读取 `.env`（相对路径），`uvx` 不会改变工作目录，因此在哪个目录执行 `uvx bdm-web` 就读哪个目录的 `.env`。可用 `uvx --env-file /path/to/.env bdm-web` 显式指定，或用 `uvx --no-env-file bdm-web` 关闭；由进程管理器托管时，请将服务的 `WorkingDirectory` 指向 `.env` 所在目录。同名**环境变量优先级高于 `.env`**。

### 反向代理

服务仅在请求来自 `BDM_TRUSTED_PROXY_IPS` 指定的受信代理时，才会采信 `X-Forwarded-Proto` / `X-Forwarded-For`。建议同时显式配置 `BDM_ALLOWED_HOSTS`，避免异常 `Host` 头进入应用。

Nginx 示例：

```nginx
location / {
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_pass http://127.0.0.1:8000;
}
```

对应环境变量示例：

```dotenv
BDM_TRUSTED_PROXY_IPS=127.0.0.1,::1
BDM_ALLOWED_HOSTS=pan.example.com
```

### 首次初始化管理员

系统不内置默认账号。

- 推荐：启动前设 `BDM_INIT_ADMIN_USERNAME` / `BDM_INIT_ADMIN_PASSWORD`，服务首次启动时自动创建管理员，创建后清空。
- 如需保留网页初始化：生产环境必须提供 `BDM_SETUP_TOKEN`，并以 `https://<your-domain>/setup?setup_token=<token>` 访问；初始化完成后建议清空 `BDM_SETUP_TOKEN`。

### 启动与验证

```bash
BDM_ENV=production ... uvx bdm-web      # 用 .env 或进程管理器注入环境变量
curl -fsS https://<your-domain>/healthz  # 期望返回 200
```

### 在线备份/恢复（SQLite 与密钥）

```bash
uvx --from bdm-web python -m bdm_web.backup backup --data-dir /data --out /data/backups
uvx --from bdm-web python -m bdm_web.backup restore --backup /data/backups/<file>.tar.gz --force
```

## 生产部署清单

上线前逐项确认：

1. `BDM_ENV=production`。该模式下服务强制 HTTPS（明文请求 308 重定向）、启用 HSTS、关闭 `/docs` 与 `/openapi.json`，并在**启动时校验必填项**：缺少 `BDM_BAIDU_APP_KEY`、`BDM_BAIDU_SECRET_KEY`，或 `BDM_PUBLIC_BASE_URL` 不是 HTTPS 地址时，进程直接拒绝启动并列出缺失项。
2. `BDM_PUBLIC_BASE_URL` 为公网 HTTPS 地址，且与百度开放平台应用后台配置的 `redirect_uri` 完全一致，否则授权回调会失败。
3. 通过环境变量显式提供 `BDM_SECRET_KEY` 与 `BDM_ENCRYPTION_KEY`（留空时服务会自动生成并 0600 持久化到数据目录，但多副本与迁移场景务必保持稳定不变）。
4. 反向代理透传 `X-Forwarded-Proto: https`；`BDM_DATA_DIR` 挂载到持久卷。
5. 若通过网页初始化管理员，显式配置 `BDM_SETUP_TOKEN`，并将 `BDM_TRUSTED_PROXY_IPS`、`BDM_ALLOWED_HOSTS` 与实际反代配置保持一致。
6. 首次启动后完成管理员初始化，并清空 `BDM_INIT_ADMIN_*` / `BDM_SETUP_TOKEN` 中不再需要的项。
7. 部署后验证 `/healthz` 返回 200。

**副本数约束**：百度 Token 续期由秒级后台任务触发，多副本同时调度是安全的——真正的一次性互斥由数据库刷新锁保证（同一时刻仅一个实例实际执行刷新）。因此多副本 / 多 worker 部署无需额外配置；若希望仅由一个实例承担调度，可在其余副本设置 `BDM_TOKEN_SCHEDULER_ENABLED=false`。

## 安全说明

- 百度 Token 以 Fernet 加密后存入数据库；`BDM_BAIDU_SECRET_KEY` 仅服务端持有，不下发 CLI。
- CLI 本地凭证统一保存到用户配置目录下的受限文件；目录权限为 `0700`，加密密钥与凭证文件权限为 `0600`，其中敏感凭证内容以 Fernet 加密后落盘。
- 所有涉及 `access_token` 的请求日志均经脱敏处理。
- Web 管理页面启用会话、CSRF、CSP 与失败限流；关键操作写入审计日志。

### Token 泄露处置

根据百度官方 FAQ 与实测结果，百度 `access_token` / `refresh_token` 的失效场景包括：

1. 超过有效期。
2. 用户在百度网盘进入「设置 -> 帐号管理 -> 授权管理」后解除当前应用授权。
3. 用户重新授权一次。
4. 本地误用了旧配置文件或旧数据库中的脏 Token。

因此，**不要**将“主动轮换 Token”或“撤销设备”视为百度 Token 泄露后的即时吊销手段。
这两个操作只会阻止设备继续获取新 Token，不会让百度侧旧 Token 立即失效。

若怀疑 Token 已泄露，请按百度官方建议处理：

1. 在百度网盘进入「设置 -> 帐号管理 -> 授权管理」。
2. 选中当前应用并执行“解除授权”。
3. 回到本系统的“百度账号”页面，重新完成授权。

“主动轮换 Token”更适合日常刷新或版本切换；真正的泄露处置应以百度侧“解除授权 + 重新授权”为准。
若发生服务重启、容灾恢复或镜像回滚，也要避免从旧配置文件或旧数据库记录中恢复已经失效的 Token。

## 开源协议

本项目采用 [MIT](LICENSE) 协议。变更记录见 [CHANGELOG.md](CHANGELOG.md)。
