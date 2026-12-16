"""S3 网关错误模型与异常处理（S3 兼容网关设计 14）。

对外统一返回标准 S3 XML 错误；对内将本地错误、CLI 登录态错误、Web 控制面
错误与百度上游错误映射为对应的 S3 错误码，保证 SDK 侧可按标准语义处理。
"""

from __future__ import annotations

import uuid
import xml.sax.saxutils as saxutils

from fastapi import FastAPI, Request
from fastapi.responses import Response

from bdm_cli.errors import CliError
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import get_logger

logger = get_logger("bdm_cli.s3_gateway")

# 请求 ID 响应头，便于与客户端日志对齐
AMZ_REQUEST_ID_HEADER = "x-amz-request-id"
XML_CONTENT_TYPE = "application/xml"


class S3Error(Exception):
    """S3 协议层错误。

    :param code: S3 错误码，例如 ``NoSuchKey``。
    :param message: 面向客户端的错误描述，不得包含任何敏感凭证。
    :param status_code: 对应的 HTTP 状态码。
    :param resource: 出错资源，通常为请求路径。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        resource: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.resource = resource


def error_xml(code: str, message: str, *, resource: str = "", request_id: str = "") -> str:
    """构造 S3 标准错误 XML。"""
    parts = [
        f"<Code>{saxutils.escape(code)}</Code>",
        f"<Message>{saxutils.escape(message)}</Message>",
    ]
    if resource:
        parts.append(f"<Resource>{saxutils.escape(resource)}</Resource>")
    if request_id:
        parts.append(f"<RequestId>{saxutils.escape(request_id)}</RequestId>")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<Error>' + "".join(parts) + "</Error>"


def error_response(error: S3Error, *, request_id: str = "") -> Response:
    """将 :class:`S3Error` 渲染为 XML 响应。"""
    return Response(
        content=error_xml(
            error.code, error.message, resource=error.resource, request_id=request_id
        ),
        status_code=error.status_code,
        media_type=XML_CONTENT_TYPE,
        headers={AMZ_REQUEST_ID_HEADER: request_id} if request_id else None,
    )


def _from_api_code(api_code: int, message: str, *, fallback: S3Error) -> S3Error:
    """按 Web 业务错误码映射 S3 错误。"""
    mapping: dict[ApiCode, tuple[str, int]] = {
        ApiCode.PARAMETER_ERROR: ("InvalidArgument", 400),
        ApiCode.UNAUTHENTICATED: ("InvalidAccessKeyId", 403),
        ApiCode.DEVICE_UNAUTHORIZED: ("InvalidAccessKeyId", 403),
        ApiCode.FORBIDDEN: ("AccessDenied", 403),
        ApiCode.NOT_FOUND: ("NoSuchBucket", 404),
        ApiCode.CONFLICT: ("BucketAlreadyExists", 409),
        ApiCode.RATE_LIMITED: ("SlowDown", 503),
        ApiCode.TOKEN_UNAVAILABLE: ("ServiceUnavailable", 503),
        ApiCode.UPSTREAM_ERROR: ("ServiceUnavailable", 503),
        ApiCode.CREDENTIAL_ERROR: ("InvalidAccessKeyId", 403),
        ApiCode.INTERNAL_ERROR: ("InternalError", 500),
    }
    try:
        code, status = mapping.get(ApiCode(api_code), (fallback.code, fallback.status_code))
    except ValueError:
        code, status = fallback.code, fallback.status_code
    return S3Error(code, message, status_code=status, resource=fallback.resource)


def to_s3_error(error: Exception, *, resource: str = "") -> S3Error:
    """将任意异常转换为 :class:`S3Error`。"""
    fallback = S3Error("InternalError", "网关内部错误", status_code=500, resource=resource)
    if isinstance(error, S3Error):
        return S3Error(
            error.code,
            error.message,
            status_code=error.status_code,
            resource=error.resource or resource,
        )
    if isinstance(error, CliError):
        if error.api_code:
            return _from_api_code(error.api_code, error.message, fallback=fallback)
        # 本地错误：未登录、无法连接 Web 服务等，属于网关自身不可用
        return S3Error("ServiceUnavailable", error.message, status_code=503, resource=resource)
    if isinstance(error, BdmError):
        return _from_api_code(int(error.code), error.message, fallback=fallback)
    return fallback


def register_exception_handlers(app: FastAPI) -> None:
    """注册统一异常处理器，保证所有错误都以 S3 XML 形式返回。"""

    @app.exception_handler(S3Error)
    async def _handle_s3_error(request: Request, exc: S3Error) -> Response:
        return error_response(exc, request_id=_request_id(request))

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> Response:
        request_id = _request_id(request)
        mapped = to_s3_error(exc, resource=request.url.path)
        logger.warning(
            "S3 请求失败 request_id=%s path=%s code=%s", request_id, request.url.path, mapped.code
        )
        return error_response(mapped, request_id=request_id)


def _request_id(request: Request) -> str:
    """返回当前请求的请求 ID，缺失时临时生成一个。"""
    existing = request.scope.get("s3_request_id")
    if isinstance(existing, str) and existing:
        return existing
    return uuid.uuid4().hex
