"""请求上下文。

使用 :class:`contextvars.ContextVar` 在单次请求内传递 Request ID，
便于统一响应体、日志与审计记录关联同一次请求。
"""

from __future__ import annotations

import contextvars

_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("bdm_request_id", default="")


def get_request_id() -> str:
    """获取当前请求的 Request ID，无则返回空字符串。"""
    return _request_id.get()


def set_request_id(value: str) -> contextvars.Token[str]:
    """设置当前请求的 Request ID，返回可用于还原的 token。"""
    return _request_id.set(value)


def reset_request_id(token: contextvars.Token[str]) -> None:
    """还原 Request ID 上下文。"""
    _request_id.reset(token)
