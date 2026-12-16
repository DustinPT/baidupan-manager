"""应用配置。

统一从环境变量（前缀 ``BDM_``）与 ``.env`` 文件加载配置，供 Web 服务与 CLI 共用。
配置与程序分离，所有可变数据统一落在 ``BDM_DATA_DIR`` 指定的数据目录下。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全局配置项。"""

    model_config = SettingsConfigDict(
        env_prefix="BDM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- Web 服务基础 ----------
    host: str = "0.0.0.0"
    port: int = 8000
    env: str = "development"
    debug: bool = False
    public_base_url: str = "http://localhost:8000"
    data_dir: Path = Path("./data")

    # ---------- 安全密钥 ----------
    secret_key: str = ""
    encryption_key: str = ""
    init_admin_username: str = ""
    init_admin_password: str = ""
    setup_token: str = ""

    # ---------- 会话与限流 ----------
    session_max_age: int = 43200
    session_idle_timeout: int = 7200
    login_max_attempts: int = 5
    login_window_seconds: int = 300
    apikey_max_attempts: int = 20
    apikey_window_seconds: int = 60
    trusted_proxy_ips: str = "127.0.0.1,::1"
    allowed_hosts: str = ""

    # ---------- 百度开放平台应用 ----------
    baidu_app_key: str = ""
    baidu_secret_key: str = ""
    baidu_authorize_url: str = "https://pan.baidu.com/union/oauth/authorize"
    baidu_token_url: str = "https://pan.baidu.com/xpan/oauth/code2token"
    baidu_refresh_token_url: str = "https://pan.baidu.com/xpan/oauth/refreshtoken"
    baidu_scope: str = "nd_open_read,nd_open_write"
    baidu_show_dir: int = 1
    baidu_oauth_session_ttl: int = 600
    # 百度开放平台应用名称（必填）：S3 Bucket 固定映射到
    # /apps/<应用名>/oss/buckets/<bucket name>，须与百度开放平台申请的应用名一致
    baidu_app_name: str = Field(min_length=1)

    # ---------- 百度 Token 续期 ----------
    token_refresh_ahead: int = 600
    token_scheduler_interval: int = 30
    token_refresh_max_retry: int = 5
    token_scheduler_enabled: bool = True

    # ---------- CLI ----------
    server: str = ""
    api_key: str = ""

    @property
    def is_production(self) -> bool:
        """是否运行于生产环境。"""
        return self.env.lower() == "production"

    @property
    def db_path(self) -> Path:
        """SQLite 数据库文件路径。"""
        return self.data_dir / "bdm.sqlite3"

    @property
    def log_dir(self) -> Path:
        """日志目录。"""
        return self.data_dir / "logs"

    @property
    def secret_key_path(self) -> Path:
        """持久化的会话签名密钥文件路径。"""
        return self.data_dir / "secret_key"

    @property
    def encryption_key_path(self) -> Path:
        """持久化的凭证加密密钥文件路径。"""
        return self.data_dir / "encryption_key"

    @property
    def baidu_redirect_uri(self) -> str:
        """百度 OAuth 回调地址（公网 HTTPS）。"""
        return self.public_base_url.rstrip("/") + "/api/v1/admin/baidu-oauth/callback"

    @property
    def trusted_proxy_ip_set(self) -> frozenset[str]:
        """返回受信代理 IP 集合，仅这些来源的转发头会被采信。"""
        values = {
            item.strip()
            for item in self.trusted_proxy_ips.split(",")
            if item.strip()
        }
        return frozenset(values)

    @property
    def allowed_host_list(self) -> list[str]:
        """返回允许访问 Web 的 Host 白名单。"""
        hosts = {
            item.strip()
            for item in self.allowed_hosts.split(",")
            if item.strip()
        }
        parsed = urlparse(self.public_base_url)
        if parsed.hostname:
            hosts.add(parsed.hostname)
        # 本地调试、反向代理回环探测与测试客户端共用的保底 Host。
        hosts.update({"localhost", "127.0.0.1", "::1", "[::1]", "testserver"})
        return sorted(hosts)

    def ensure_data_dir(self) -> Path:
        """确保数据目录存在并返回该目录。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir

    def validate_for_production(self) -> None:
        """生产环境启动前的必填项校验，缺失即中止启动（避免带病上线）。

        OAuth 回调与账号绑定强依赖这些配置，缺失时只会在用户操作阶段才暴露
        问题，因此在生产环境启动时提前失败并列出缺失项。
        """
        if not self.is_production:
            return
        problems: list[str] = []
        if not self.baidu_app_key.strip():
            problems.append("BDM_BAIDU_APP_KEY")
        if not self.baidu_secret_key.strip():
            problems.append("BDM_BAIDU_SECRET_KEY")
        if not self.public_base_url.startswith("https://"):
            problems.append("BDM_PUBLIC_BASE_URL（生产必须为 https 地址）")
        if problems:
            raise ValueError("生产环境配置不完整：" + "；".join(problems))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取全局唯一的配置实例。"""
    return Settings()  # type: ignore[call-arg]
