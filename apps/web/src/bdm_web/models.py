"""Web 服务数据模型（需求文档第 10 节）。

包含管理员、百度账号与凭证、授权目录、OAuth 会话、CLI 设备与 API Key、
Web 服务端会话、审计日志与系统配置。

安全约定：

- 百度凭证敏感字段仅以密文形式存储。
- CLI API Key 仅保存哈希与末尾摘要。
- 审计日志不保存任何明文凭证。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bdm_core.timeutil import utcnow
from bdm_web.db import Base
from bdm_web.enums import (
    ApiKeyStatus,
    CredentialStatus,
    DeviceStatus,
    OAuthSessionStatus,
    RotationStatus,
    S3CredentialStatus,
)


class AdminUser(Base):
    """管理员账户。V1 仅允许一个管理员（需求 3.1.1）。"""

    __tablename__ = "admin_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # 密码修改时间，用于使此前签发的会话失效
    password_changed_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class BaiduAccount(Base):
    """百度网盘账号。V1 仅支持单账号，保留多账号扩展能力。"""

    __tablename__ = "baidu_account"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uk: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    baidu_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class BaiduCredential(Base):
    """百度 OAuth 凭证（需求 3.2.4）。

    敏感字段以 Fernet 密文保存；``token_version`` 为全局 Token 版本，
    任何一次全局轮换都会递增。
    """

    __tablename__ = "baidu_credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("baidu_account.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    access_token_enc: Mapped[str] = mapped_column(Text, default="", nullable=False)
    refresh_token_enc: Mapped[str] = mapped_column(Text, default="", nullable=False)
    expires_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scope: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    requested_scope: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=CredentialStatus.ACTIVE.value, nullable=False
    )
    rotation_status: Mapped[str] = mapped_column(
        String(32), default=RotationStatus.IDLE.value, nullable=False
    )
    # 最近续期相关信息
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_refresh_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    refresh_failure_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_refresh_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 刷新互斥锁：非空表示已有刷新任务在执行（需求 3.3.2）
    refresh_lock_token: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    refresh_lock_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    account: Mapped[BaiduAccount] = relationship()


class AuthorizedPath(Base):
    """百度返回的实际授权目录（需求 3.2.6）。"""

    __tablename__ = "authorized_path"
    __table_args__ = (UniqueConstraint("account_id", "path", name="uq_authorized_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("baidu_account.id", ondelete="CASCADE"), nullable=False
    )
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class BaiduOAuthSession(Base):
    """百度 OAuth 授权会话（需求 3.2.3、9.2）。

    ``state`` 为一次性的密码学随机数，回调时校验并标记为已消费。
    """

    __tablename__ = "baidu_oauth_session"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_user.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), default=OAuthSessionStatus.PENDING.value, nullable=False
    )
    redirect_uri: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("baidu_account.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CliDevice(Base):
    """CLI 设备（需求 3.4.1、4.2）。"""

    __tablename__ = "cli_device"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_uid: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    note: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    client_version: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    os_name: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    os_arch: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=DeviceStatus.ACTIVE.value, nullable=False
    )
    # 设备权限占位字段：V1 不作为鉴权依据（需求 3.4.1）
    permissions: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen_ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    api_keys: Mapped[list[CliApiKey]] = relationship(
        back_populates="device", cascade="all, delete-orphan"
    )


class CliApiKey(Base):
    """CLI API Key（需求 4.3）。

    仅保存 SHA-256 哈希与末尾摘要；明文只在创建/轮换时返回一次。
    """

    __tablename__ = "cli_api_key"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(
        ForeignKey("cli_device.id", ondelete="CASCADE"), nullable=False
    )
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    key_digest: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=ApiKeyStatus.ACTIVE.value, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)

    device: Mapped[CliDevice] = relationship(back_populates="api_keys")


class WebSession(Base):
    """Web 管理员服务端会话（需求 3.1.2）。

    Cookie 中只保存经签名的会话 ID，会话数据保存在服务端。
    """

    __tablename__ = "web_session"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_user.id", ondelete="CASCADE"), nullable=False
    )
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    user_agent: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AuditLog(Base):
    """操作审计日志（需求 3.5）。

    严禁写入 App Secret、Access Token、Refresh Token、API Key 明文、OAuth code
    或包含 Token 的完整 URL。
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    result: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    error_code: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    request_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    detail: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)


class SystemConfig(Base):
    """系统配置键值表（需求 10）。

    用于保存非敏感运行时配置，例如安全边界验证结论。
    """

    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class S3Bucket(Base):
    """S3 Bucket 映射（S3 网关控制面）。

    Bucket 固定映射到 ``/apps/<百度网盘 App Name>/oss/buckets/<bucket name>``，
    因此本地无需保存映射路径，只需保存 Bucket 名与启用状态即可。
    """

    __tablename__ = "s3_bucket"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(63), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    note: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class S3Credential(Base):
    """S3 访问凭据（AK/SK）。

    明文 ``secret_key`` 只在创建时返回一次，服务端仅保存密文；SigV4 需要原始
    ``secret_key`` 才能验签，因此本表必须保存密文而非哈希。
    """

    __tablename__ = "s3_credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    access_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    secret_key_enc: Mapped[str] = mapped_column(Text, default="", nullable=False)
    name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default=S3CredentialStatus.ACTIVE.value, nullable=False
    )
    # 允许访问的 Bucket 名列表；为空表示可访问全部已启用 Bucket
    buckets: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_used_ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
