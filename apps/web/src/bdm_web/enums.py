"""Web 服务领域枚举与常量。

使用字符串枚举，便于在 SQLite 中直接存储与检索，同时保证类型安全。
"""

from __future__ import annotations

from enum import StrEnum


class DeviceStatus(StrEnum):
    """CLI 设备授权状态。"""

    ACTIVE = "active"
    REVOKING = "revoking"
    REVOKED = "revoked"


class ApiKeyStatus(StrEnum):
    """CLI API Key 状态。"""

    ACTIVE = "active"
    ROTATED = "rotated"
    REVOKED = "revoked"


class CredentialStatus(StrEnum):
    """百度凭证状态。"""

    ACTIVE = "active"
    REFRESH_REQUIRED = "refresh_required"
    ERROR = "error"


class OAuthSessionStatus(StrEnum):
    """百度 OAuth 授权会话状态。"""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    EXPIRED = "expired"


class RotationStatus(StrEnum):
    """全局 Token 轮换状态。"""

    IDLE = "idle"
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class S3CredentialStatus(StrEnum):
    """S3 访问凭据状态。"""

    ACTIVE = "active"
    REVOKED = "revoked"


class ActorType(StrEnum):
    """审计日志操作者类型。"""

    ADMIN = "admin"
    DEVICE = "device"
    SYSTEM = "system"


class AuditResult(StrEnum):
    """审计日志结果。"""

    SUCCESS = "success"
    FAILURE = "failure"


class AuditEvent(StrEnum):
    """审计事件类型（需求 3.5）。"""

    ADMIN_LOGIN = "admin_login"
    ADMIN_LOGIN_FAILED = "admin_login_failed"
    ADMIN_LOGOUT = "admin_logout"
    ADMIN_PASSWORD_CHANGED = "admin_password_changed"
    ADMIN_SESSIONS_REVOKED = "admin_sessions_revoked"

    BAIDU_OAUTH_START = "baidu_oauth_start"
    BAIDU_OAUTH_CALLBACK = "baidu_oauth_callback"
    BAIDU_OAUTH_SUCCESS = "baidu_oauth_success"
    BAIDU_OAUTH_FAILED = "baidu_oauth_failed"
    BAIDU_UNBIND = "baidu_unbind"

    TOKEN_REFRESH = "token_refresh"
    TOKEN_REFRESH_FAILED = "token_refresh_failed"
    TOKEN_ROTATE = "token_rotate"
    TOKEN_ROTATE_FAILED = "token_rotate_failed"

    DEVICE_CREATE = "device_create"
    DEVICE_RENAME = "device_rename"
    DEVICE_KEY_ROTATE = "device_key_rotate"
    DEVICE_REVOKE = "device_revoke"
    DEVICE_REVOKE_ALL = "device_revoke_all"

    APIKEY_AUTH_FAILED = "apikey_auth_failed"
    CLI_TOKEN_ISSUED = "cli_token_issued"

    S3_BUCKET_CREATE = "s3_bucket_create"
    S3_BUCKET_UPDATE = "s3_bucket_update"
    S3_CREDENTIAL_CREATE = "s3_credential_create"
    S3_CREDENTIAL_REVOKE = "s3_credential_revoke"
    S3_AUTH_CONTEXT = "s3_auth_context"

    SYSTEM_ERROR = "system_error"


class SecurityBoundary(StrEnum):
    """设备撤销后旧 Token 失效能力的验证结论（需求 3.4.3）。"""

    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    NOT_SUPPORTED = "not_supported"


# 审计事件的中文展示名，供日志页面筛选下拉框使用
AUDIT_EVENT_LABELS: dict[str, str] = {
    AuditEvent.ADMIN_LOGIN.value: "管理员登录",
    AuditEvent.ADMIN_LOGIN_FAILED.value: "管理员登录失败",
    AuditEvent.ADMIN_LOGOUT.value: "管理员退出",
    AuditEvent.ADMIN_PASSWORD_CHANGED.value: "管理员修改密码",
    AuditEvent.ADMIN_SESSIONS_REVOKED.value: "管理员注销全部会话",
    AuditEvent.BAIDU_OAUTH_START.value: "发起百度授权",
    AuditEvent.BAIDU_OAUTH_CALLBACK.value: "百度授权回调",
    AuditEvent.BAIDU_OAUTH_SUCCESS.value: "百度授权成功",
    AuditEvent.BAIDU_OAUTH_FAILED.value: "百度授权失败",
    AuditEvent.BAIDU_UNBIND.value: "解除本地绑定",
    AuditEvent.TOKEN_REFRESH.value: "Token 自动续期",
    AuditEvent.TOKEN_REFRESH_FAILED.value: "Token 续期失败",
    AuditEvent.TOKEN_ROTATE.value: "Token 轮换",
    AuditEvent.TOKEN_ROTATE_FAILED.value: "Token 轮换失败",
    AuditEvent.DEVICE_CREATE.value: "创建设备",
    AuditEvent.DEVICE_RENAME.value: "修改设备名称",
    AuditEvent.DEVICE_KEY_ROTATE.value: "轮换 API Key",
    AuditEvent.DEVICE_REVOKE.value: "撤销设备",
    AuditEvent.DEVICE_REVOKE_ALL.value: "撤销全部设备",
    AuditEvent.APIKEY_AUTH_FAILED.value: "API Key 校验失败",
    AuditEvent.CLI_TOKEN_ISSUED.value: "CLI 获取 Token",
    AuditEvent.S3_BUCKET_CREATE.value: "创建 S3 Bucket",
    AuditEvent.S3_BUCKET_UPDATE.value: "更新 S3 Bucket",
    AuditEvent.S3_CREDENTIAL_CREATE.value: "创建 S3 凭据",
    AuditEvent.S3_CREDENTIAL_REVOKE.value: "吊销 S3 凭据",
    AuditEvent.S3_AUTH_CONTEXT.value: "S3 鉴权上下文请求",
    AuditEvent.SYSTEM_ERROR.value: "系统异常",
}
