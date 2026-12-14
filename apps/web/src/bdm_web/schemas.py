"""API 请求/响应数据结构（Pydantic 模型）。"""

from __future__ import annotations

from pydantic import BaseModel, Field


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
