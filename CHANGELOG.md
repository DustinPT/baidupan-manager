# 更新日志

本项目的重要变更记录于此文件，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.2.11] - 2026-12-23

### 修复

- **传输层重试**：CLI 的 `WebApiClient` 增加有限次数的传输层重试与指数退避，自动重试瞬时连接错误（如 TLS 握手偶发中断），降低由此引发的 S3 控制面 503，网络抖动场景可自动恢复。

## [0.2.10] - 2026-12-22

### 变更

- **版本来源收口**：`bdm-web`、`bdm-cli` 与 `bdm-core` 的版本信息改为优先读取已安装包元数据，源码开发态回退到各自 `pyproject.toml`，避免重复维护 `version.py` 常量。
- **发版流程自动化**：新增 `tools/bump_version.py`，可一键同步工作区版本号、内部依赖约束、`CHANGELOG.md` 新版本骨架与 `uv.lock`，并更新 README 发版流程说明。

## [0.2.9] - 2026-12-21

### 变更

- **列表分页**：Web 控制台的 CLI 设备、S3 Bucket 与 S3 凭据列表接入数据库级分页，同一页面的双分页互不干扰；数据查询下沉至 service 层，保留全量函数供 JSON API 与 CLI 控制面复用。
- **系统日志分页**：审计日志页面取消 200 条硬上限，改为分页展示并保留筛选条件。

## [0.2.8] - 2026-12-21

### 新增

- **控制台图标**：Web 控制台新增带内容指纹的 SVG favicon，提升浏览器标签页识别度并补全品牌展示。

## [0.2.7] - 2026-12-20

### 修复

- **Token 撤销提示**：控制台与账号页面的令牌撤销提示改为基于百度网盘官方「授权管理」的确切结论，移除不确定措辞，并明确本地轮换/撤销设备不会使百度侧已签发的 Access Token 立即失效。
- **S3 凭据名称校验**：生成 S3 凭据时名称作为必填项，在表单、API Schema、路由与服务层四层兜底（去空格 + fail-fast）拦截空名称，避免创建无名凭据。

### 变更

- **确认交互统一**：Web 端设备撤销、账号相关操作等确认流程由浏览器原生 `confirm()` 统一替换为 `app.js` 自定义弹窗组件，并修复初始化时背景遮罩层残留拦截点击的问题。
- **静态资源缓存**：模板中的静态资源引用增加 `?v=` 内容指纹参数，服务端对带版本号的请求返回长期不可变缓存，对无版本号请求返回 `no-cache`，确保更新及时生效。

## [0.2.6] - 2026-12-20

### 变更

- **CLI 本地凭证存储精简**：本地仅保留当前登录服务的一条凭证记录，`credentials.json` 直接加密整条凭证；移除用于记录活动服务与历史服务列表的 `state.json`，并在读写时自动清理该遗留文件。

## [0.2.5] - 2026-12-19

### 修复

- **本地授权范围校验**：CLI 新增本地授权目录前置校验（`PathAuthorizer` / `AuthorizedBaiduClient`），文件访问超出后端授权目录时直接拒绝并返回 `FORBIDDEN`，不再依赖服务端逐次拦截；S3 网关鉴权同步校验 Bucket 根目录是否位于授权范围内，越权请求返回 403。
- **`auth status` 离线降级**：`bdm-cli auth status` 在 `bdm-web` 暂时不可达时回退展示本地缓存状态（标注「离线（本地缓存）」），并补充展示 Token 刷新时间与实际有效过期时间。

## [0.2.4] - 2026-12-18

### 修复

- **CLI Token 缓存**：CLI 本地缓存的百度 Access Token 最长复用 5 分钟，并为服务端过期时间预留 60 秒安全余量，避免使用临界过期 Token。
- **重新授权失效**：重新授权覆盖旧的百度授权时递增 `token_version`，使 CLI 本地缓存的旧 Token 在下次同步时判定失效并重新获取。

## [0.2.3] - 2026-12-18

### 修复

- **S3 网关列表语义**：`ListObjectsV2` 对不存在的目录前缀按 S3 语义返回成功空结果（此前误报 503 并导致 `rclone` 卡住）；按前缀是否以 `/` 结尾区分处理——目录前缀直接 `listall`，非目录前缀先列父目录再按前缀递归补全。
- **百度 SDK 错误透传**：HTTP 4xx/5xx 响应保留并透传百度的 `errno`、`errmsg` 与 `request_id`，便于定位上游接口问题。

### 新增

- 新增 `tools/test_list_objects.py` 直测脚本，基于 `boto3` 直接验证 S3 `ListObjectsV2` 接口行为。

## [0.2.2] - 2026-12-17

### 修复

- **S3 网关目录语义**：将百度网盘目录映射为 S3 占位对象，支持 `DeleteObjects` 与递归列举，使基于标准 S3 操作的递归清理可正确删除目录树，不再残留空目录。
- **S3 上传稳定性**：入口上传不再预建父目录，改由百度上传流程隐式创建；PUT 与分片上传统一走覆盖语义的百度分片流程，避免重复目录调用与覆盖异常。
- **`mkdir` 幂等**：`bdm-baidu` 在 `exist_ok` 下复用已存在目录并以 `rtype=0` 创建，修复经 S3 网关重复创建目录时生成带时间戳后缀目录的问题。
- **上传重试**：`bdm-baidu` 上传流程对临时网络中断与限流错误自动重试，避免上游短暂抖动导致上传直接失败。

