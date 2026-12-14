"""HTTP 中间件。

- :class:`RequestIDMiddleware`：为每个请求生成 Request ID 并写入响应头。
- :class:`SecurityHeadersMiddleware`：附加基础安全响应头（需求 11.1）。
- :class:`HttpsEnforcementMiddleware`：生产环境强制 HTTPS（需求 11.1、14.7）。
"""

from __future__ import annotations

import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bdm_web.context import reset_request_id, set_request_id

REQUEST_ID_HEADER = "X-Request-ID"

# 豁免 HTTPS 强制的路径：容器内部健康检查以明文回环地址发起，
# 若一并跳转会导致编排平台的存活探测失败。
_HTTPS_EXEMPT_PATHS = frozenset({"/healthz"})

# 基础安全响应头。CSP 保持宽松以兼容内联样式，但禁止内联脚本以外的外部脚本注入。
_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "X-XSS-Protection": "0",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
    ),
}


class RequestIDMiddleware:
    """为每个 HTTP 请求分配唯一 Request ID。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        token = set_request_id(request_id)
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            reset_request_id(token)


class SecurityHeadersMiddleware:
    """为所有响应附加基础安全头。"""

    def __init__(self, app: ASGIApp, *, enable_hsts: bool = False) -> None:
        self.app = app
        self.enable_hsts = enable_hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if self.enable_hsts:
                    headers.setdefault(
                        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
                    )
            await send(message)

        await self.app(scope, receive, send_wrapper)


class HttpsEnforcementMiddleware:
    """生产环境下强制 HTTPS。

    请求通常经反向代理以明文回环地址到达服务，因此优先依据
    ``X-Forwarded-Proto`` 判断客户端原始协议；非 HTTPS 请求将被重定向到
    对应的 HTTPS 地址，保证全站 HTTPS（需求 11.1、14.7）。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        forwarded = headers.get(b"x-forwarded-proto", b"").decode("latin-1")
        scheme = forwarded.split(",")[0].strip().lower() or str(scope.get("scheme", ""))
        path = str(scope.get("path", "/"))

        if scheme == "https" or path in _HTTPS_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        host = headers.get(b"host", b"").decode("latin-1") or str(
            scope.get("server", ("localhost", 0))[0]
        )
        location = f"https://{host}{path}"
        query = scope.get("query_string", b"").decode("latin-1")
        if query:
            location = f"{location}?{query}"
        await RedirectResponse(location, status_code=308)(scope, receive, send)


def client_ip(scope: Scope) -> str:
    """从 ASGI scope 提取客户端 IP，兼容反向代理场景。"""
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    forwarded = headers.get(b"x-forwarded-for")
    if forwarded:
        return forwarded.decode("latin-1").split(",")[0].strip()
    client: Any = scope.get("client")
    if client:
        return str(client[0])
    return ""
