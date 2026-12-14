* [x] 已使用 `uv` 定义 Python 项目基础结构，并可统一执行开发、测试和运行命令（`pyproject.toml` + `uv.lock` workspace：web/cli/core/baidu\_sdk）
* [x] Web 服务已具备管理员初始化、登录、退出、改密、会话与 CSRF 防护能力（`test_web_basics.py`、`test_smoke.py`）
* [x] 百度 OAuth 目录授权、回调校验、code 兑换和授权目录保存已按规格实现（`test_baidu_oauth.py`；14.1 除真实公网回调外全部覆盖）
* [x] 百度 Access Token / Refresh Token 已加密存储，且自动续期与主动轮换具备并发保护和原子更新（`test_token_lifecycle.py`）
* [x] CLI 设备、API Key 创建/轮换/撤销、设备状态查询和审计日志已实现（`test_devices.py`、`test_logging.py`）
* [x] `POST /api/v1/cli/baidu-token` 只返回 Access Token 及必要元数据，且禁止缓存与敏感信息泄漏（`test_devices.py::test_cli_baidu_token_returns_access_token_only`，响应统一附加 `no-store`）
* [x] CLI 已支持 `login`、`logout`、`auth status`、`device list`、`whoami`、`quota`、`ls`、`tree`、`search`、`stat`、`mkdir`、`rm`、`mv`、`cp`、`rename`（`test_cli.py`、`test_files.py`）
* [x] CLI 已优先使用系统密钥管理设施保存 API Key 和百度 Access Token，并在 Token 失效时自动同步新 Token（`test_cli.py`：keyring 优先、file 后端降级告警、`token_version` 同步）
* [x] 上传能力已支持单文件、批量、目录递归、分片、进度显示、失败重试和断点续传（`test_upload.py`）
* [x] 下载能力已支持单文件、批量、目录递归、进度显示、Range 恢复和完整性校验（`test_download.py`）
* [x] 日志、错误输出和下载链接已完成脱敏，且不输出完整 Token、OAuth code、App Secret 或 `X-API-Key`（`test_logging.py`、`test_cli.py::test_cli_output_never_leaks_credentials`）
* [x] 已完成“刷新后旧 Access Token 是否立即失效”的安全边界固化：真实环境验证依赖可用百度应用，V1 按规格降级为“阻止获取新 Token + 过期前风险告知”，界面文案随 `system_config` 状态切换（`services/security_boundary.py`、`test_token_lifecycle.py::test_security_boundary_defaults_to_degraded`）
* [x] Web 服务已提供首页、百度账号管理、设备管理和系统日志页面（`routers/pages.py`、模板与 `test_web_basics.py`）
* [x] 已完成 Docker 部署基础能力、SQLite 数据持久化方案和基础备份恢复验证（`Dockerfile`、`docker-compose.yml`、`bdm_web/backup.py`、`test_backup.py`）
* [x] 已执行覆盖 Web、CLI、上传下载和跨平台构建的测试与验收（`uv run pytest` 142 passed；`.github/workflows/ci.yml` 覆盖 macOS ARM64/AMD64、Linux AMD64/ARM64、Windows AMD64 构建与冒烟）
