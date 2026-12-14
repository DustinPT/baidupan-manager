"""审计日志服务（需求 3.5）。

所有审计写入都经过 :func:`record`，自动附加 Request ID 与时间戳，
并确保不写入任何明文凭证。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session as OrmSession

from bdm_web.context import get_request_id
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.models import AuditLog

# 审计明细中禁止出现的敏感字段名
_FORBIDDEN_DETAIL_KEYS = {
    "access_token",
    "refresh_token",
    "token",
    "api_key",
    "secret",
    "app_secret",
    "secret_key",
    "code",
    "password",
}


def _sanitize_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    """剔除明细中的敏感字段，避免凭证泄漏进审计表。"""
    if not detail:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in detail.items():
        if key.lower() in _FORBIDDEN_DETAIL_KEYS:
            continue
        cleaned[str(key)] = value
    return cleaned


def record(
    db: OrmSession,
    *,
    event: AuditEvent,
    actor_type: ActorType,
    result: AuditResult,
    actor_id: str = "",
    message: str = "",
    error_code: str = "",
    ip: str = "",
    detail: dict[str, Any] | None = None,
) -> AuditLog:
    """写入一条审计日志。

    :return: 已加入会话的 :class:`AuditLog` 实例（由调用方提交）。
    """
    entry = AuditLog(
        event_type=event.value,
        actor_type=actor_type.value,
        actor_id=actor_id,
        result=result.value,
        message=message,
        error_code=error_code,
        ip=ip,
        request_id=get_request_id(),
        detail=_sanitize_detail(detail),
    )
    db.add(entry)
    db.flush()
    return entry
