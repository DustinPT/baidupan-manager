"""API 请求/响应数据结构（Pydantic 模型）。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class LoginRequest(BaseModel):
    """管理员登录请求。"""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class SetupRequest(BaseModel):
    """首次初始化管理员请求。"""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=256)


class ChangePasswordRequest(BaseModel):
    """修改密码请求。"""

    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class CreateDeviceRequest(BaseModel):
    """创建设备请求。"""

    name: str = Field(min_length=1, max_length=128)
    note: str = Field(default="", max_length=255)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class RenameDeviceRequest(BaseModel):
    """修改设备名称请求。"""

    name: str = Field(min_length=1, max_length=128)
    note: str = Field(default="", max_length=255)


class DeviceReportRequest(BaseModel):
    """CLI 上报自身环境信息。"""

    client_version: str = Field(default="", max_length=64)
    os_name: str = Field(default="", max_length=64)
    os_arch: str = Field(default="", max_length=64)


class CreateS3BucketRequest(BaseModel):
    """创建 S3 Bucket 请求。"""

    name: str = Field(min_length=3, max_length=63)
    note: str = Field(default="", max_length=255)


class CreateS3CredentialRequest(BaseModel):
    """创建 S3 凭据请求。"""

    name: str = Field(min_length=1, max_length=128)
    buckets: list[str] = Field(default_factory=list)

    @field_validator("name", mode="before")
    @classmethod
    def _normalize_name(cls, value: object) -> object:
        """去除首尾空白并拒绝空名称。"""
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("凭据名称不能为空")
        return value


class S3AuthContextRequest(BaseModel):
    """CLI 网关按请求获取 S3 鉴权上下文的请求。"""

    access_key: str = Field(min_length=1, max_length=64)
    bucket: str = Field(default="", max_length=63)
    method: str = Field(default="", max_length=16)
    canonical_uri: str = Field(default="", max_length=1024)
