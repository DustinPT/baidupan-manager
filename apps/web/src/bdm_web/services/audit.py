"""审计日志服务（需求 3.5）。

所有审计写入都经过 :func:`record`，自动附加 Request ID 与时间戳，
并确保不写入任何明文凭证。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from bdm_web.context import get_request_id
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.models import AuditLog
from bdm_web.pagination import DEFAULT_PAGE_SIZE, Page, paginate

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


def list_logs_page(
    db: OrmSession,
    *,
    event_type: str = "",
    result: str = "",
    start: date | None = None,
    end: date | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list[AuditLog], Page]:
    """按条件分页查询审计日志（时间倒序）。

    :param event_type: 事件类型筛选；空值表示不限。
    :param result: 结果筛选（success/failure）；空值表示不限。
    :param start: 起始日期（含当天 ``00:00``）。
    :param end: 结束日期（含当天 ``23:59:59``）。
    """
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    if event_type:
        stmt = stmt.where(AuditLog.event_type == event_type)
    if result:
        stmt = stmt.where(AuditLog.result == result)
    if start is not None:
        stmt = stmt.where(AuditLog.created_at >= datetime.combine(start, time.min))
    if end is not None:
        # 结束日期按当天 24:00 处理，保证包含结束日全天
        next_day = datetime.combine(end + timedelta(days=1), time.min)
        stmt = stmt.where(AuditLog.created_at < next_day)
    return paginate(db, stmt, page=page, page_size=page_size)
