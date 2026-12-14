"""统一 API 响应（需求 9.4）。

统一响应体结构::

    {"success": true, "code": 0, "message": "success", "data": {}, "request_id": "..."}

所有 CLI 接口与管理员 JSON 接口均通过 :func:`ok` / :func:`fail` 构造响应，
并统一附加禁止缓存响应头。
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from bdm_core.errors import ApiCode, BdmError
from bdm_web.context import get_request_id

# 敏感响应禁止缓存（需求 4.6、9.4）
NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def envelope(
    *,
    success: bool,
    code: int,
    message: str,
    data: Any = None,
    request_id: str = "",
) -> dict[str, Any]:
    """构造统一响应体字典。"""
    return {
        "success": success,
        "code": code,
        "message": message,
        "data": data if data is not None else {},
        "request_id": request_id or get_request_id(),
    }


def ok(data: Any = None, *, message: str = "success", no_store: bool = True) -> JSONResponse:
    """返回成功响应。"""
    headers = dict(NO_STORE_HEADERS) if no_store else {}
    return JSONResponse(
        status_code=200,
        content=envelope(success=True, code=int(ApiCode.OK), message=message, data=data),
        headers=headers,
    )


def fail(
    code: ApiCode,
    message: str,
    *,
    data: Any = None,
    http_status: int | None = None,
) -> JSONResponse:
    """返回失败响应。"""
    status = http_status if http_status is not None else _http_status(code)
    return JSONResponse(
        status_code=status,
        content=envelope(
            success=False, code=int(code), message=message, data=data
        ),
        headers=dict(NO_STORE_HEADERS),
    )


def fail_from_error(error: BdmError, *, data: Any = None) -> JSONResponse:
    """根据业务异常构造失败响应。"""
    return fail(error.code, error.message, data=data, http_status=error.http_status)


def _http_status(code: ApiCode) -> int:
    """根据业务错误码推导 HTTP 状态码。"""
    return BdmError(code, "").http_status
