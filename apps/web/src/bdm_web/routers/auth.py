"""管理员认证路由（需求 3.1）。

同时提供两类入口：

- 页面路由（表单提交 + 重定向），供 Web 管理界面使用。
- JSON API 路由，返回统一响应体，供程序化调用使用。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from bdm_core.errors import ApiCode, BdmError
from bdm_core.security import constant_time_compare
from bdm_web.deps import (
    CurrentAdmin,
    CurrentSession,
    DbSession,
    SessionsDep,
    resolve_session,
)
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.middleware import client_ip
from bdm_web.responses import NO_STORE_HEADERS, ok
from bdm_web.schemas import ChangePasswordRequest, LoginRequest
from bdm_web.services import admin_auth, audit
from bdm_web.templating import render

router = APIRouter(tags=["auth-pages"])
api = APIRouter(prefix="/api/v1/admin", tags=["admin-auth"])

SETUP_TOKEN_FIELD = "setup_token"
SETUP_TOKEN_HEADER = "X-Setup-Token"


def _setup_denied(message: str) -> HTMLResponse:
    """返回生产环境初始化入口受限提示。"""
    return HTMLResponse(message, status_code=403, headers=dict(NO_STORE_HEADERS))


def _extract_setup_token(request: Request, *, form_data: Mapping[str, Any] | None = None) -> str:
    """从请求头、表单或查询参数中提取初始化令牌。"""
    header_token = request.headers.get(SETUP_TOKEN_HEADER, "").strip()
    if header_token:
        return header_token
    if form_data is not None:
        value = form_data.get(SETUP_TOKEN_FIELD)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return request.query_params.get(SETUP_TOKEN_FIELD, "").strip()


def _setup_token_for_request(
    request: Request, *, form_data: Mapping[str, Any] | None = None
) -> str:
    """校验当前请求是否具备初始化入口访问权限。"""
    settings = request.app.state.settings
    provided = _extract_setup_token(request, form_data=form_data)
    if not settings.is_production:
        return provided

    expected = settings.setup_token.strip()
    if not expected:
        raise BdmError(
            ApiCode.FORBIDDEN,
            "生产环境已禁用匿名初始化，请先配置 BDM_SETUP_TOKEN 或使用环境变量初始化管理员账户",
        )
    if not provided or not constant_time_compare(expected, provided):
        raise BdmError(ApiCode.FORBIDDEN, "初始化令牌无效或缺失")
    return provided


# --------------------------------------------------------------------------
# 页面路由
# --------------------------------------------------------------------------
@router.get("/setup", include_in_schema=False)
def setup_page(request: Request, db: DbSession) -> object:
    """首次初始化页面；若已存在管理员则跳转登录。"""
    if admin_auth.has_admin(db):
        return RedirectResponse("/login", status_code=303)
    try:
        setup_token = _setup_token_for_request(request)
    except BdmError as exc:
        return _setup_denied(exc.message)
    return render(request, "setup.html", {"error": None, "setup_token": setup_token})


@router.post("/setup", include_in_schema=False)
async def setup_submit(request: Request, db: DbSession, sessions: SessionsDep) -> object:
    """处理初始化表单提交。"""
    if admin_auth.has_admin(db):
        return RedirectResponse("/login", status_code=303)

    form = await request.form()
    try:
        setup_token = _setup_token_for_request(request, form_data=form)
    except BdmError as exc:
        return _setup_denied(exc.message)
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    confirm = str(form.get("confirm_password", ""))
    if password != confirm:
        return render(
            request,
            "setup.html",
            {"error": "两次输入的密码不一致", "setup_token": setup_token},
        )

    try:
        admin = admin_auth.create_admin(db, username, password)
    except BdmError as exc:
        return render(request, "setup.html", {"error": exc.message, "setup_token": setup_token})

    audit.record(
        db,
        event=AuditEvent.ADMIN_LOGIN,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="初始化管理员账户",
        ip=client_ip(request.scope),
    )
    db.commit()

    session_id, _ = sessions.create(
        db, admin, ip=client_ip(request.scope), user_agent=request.headers.get("user-agent", "")
    )
    db.commit()
    response = RedirectResponse("/", status_code=303)
    sessions.apply_cookie(response, sessions.sign(session_id))
    return response


@router.get("/login", include_in_schema=False)
def login_page(request: Request, db: DbSession) -> object:
    """登录页面；若尚未初始化管理员则跳转初始化。"""
    if not admin_auth.has_admin(db):
        setup_token = _extract_setup_token(request)
        target = "/setup"
        if setup_token:
            target = f"/setup?{urlencode({SETUP_TOKEN_FIELD: setup_token})}"
        return RedirectResponse(target, status_code=303)
    return render(request, "login.html", {"error": None, "username": ""})


@router.post("/login", include_in_schema=False)
async def login_submit(request: Request, db: DbSession, sessions: SessionsDep) -> object:
    """处理登录表单提交。"""
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    ip = client_ip(request.scope)

    try:
        admin = admin_auth.authenticate(
            db,
            username=username,
            password=password,
            ip=ip,
            limiter=request.app.state.login_limiter,
        )
    except BdmError as exc:
        db.commit()
        return render(request, "login.html", {"error": exc.message, "username": username})

    session_id, _ = sessions.create(
        db, admin, ip=ip, user_agent=request.headers.get("user-agent", "")
    )
    audit.record(
        db,
        event=AuditEvent.ADMIN_LOGIN,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="管理员登录成功",
        ip=ip,
    )
    db.commit()
    response = RedirectResponse("/", status_code=303)
    sessions.apply_cookie(response, sessions.sign(session_id))
    return response


@router.post("/logout", include_in_schema=False)
async def logout_submit(request: Request, db: DbSession, sessions: SessionsDep) -> object:
    """注销当前会话并跳转登录页。"""
    session = resolve_session(request, db, sessions)
    if session is not None:
        sessions.revoke(db, session)
        audit.record(
            db,
            event=AuditEvent.ADMIN_LOGOUT,
            actor_type=ActorType.ADMIN,
            actor_id=str(session.admin_id),
            result=AuditResult.SUCCESS,
            message="管理员退出登录",
            ip=client_ip(request.scope),
        )
        db.commit()

    response = RedirectResponse("/login", status_code=303)
    sessions.clear_cookie(response)
    return response


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------
@api.post("/login", summary="管理员登录")
async def api_login(
    payload: LoginRequest,
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
) -> object:
    """以 JSON 方式登录，成功后同样下发会话 Cookie。"""
    ip = client_ip(request.scope)
    admin = admin_auth.authenticate(
        db, username=payload.username, password=payload.password, ip=ip,
        limiter=request.app.state.login_limiter,
    )
    session_id, _ = sessions.create(
        db, admin, ip=ip, user_agent=request.headers.get("user-agent", "")
    )
    audit.record(
        db,
        event=AuditEvent.ADMIN_LOGIN,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="管理员登录成功",
        ip=ip,
    )
    db.commit()
    response = ok({"username": admin.username})
    sessions.apply_cookie(response, sessions.sign(session_id))
    return response


@api.post("/logout", summary="管理员退出")
def api_logout(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    session: CurrentSession,
) -> object:
    """注销当前会话。"""
    sessions.revoke(db, session)
    audit.record(
        db,
        event=AuditEvent.ADMIN_LOGOUT,
        actor_type=ActorType.ADMIN,
        actor_id=str(session.admin_id),
        result=AuditResult.SUCCESS,
        message="管理员退出登录",
        ip=client_ip(request.scope),
    )
    db.commit()
    response = ok({"logged_out": True})
    sessions.clear_cookie(response)
    return response


@api.get("/status", summary="查询管理员状态")
def api_status(
    db: DbSession,
    session: CurrentSession,
    admin: CurrentAdmin,
) -> object:
    """返回当前管理员与初始化状态。"""
    return ok(
        {
            "initialized": True,
            "username": admin.username,
            "has_baidu_account": False,
            "csrf_token": session.csrf_token,
        }
    )


@api.post("/password", summary="修改管理员密码")
async def api_change_password(
    payload: ChangePasswordRequest,
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    admin: CurrentAdmin,
) -> object:
    """修改管理员密码，并使全部会话失效（需求 3.1.2）。"""
    admin_auth.change_password(
        db,
        admin,
        old_password=payload.old_password,
        new_password=payload.new_password,
        ip=client_ip(request.scope),
    )
    sessions.revoke_all(db, admin.id)
    db.commit()
    response = ok({"changed": True})
    sessions.clear_cookie(response)
    return response
