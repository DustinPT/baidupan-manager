"""网关到 ``bdm-web`` 的实时控制面客户端（S3 兼容网关设计 9.4、8.3.2）。

网关不缓存任何 S3 配置：每次请求都通过本模块向 ``bdm-web`` 查询 Bucket、
S3 凭据状态与鉴权上下文，从而保证 Web 端的停用/吊销操作在下一次请求立即生效。

安全约定：``secret_key`` 只用于本地 SigV4 验签，绝不写入日志。
"""

from __future__ import annotations

from typing import Any, Protocol

from bdm_cli.client import WebApiClient

# CLI 设备专用 S3 资源接口
PATH_S3_RESOURCES = "/api/v1/cli/s3/resources"
PATH_S3_AUTH_CONTEXT = "/api/v1/cli/s3/auth-context"


class ControlPlaneProvider(Protocol):
    """控制面查询接口，便于测试注入替身。"""

    def resources(self) -> dict[str, Any]:
        """读取可见 Bucket 与 S3 凭据摘要。"""
        ...

    def auth_context(
        self, *, access_key: str, bucket: str = "", method: str = "", canonical_uri: str = ""
    ) -> dict[str, Any]:
        """按请求获取鉴权上下文（含明文 ``secret_key``）。"""
        ...


class ControlPlaneClient:
    """基于 :class:`WebApiClient` 的实时控制面客户端。

    :param client: 已携带 API Key 的 Web 客户端。
    """

    def __init__(self, client: WebApiClient) -> None:
        self._client = client

    def resources(self) -> dict[str, Any]:
        """读取可见 Bucket 与 S3 凭据摘要。"""
        return dict(self._client.request("GET", PATH_S3_RESOURCES) or {})

    def auth_context(
        self, *, access_key: str, bucket: str = "", method: str = "", canonical_uri: str = ""
    ) -> dict[str, Any]:
        """按请求获取鉴权上下文。

        :raises CliError: 凭据无效/已吊销、Bucket 不存在/停用或越权时抛出，
            由调用方映射为标准 S3 错误。
        """
        return dict(
            self._client.request(
                "POST",
                PATH_S3_AUTH_CONTEXT,
                json={
                    "access_key": access_key,
                    "bucket": bucket,
                    "method": method,
                    "canonical_uri": canonical_uri,
                },
            )
            or {}
        )

    def close(self) -> None:
        """关闭底层 HTTP 客户端。"""
        self._client.close()
