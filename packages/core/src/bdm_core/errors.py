"""统一错误码与业务异常。

Web API 统一响应体中的 ``code`` 字段取自 :class:`ApiCode`，CLI 进程退出码取自
:class:`ExitCode`，二者语义与需求文档《CLI 退出码》保持一致。
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """CLI 退出码，语义见需求 8.5。"""

    SUCCESS = 0
    GENERAL = 1
    USAGE = 2
    UNAUTHENTICATED = 3
    FORBIDDEN = 4
    NOT_FOUND = 5
    CONFLICT = 6
    NETWORK = 7
    TRANSFER = 8
    CANCELLED = 9


class ApiCode(IntEnum):
    """Web API 业务错误码。"""

    OK = 0
    PARAMETER_ERROR = 40001
    UNAUTHENTICATED = 40101
    DEVICE_UNAUTHORIZED = 40102
    CSRF_FAILED = 40103
    FORBIDDEN = 40301
    NOT_FOUND = 40401
    CONFLICT = 40901
    RATE_LIMITED = 42901
    INTERNAL_ERROR = 50001
    CREDENTIAL_ERROR = 50002
    TOKEN_UNAVAILABLE = 50003
    UPSTREAM_ERROR = 50201


_HTTP_STATUS: dict[ApiCode, int] = {
    ApiCode.OK: 200,
    ApiCode.PARAMETER_ERROR: 400,
    ApiCode.UNAUTHENTICATED: 401,
    ApiCode.DEVICE_UNAUTHORIZED: 401,
    ApiCode.CSRF_FAILED: 403,
    ApiCode.FORBIDDEN: 403,
    ApiCode.NOT_FOUND: 404,
    ApiCode.CONFLICT: 409,
    ApiCode.RATE_LIMITED: 429,
    ApiCode.INTERNAL_ERROR: 500,
    ApiCode.CREDENTIAL_ERROR: 500,
    ApiCode.TOKEN_UNAVAILABLE: 503,
    ApiCode.UPSTREAM_ERROR: 502,
}

_EXIT_CODE: dict[ApiCode, ExitCode] = {
    ApiCode.OK: ExitCode.SUCCESS,
    ApiCode.PARAMETER_ERROR: ExitCode.USAGE,
    ApiCode.UNAUTHENTICATED: ExitCode.UNAUTHENTICATED,
    ApiCode.DEVICE_UNAUTHORIZED: ExitCode.UNAUTHENTICATED,
    ApiCode.CSRF_FAILED: ExitCode.FORBIDDEN,
    ApiCode.FORBIDDEN: ExitCode.FORBIDDEN,
    ApiCode.NOT_FOUND: ExitCode.NOT_FOUND,
    ApiCode.CONFLICT: ExitCode.CONFLICT,
    ApiCode.RATE_LIMITED: ExitCode.NETWORK,
    ApiCode.INTERNAL_ERROR: ExitCode.GENERAL,
    ApiCode.CREDENTIAL_ERROR: ExitCode.UNAUTHENTICATED,
    ApiCode.TOKEN_UNAVAILABLE: ExitCode.NETWORK,
    ApiCode.UPSTREAM_ERROR: ExitCode.NETWORK,
}


class BdmError(Exception):
    """统一的业务异常。

    携带业务错误码，并派生 HTTP 状态码与 CLI 退出码，保证 Web 与 CLI
    在不同入口下对同一错误给出可预期的一致行为。

    :param code: 业务错误码。
    :param message: 面向用户的错误描述，不得包含任何敏感凭证。
    :param detail: 可选的附加上下文，仅用于服务端日志，禁止放入响应体。
    """

    def __init__(self, code: ApiCode, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    @property
    def http_status(self) -> int:
        """对应的 HTTP 状态码。"""
        return _HTTP_STATUS.get(self.code, 500)

    @property
    def exit_code(self) -> ExitCode:
        """对应的 CLI 退出码。"""
        return _EXIT_CODE.get(self.code, ExitCode.GENERAL)

    def __str__(self) -> str:
        return f"[{int(self.code)}] {self.message}"
