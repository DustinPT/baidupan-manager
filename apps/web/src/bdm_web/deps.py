"""FastAPI 依赖项。

集中提供数据库会话、配置、会话管理器、加密器与认证依赖，避免各路由重复解析。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session as OrmSession

from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_web.db import get_db
from bdm_web.models import AdminUser, WebSession
from bdm_web.websecurity import CSRF_FIELD, CSRF_HEADER, SESSION_COOKIE, SessionManager

DbSession = Annotated[OrmSession, Depends(get_db)]


def get_settings(request: Request) -> Settings:
    """获取应用配置。"""
    return request.app.state.settings


def get_sessions(request: Request) -> SessionManager:
    """获取管理员会话管理器。"""
    return request.app.state.sessions


def get_cipher(request: Request) -> CredentialCipher:
    """获取凭证加解密器。"""
    return request.app.state.cipher


def get_resources(request: Request):
    """获取应用级共享资源集合（限流器、调度器、百度客户端工厂等）。"""
    return request.app.state


SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionsDep = Annotated[SessionManager, Depends(get_sessions)]
CipherDep = Annotated[CredentialCipher, Depends(get_cipher)]
ResourcesDep = Annotated[object, Depends(get_resources)]


def resolve_session(
    request: Request, db: OrmSession, sessions: SessionManager
) -> WebSession | None:
    """从 Cookie 解析当前管理员会话，无有效会话时返回 None。"""
    cookie = request.cookies.get(SESSION_COOKIE)
    return sessions.resolve(db, cookie)


def current_session(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
) -> WebSession:
    """要求已登录，返回当前会话。

    :raises BdmError: 未登录或会话过期时抛出。
    """
    session = resolve_session(request, db, sessions)
    if session is None:
        raise BdmError(ApiCode.UNAUTHENTICATED, "未登录或会话已过期")
    return session


def current_admin(
    db: DbSession,
    session: Annotated[WebSession, Depends(current_session)],
) -> AdminUser:
    """要求已登录，返回当前管理员账户。"""
    admin = db.get(AdminUser, session.admin_id)
    if admin is None:
        raise BdmError(ApiCode.UNAUTHENTICATED, "账户不存在")
    return admin


async def require_csrf(
    request: Request,
    session: Annotated[WebSession, Depends(current_session)],
    sessions: SessionsDep,
) -> None:
    """校验 CSRF Token（请求头优先，其次表单字段）。

    :raises BdmError: 校验失败时抛出。
    """
    token = request.headers.get(CSRF_HEADER)
    if not token:
        content_type = request.headers.get("content-type", "")
        is_form = (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
        )
        if is_form:
            form = await request.form()
            value = form.get(CSRF_FIELD)
            token = value if isinstance(value, str) else None
    if not sessions.verify_csrf(session, token):
        raise BdmError(ApiCode.CSRF_FAILED, "CSRF 校验失败，请刷新页面后重试")


CurrentSession = Annotated[WebSession, Depends(current_session)]
CurrentAdmin = Annotated[AdminUser, Depends(current_admin)]
CsrfProtected = Annotated[None, Depends(require_csrf)]