## [0.2.1] - 2026-12-16

### 变更

- 移除 `bdm-cli` 未使用的 `sqlalchemy` 依赖，减小 CLI 安装体积。

## [0.2.0] - 2026-12-16

### 新增

- **本地 S3 网关**：新增 `bdm-cli s3 serve`，暴露本地 S3 兼容 endpoint，供 `rclone`、`aws cli`、`restic` 等客户端访问；Bucket 与 S3 凭据由 Web 控制面统一管理，文件数据仍由本机直连百度网盘。
- **S3 控制面**：Web 端新增 S3 凭据与 Bucket 管理页面（`/s3`）及一键接入指引。

### 变更

- S3 网关运行时改为**完全无状态**：移除网关侧的本地 SQLite 持久化，Multipart 会话与分片元数据仅保存在当前进程内。
- `Last-Modified` 统一使用百度返回的服务端时间（`server_mtime`），不再持久化 `x-amz-meta-mtime`；对 `rclone` 建议开启 `use_server_modtime = true`。

### 修复

- 修复 `rclone` 在 `ListBuckets`、`HeadObject` 等场景因 `CreationDate` / `Last-Modified` 为空导致的时间解析失败，缺失时统一回退到 Unix 纪元。
- 实现幂等的 `CreateBucket`（`PUT /{bucket}`），兼容 `rclone` 上传前的 Bucket 预检，避免 405 阻断上传。

## [0.1.4] - 2026-12-15

### 修复

- 修复 `uv tool install bdm-cli==0.1.3` 后 `bdm-cli version` 仍可能显示 `0.1.2` 的问题：CLI 版本展示与客户端上报改为读取 CLI 自身版本，不再依赖 `bdm-core` 的版本常量。
- 将 `bdm-cli`、`bdm-web`、`bdm-baidu` 对内部工作区包的依赖改为同版本精确约束，确保工具升级时同步更新 `bdm-core` / `bdm-baidu`。

## [0.1.3] - 2026-12-15

### 变更

- CLI 本地凭证存储统一改为按用户隔离的受限文件目录，移除对系统 Keychain / Credential Manager / Secret Service 的依赖。

### 安全

- CLI 本地敏感凭证改为以 Fernet 加密后写入 `credentials.json`，并将本地加密密钥独立保存为 `0600` 权限文件。

### 兼容

- 兼容旧版明文 CLI 凭证文件：首次读取时自动迁移为密文存储。

## [0.1.2] - 2026-12-15

### 移除

- 移除 CLI 独立可执行文件构建：删除 `scripts/build_cli.py`、PyInstaller 依赖及 CI 多平台构建任务，CLI 统一通过 PyPI 以 `uvx bdm-cli` 运行。
- 移除 Docker 部署支持：删除 `Dockerfile`、`docker-compose.yml` 与 `.dockerignore`，Web 控制面统一通过 `uvx bdm-web` 运行。

## [0.1.1] - 2026-12-14

### 变更

- CLI 命令名由 `bdm` 更名为 `bdm-cli`，与分发包名一致，可直接通过 `uvx bdm-cli ...` 运行。

## [0.1.0] - 2026-12-14

首个版本，包含 Web 控制面与 CLI 数据面。

### 新增

- **Web 控制面**：管理员登录与初始化（`/setup`）、百度账号目录授权（`show_dir=1`，以 `authorized_paths` 为访问边界）、Token 状态与续期、CLI 设备授权与撤销、审计日志。
- **百度 SDK**：OAuth（目录授权新协议 `code2token` / `refreshtoken`）、文件列表与搜索、文件详情、创建目录、删除/移动/复制/重命名、分片上传（秒传 + 断点续传）、流式下载与完整性校验。
- **CLI**：`login/logout`、`auth status`、`version`、`whoami`、`quota`、`ls`、`tree`、`search`、`stat`、`mkdir`、`rm`、`mv`、`cp`、`rename`、`upload`、`download`、`device list`；支持 `--json` 输出与统一退出码。
- **运维**：Dockerfile（多阶段、非 root、`/healthz`）、Docker Compose、SQLite 与密钥在线备份/恢复、GitHub Actions（静态检查、测试、多平台 CLI 构建）。

### 修复

- 上传 / 创建目录在百度「目录授权」下重复创建授权范围之外的祖先目录（如 `/apps`）导致 `errno=102`：`mkdir` 改为跳过已存在层级，仅创建缺失层级。
- 下载对百度返回的非法 `md5`（非十六进制）误判失败：仅在 MD5 合法时校验，大小校验保持严格。
- `upload` / `download` / `mkdir` / `rm` / `mv` / `cp` / `rename` 失败时只输出数量、无原因：统一追加「失败明细」表。
- 未收录的百度 `errno` 被折叠为固定文案：保留原始错误码便于排查，并补充 `errno=102`（无权限操作该目录）映射。

### 安全

- 生产环境（`BDM_ENV=production`）强制 HTTPS 与 HSTS、关闭接口文档，并在启动时校验必填项，缺失即拒绝启动。
- 百度 Token 以 Fernet 加密存储；`BDM_BAIDU_SECRET_KEY` 仅服务端持有；请求日志脱敏；登录与 API Key 失败限流。
