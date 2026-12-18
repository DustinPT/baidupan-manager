"""百度开放平台 HTTP 基础设施。

统一封装请求发送、超时、日志脱敏与网络异常转换。百度部分接口要求将
``access_token`` 放入 URL Query，因此所有日志输出都必须经过
:func:`bdm_core.logging.redact_url` 脱敏（需求 11.4）。
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from bdm_baidu.errors import BaiduApiError
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import get_logger, redact_url

logger = get_logger("bdm_baidu.http")

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})
RETRY_BACKOFF_BASE_SECONDS = 0.3
# 百度网盘 PCS/PAN 接口主机
PAN_HOST = "https://pan.baidu.com"
# 百度开放平台 OAuth 主机
OAUTH_HOST = "https://openapi.baidu.com"


class BaiduHttp:
    """对 ``httpx.Client`` 的轻量封装。"""

    def __init__(
        self,
        *,
        base_url: str = "",
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        """:param client: 可注入的 httpx 客户端，便于测试与连接复用。"""
        self.base_url = base_url.rstrip("/")
        self.max_retries = max(0, int(max_retries))
        default_headers = {"User-Agent": "bdm/0.1.0"}
        if headers:
            default_headers.update(headers)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout, headers=default_headers, follow_redirects=True
        )

    # ---------- 底层请求 ----------
    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """发送请求并返回响应，网络异常统一转换为业务错误。"""
        full_url = url if url.startswith("http") else f"{self.base_url}{url}"
        self._log(method, full_url, kwargs.get("params"))
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.request(method, full_url, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < self.max_retries:
                    self._log_retry(method, full_url, attempt, f"{type(exc).__name__}: {exc}")
                    time.sleep(_retry_delay_seconds(attempt))
                    continue
                raise BdmError(ApiCode.UPSTREAM_ERROR, "无法连接百度服务，请稍后重试") from exc
            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                self._log_retry(method, full_url, attempt, f"HTTP {response.status_code}")
                response.close()
                time.sleep(_retry_delay_seconds(attempt))
                continue
            return response
        raise BdmError(ApiCode.UPSTREAM_ERROR, "无法连接百度服务，请稍后重试")

    def _log(self, method: str, url: str, params: dict[str, Any] | None) -> None:
        """输出脱敏后的请求日志。"""
        target = httpx.URL(url)
        if params:
            target = target.copy_merge_params(params)
        logger.debug("百度请求 %s %s", method, redact_url(str(target)))

    def _log_retry(self, method: str, url: str, attempt: int, reason: str) -> None:
        """输出单次百度请求重试日志。"""
        logger.warning(
            "百度请求将重试（第 %d/%d 次） %s %s，原因：%s",
            attempt + 1,
            self.max_retries,
            method,
            redact_url(url),
            reason,
        )

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        """发送 GET 请求。"""
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        """发送 POST 请求。"""
        return self.request("POST", url, **kwargs)

    @contextmanager
    def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[httpx.Response]:
        """以流式方式发送请求，响应体不预读（需求 7.2 第 4 步）。

        供下载等大响应场景使用，调用方可边读边写，避免整文件驻留内存。
        """
        full_url = url if url.startswith("http") else f"{self.base_url}{url}"
        self._log(method, full_url, kwargs.get("params"))
        try:
            with self._client.stream(method, full_url, **kwargs) as response:
                yield response
        except httpx.HTTPError as exc:
            raise BdmError(ApiCode.UPSTREAM_ERROR, "无法连接百度服务，请稍后重试") from exc

    def close(self) -> None:
        """关闭内部持有的 HTTP 客户端。"""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> BaiduHttp:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def parse_json(response: httpx.Response, *, context: str = "百度接口") -> dict[str, Any]:
    """解析 JSON 响应体，并尽量保留百度上游返回的错误细节。"""
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if response.status_code >= 400:
        if isinstance(payload, dict) and "errno" in payload:
            # 百度部分接口会返回 HTTP 4xx，同时仍提供 errno/errmsg/request_id。
            payload.setdefault("_http_status", response.status_code)
            return payload
        raise BdmError(
            ApiCode.UPSTREAM_ERROR,
            _http_error_message(response, context=context, payload=payload),
        )
    if payload is None:
        try:
            response.json()
        except ValueError as exc:
            raise BdmError(ApiCode.UPSTREAM_ERROR, f"{context}返回内容无法解析") from exc
        raise BdmError(ApiCode.UPSTREAM_ERROR, f"{context}返回内容格式异常")
    if not isinstance(payload, dict):
        raise BdmError(ApiCode.UPSTREAM_ERROR, f"{context}返回内容格式异常")
    return payload


def _http_error_message(
    response: httpx.Response, *, context: str, payload: object | None = None
) -> str:
    """为 HTTP 错误构造尽量可读的上游错误描述。"""
    message = f"{context}返回 HTTP {response.status_code}"
    details = _http_error_details(payload if payload is not None else response.text)
    if details:
        return f"{message}（{details}）"
    return message


def _http_error_details(payload: object) -> str:
    """提取百度响应中的 errno/errmsg/request_id 或文本摘要。"""
    if isinstance(payload, dict):
        parts: list[str] = []
        errno = payload.get("errno")
        if errno not in (None, ""):
            parts.append(f"errno={errno}")
        message = payload.get("errmsg") or payload.get("error_msg") or payload.get("message")
        if message:
            parts.append(f"errmsg={message}")
        request_id = payload.get("request_id")
        if request_id:
            parts.append(f"request_id={request_id}")
        return "，".join(parts)
    if isinstance(payload, str):
        text = " ".join(payload.split())
        if text:
            return text[:200]
    return ""


def _retry_delay_seconds(attempt: int) -> float:
    """返回第 ``attempt`` 次重试前的退避时间。"""
    return RETRY_BACKOFF_BASE_SECONDS * (2**attempt)


def raise_for_errno(payload: dict[str, Any], *, context: str = "百度接口") -> None:
    """检查百度响应中的 ``errno``，非 0 时抛出 :class:`BaiduApiError`。

    部分接口不返回 ``errno``（例如 OAuth），此时直接返回。
    """
    if "errno" not in payload:
        return
    errno = int(payload.get("errno") or 0)
    if errno != 0:
        message = _errno_message(payload, context=context)
        request_id = str(payload.get("request_id") or "")
        detail: dict[str, Any] = {"context": context}
        if payload.get("_http_status"):
            detail["http_status"] = int(payload["_http_status"])
        raise BaiduApiError(errno, message, request_id=request_id, detail=detail)


def _errno_message(payload: dict[str, Any], *, context: str) -> str:
    """构造包含 errno / HTTP 状态 / request_id 的百度错误信息。"""
    errno = int(payload.get("errno") or 0)
    raw_message = str(payload.get("errmsg") or payload.get("error_msg") or "")
    request_id = str(payload.get("request_id") or "")
    http_status = payload.get("_http_status")
    if not raw_message and not http_status and not request_id:
        return ""
    parts: list[str] = []
    if http_status:
        parts.append(f"HTTP {int(http_status)}")
    parts.append(f"errno={errno}")
    if raw_message:
        parts.append(f"errmsg={raw_message}")
    if request_id:
        parts.append(f"request_id={request_id}")
    if parts:
        return f"{context}失败（{'，'.join(parts)}）"
    return ""
