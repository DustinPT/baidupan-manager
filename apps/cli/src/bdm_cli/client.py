"""Web 服务客户端（需求 4.5、4.6、9.4）。

CLI 通过 ``X-API-Key`` 请求头调用 Web 服务的认证与 Token 接口。所有响应均按
统一响应体解析：``success`` 为真时返回 ``data``，否则依据业务错误码抛出携带
退出码的错误。网络异常统一映射为退出码 7。API Key 绝不放入 URL Query。
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx

from bdm_cli.errors import CliError
from bdm_cli.version import __version__
from bdm_core.errors import ApiCode, BdmError, ExitCode
from bdm_core.logging import get_logger

# 请求头
API_KEY_HEADER = "X-API-Key"
REQUEST_ID_HEADER = "X-Request-ID"

# CLI 面向接口路径
PATH_DEVICE = "/api/v1/cli/device"
PATH_DEVICE_REPORT = "/api/v1/cli/device/report"
PATH_BAIDU_TOKEN = "/api/v1/cli/baidu-token"

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_TRANSPORT_RETRIES = 2
RETRY_BACKOFF_BASE_SECONDS = 0.3

logger = get_logger("bdm_cli.client")


def _exit_code_for_api(code: int) -> ExitCode:
    """将 Web 业务错误码映射为 CLI 退出码。"""
    try:
        return BdmError(ApiCode(code), "").exit_code
    except ValueError:
        return ExitCode.GENERAL


class WebApiClient:
    """Web 服务 Token 服务客户端。

    :param server: Web 服务基地址，例如 ``https://example.com``。
    :param api_key: API Key，可后续通过请求参数覆盖。
    :param timeout: 请求超时秒数。
    :param client: 可注入的 httpx 客户端，便于测试。
    """

    def __init__(
        self,
        server: str,
        *,
        api_key: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        max_transport_retries: int = DEFAULT_MAX_TRANSPORT_RETRIES,
        client: httpx.Client | None = None,
    ) -> None:
        self.server = server.rstrip("/")
        self._api_key = api_key
        self._max_transport_retries = max(0, int(max_transport_retries))
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout, follow_redirects=False)
        self._base_headers = {
            "Accept": "application/json",
            "User-Agent": f"bdm-cli/{__version__}",
        }

    # ---------- 底层请求 ----------
    def request(
        self,
        method: str,
        path: str,
        *,
        api_key: str | None = None,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """发送请求并返回统一响应体中的 ``data``。"""
        key = self._api_key if api_key is None else api_key
        headers = dict(self._base_headers)
        headers[REQUEST_ID_HEADER] = uuid.uuid4().hex
        if key:
            headers[API_KEY_HEADER] = key
        url = f"{self.server}{path}"
        for attempt in range(self._max_transport_retries + 1):
            try:
                response = self._client.request(
                    method, url, headers=headers, json=json, params=params
                )
                break
            except httpx.TransportError as exc:
                if attempt < self._max_transport_retries:
                    logger.warning(
                        "Web 请求将重试（第 %d/%d 次） %s %s，原因：%s: %s",
                        attempt + 1,
                        self._max_transport_retries,
                        method,
                        path,
                        type(exc).__name__,
                        exc,
                    )
                    time.sleep(_retry_delay_seconds(attempt))
                    continue
                raise CliError(
                    "无法连接 Web 服务，请检查服务地址与网络连接",
                    exit_code=ExitCode.NETWORK,
                ) from exc
        return self._parse(response)

    def _parse(self, response: httpx.Response) -> Any:
        """解析统一响应体，失败时抛出携带退出码的错误。"""
        try:
            payload = response.json()
        except ValueError as exc:
            if response.status_code >= 400:
                raise CliError(
                    f"Web 服务返回异常（HTTP {response.status_code}）",
                    exit_code=ExitCode.NETWORK,
                ) from exc
            raise CliError("Web 服务返回内容无法解析", exit_code=ExitCode.NETWORK) from exc

        if not isinstance(payload, dict) or "success" not in payload:
            raise CliError("Web 服务返回内容格式异常", exit_code=ExitCode.NETWORK)

        if payload.get("success"):
            data = payload.get("data")
            return {} if data is None else data

        code = int(payload.get("code") or 0)
        message = str(payload.get("message") or "Web 服务请求失败")
        raise CliError(message, exit_code=_exit_code_for_api(code), api_code=code)

    # ---------- 业务接口 ----------
    def device_status(self, *, api_key: str | None = None) -> dict[str, Any]:
        """查询当前设备状态与账号基础元数据。"""
        return dict(self.request("GET", PATH_DEVICE, api_key=api_key) or {})

    def report_device(
        self,
        *,
        client_version: str,
        os_name: str,
        os_arch: str,
        api_key: str | None = None,
    ) -> dict[str, Any]:
        """上报客户端版本与操作系统信息。"""
        return dict(
            self.request(
                "POST",
                PATH_DEVICE_REPORT,
                api_key=api_key,
                json={
                    "client_version": client_version,
                    "os_name": os_name,
                    "os_arch": os_arch,
                },
            )
            or {}
        )

    def baidu_token(self, *, api_key: str | None = None) -> dict[str, Any]:
        """获取当前有效的百度 Access Token。"""
        return dict(self.request("POST", PATH_BAIDU_TOKEN, api_key=api_key) or {})

    # ---------- 生命周期 ----------
    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> WebApiClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _retry_delay_seconds(attempt: int) -> float:
    """返回第 ``attempt`` 次重试前的退避时间。"""
    return RETRY_BACKOFF_BASE_SECONDS * (2**attempt)
