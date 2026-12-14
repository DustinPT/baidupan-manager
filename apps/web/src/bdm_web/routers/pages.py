"""Web 管理页面路由（需求 13）。

页面仅覆盖百度账号授权状态、Token 状态与 CLI 设备管理，不提供网盘文件浏览。
所有页面均要求管理员已登录，未登录时跳转登录页。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from bdm_core.errors import BdmError
from bdm_web.deps import DbSession, SessionsDep, resolve_session
from bdm_web.enums import AUDIT_EVENT_LABELS, ActorType, AuditEvent, AuditResult
from bdm_web.middleware import client_ip
from bdm_web.models import AdminUser, AuditLog, WebSession
from bdm_web.services import admin_auth, audit, security_boundary
from bdm_web.services.overview import build_overview
from bdm_web.templating import render

router = APIRouter(tags=["pages"], include_in_schema=False)


def _page_session(
    request: Request, db: DbSession, sessions: SessionsDep
) -> tuple[AdminUser, WebSession] | None:
    """解析当前登录管理员，未登录返回 None。"""
    session = resolve_session(request, db, sessions)
    if session is None:
        return None
    admin = db.get(AdminUser, session.admin_id)
    if admin is None:
        return None
    return admin, session


def _base_context(admin: AdminUser, session: WebSession, active: str) -> dict:
    """构造页面通用上下文。"""
    return {
        "current_admin": admin.username,
        "csrf_token": session.csrf_token,
        "active": active,
    }


@router.get("/")
def index_page(request: Request, db: DbSession, sessions: SessionsDep) -> object:
    """控制台首页。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    overview = build_overview(db, has_admin=True)
    context = _base_context(admin, session, "home")
    context["overview"] = overview
    return render(request, "index.html", context)


@router.get("/account")
def account_page(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    message: str = "",
    error: str = "",
) -> object:
    """百度账号管理页面。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    overview = build_overview(db, has_admin=True)
    context = _base_context(admin, session, "account")
    context["overview"] = overview
    context["security_boundary"] = security_boundary.get_state(db)
    if message:
        context["message"] = message
    if error:
        context["error"] = error
    return render(request, "account.html", context)


@router.get("/logs")
def logs_page(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    event_type: str = "",
    result: str = "",
    start: str = "",
    end: str = "",
) -> object:
    """系统日志页面（需求 13.4：支持按时间、类型、状态筛选）。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    query = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(200)
    if event_type:
        query = query.where(AuditLog.event_type == event_type)
    if result:
        query = query.where(AuditLog.result == result)
    begin = _parse_date(start)
    if begin is not None:
        query = query.where(AuditLog.created_at >= datetime.combine(begin, time.min))
    finish = _parse_date(end)
    if finish is not None:
        # 结束日期按当天 24:00 处理，保证包含结束日全天
        next_day = datetime.combine(finish + timedelta(days=1), time.min)
        query = query.where(AuditLog.created_at < next_day)
    logs = list(db.scalars(query))

    context = _base_context(admin, session, "logs")
    context["logs"] = logs
    context["event_types"] = list(AUDIT_EVENT_LABELS.items())
    context["filters"] = {
        "event_type": event_type,
        "result": result,
        "start": start,
        "end": end,
    }
    return render(request, "logs.html", context)


def _parse_date(raw: str) -> date | None:
    """解析 ``YYYY-MM-DD`` 形式的筛选日期，非法或空值返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


@router.post("/account/password")
async def change_password_submit(
    request: Request, db: DbSession, sessions: SessionsDep
) -> object:
    """修改密码表单处理；成功后注销全部会话并跳转登录页。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_token = form.get("csrf_token")
    if not sessions.verify_csrf(session, csrf_token if isinstance(csrf_token, str) else None):
        return render(
            request,
            "account.html",
            {
                **_base_context(admin, session, "account"),
                "overview": build_overview(db, has_admin=True),
                "error": "CSRF 校验失败，请刷新页面后重试",
            },
        )

    old_password = str(form.get("old_password", ""))
    new_password = str(form.get("new_password", ""))
    confirm = str(form.get("confirm_password", ""))
    if new_password != confirm:
        return render(
            request,
            "account.html",
            {
                **_base_context(admin, session, "account"),
                "overview": build_overview(db, has_admin=True),
                "error": "两次输入的新密码不一致",
            },
        )

    try:
        admin_auth.change_password(
            db,
            admin,
            old_password=old_password,
            new_password=new_password,
            ip=client_ip(request.scope),
        )
    except BdmError as exc:
        return render(
            request,
            "account.html",
            {
                **_base_context(admin, session, "account"),
                "overview": build_overview(db, has_admin=True),
                "error": exc.message,
            },
        )

    sessions.revoke_all(db, admin.id)
    audit.record(
        db,
        event=AuditEvent.ADMIN_SESSIONS_REVOKED,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="修改密码后注销全部会话",
        ip=client_ip(request.scope),
    )
    db.commit()

    response = RedirectResponse("/login", status_code=303)
    sessions.clear_cookie(response)
    return response
