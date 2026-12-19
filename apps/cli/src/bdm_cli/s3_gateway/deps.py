"""网关运行时依赖（S3 兼容网关设计 9）。

集中定义一次进程运行期内共享的对象：运行参数、控制面客户端、百度会话、
Multipart 运行态存储与分片缓冲注册表；同时提供 FastAPI 依赖函数。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

from starlette.requests import Request

from bdm_baidu.client import BaiduPanClient
from bdm_cli.s3_gateway.config import GatewaySettings
from bdm_cli.s3_gateway.control_plane import ControlPlaneProvider
from bdm_cli.s3_gateway.storage import AdaptiveBuffer

T = TypeVar("T")


class BaiduProvider(Protocol):
    """百度 API 会话接口，便于测试注入替身。"""

    def execute(self, func: Callable[[BaiduPanClient], T]) -> T:
        """执行百度 API 调用；Token 失效时自动刷新并有限重试。"""
        ...

    def close(self) -> None:
        """释放底层连接。"""
        ...

    def set_authorized_paths(self, paths: list[str], *, persist: bool = False) -> None:
        """更新当前会话使用的授权目录。"""
        ...


@dataclass(slots=True)
class MultipartPartState:
    """进程内保存的 Multipart 分片元数据。"""

    etag: str = ""
    size: int = 0
    storage_mode: str = "memory"
    sha256_hex: str = ""


@dataclass(slots=True)
class MultipartUploadState:
    """进程内保存的 Multipart 上传会话。"""

    upload_id: str
    bucket_name: str
    object_key: str
    target_path: str
    status: str = "active"
    storage_mode: str = "memory"
    created_at: datetime | None = None
    expires_at: datetime | None = None
    parts: dict[int, MultipartPartState] = field(default_factory=dict)


@dataclass(slots=True)
class GatewayState:
    """网关进程级共享状态。

    :param settings: 生效的网关运行参数。
    :param control: 实时控制面客户端。
    :param baidu: 百度 API 会话。
    :param spool_dir: Multipart 分片缓冲的 spool 目录。
    :param uploads: 进程内 Multipart 会话注册表。
    :param parts: 进程内分片缓冲注册表，键为 ``(upload_id, part_number)``。
    """

    settings: GatewaySettings
    control: ControlPlaneProvider
    baidu: BaiduProvider
    spool_dir: Path
    uploads: dict[str, MultipartUploadState] = field(default_factory=dict)
    parts: dict[tuple[str, int], AdaptiveBuffer] = field(default_factory=dict)

    def drop_parts(self, upload_id: str) -> None:
        """关闭并移除某个上传会话的全部内存分片缓冲。"""
        for key in [key for key in self.parts if key[0] == upload_id]:
            buffer = self.parts.pop(key, None)
            if buffer is not None:
                buffer.close()

    def drop_upload(self, upload_id: str) -> MultipartUploadState | None:
        """移除上传会话并关闭其全部分片缓冲。"""
        upload = self.uploads.pop(upload_id, None)
        self.drop_parts(upload_id)
        return upload

    def close(self) -> None:
        """释放全部资源。"""
        for buffer in self.parts.values():
            buffer.close()
        self.parts.clear()
        self.uploads.clear()
        self.baidu.close()


def get_state(request: Request) -> GatewayState:
    """FastAPI 依赖：读取挂在应用上的网关状态。"""
    state: Any = request.app.state.gateway
    return state


async def read_body_into(request: Request, buffer: AdaptiveBuffer) -> tuple[str, str]:
    """把请求体流式写入缓冲，返回 ``(md5_hex, sha256_hex)``。

    边读边计算摘要，避免为了得到 ETag 而额外完整遍历一次对象内容。
    """
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    async for chunk in request.stream():
        if not chunk:
            continue
        buffer.write(chunk)
        md5.update(chunk)
        sha256.update(chunk)
    return md5.hexdigest(), sha256.hexdigest()
