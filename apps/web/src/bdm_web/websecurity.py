"""Web 管理员会话与 CSRF 防护（需求 3.1.2）。

会话数据保存在服务端（``web_session`` 表），Cookie 中仅保存经签名与限时的
会话 ID。Cookie 设置 HttpOnly、SameSite；生产环境强制 Secure。
"""

from __future__ import annotations

import secrets
from datetime import timedelta

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession
from starlette.responses import Response

from bdm_core.config import Settings
from bdm_core.security import constant_time_compare
from bdm_core.timeutil import utcnow
from bdm_web.models import AdminUser, WebSession

SESSION_COOKIE = "bdm_session"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"


class SessionManager:
    """管理员服务端会话管理器。"""

    def __init__(self, settings: Settings, secret_key: str) -> None:
        self.settings = settings
        self._serializer = URLSafeTimedSerializer(secret_key, salt="bdm-web-session")
        self.max_age = settings.session_max_age

    # ---------- Cookie 签名 ----------
    def sign(self, session_id: str) -> str:
        """对会话 ID 签名，得到写入 Cookie 的值。"""
        return self._serializer.dumps(session_id)

    def unsign(self, cookie_value: str) -> str | None:
        """校验并还原 Cookie 中的会话 ID，失败返回 None。"""
        try:
            return self._serializer.loads(cookie_value, max_age=self.max_age)
        except (BadSignature, SignatureExpired):
            return None

    # ---------- 会话生命周期 ----------
    def create(
        self,
        db: OrmSession,
        admin: AdminUser,
        *,
        ip: str = "",
        user_agent: str = "",
    ) -> tuple[str, WebSession]:
        """创建服务端会话，返回 ``(session_id, session)``。"""
        session_id = secrets.token_urlsafe(32)
        session = WebSession(
            session_id=session_id,
            admin_id=admin.id,
            csrf_token=secrets.token_urlsafe(32),
            ip=ip,
            user_agent=(user_agent or "")[:255],
            expires_at=utcnow() + timedelta(seconds=self.max_age),
        )
        db.add(session)
        db.flush()
        return session_id, session

    def resolve(self, db: OrmSession, cookie_value: str | None) -> WebSession | None:
        """根据 Cookie 解析出有效会话；无效或过期返回 None。"""
        if not cookie_value:
            return None
        session_id = self.unsign(cookie_value)
        if not session_id:
            return None
        session = db.scalar(select(WebSession).where(WebSession.session_id == session_id))
        if session is None or session.revoked:
            return None

        now = utcnow()
        if session.expires_at <= now:
            return None
        # 空闲超时
        if session.last_seen_at + timedelta(seconds=self.settings.session_idle_timeout) <= now:
            return None

        admin = db.get(AdminUser, session.admin_id)
        if admin is None:
            return None
        # 修改密码后使此前创建的会话全部失效
        if session.created_at < admin.password_changed_at:
            return None

        session.last_seen_at = now
        db.flush()
        return session

    def revoke(self, db: OrmSession, session: WebSession) -> None:
        """注销单个会话。"""
        session.revoked = True
        db.flush()

    def revoke_all(self, db: OrmSession, admin_id: int) -> int:
        """注销某管理员的全部会话，返回受影响行数。"""
        result = db.execute(
            update(WebSession)
            .where(WebSession.admin_id == admin_id, WebSession.revoked.is_(False))
            .values(revoked=True)
        )
        db.flush()
        # CursorResult 提供 rowcount，但基类 Result 的类型标注未包含该属性
        return int(getattr(result, "rowcount", 0) or 0)

    # ---------- CSRF ----------
    @staticmethod
    def verify_csrf(session: WebSession, token: str | None) -> bool:
        """以常量时间比较校验 CSRF Token。"""
        if not token:
            return False
        return constant_time_compare(session.csrf_token, token)

    # ---------- Cookie ----------
    def apply_cookie(self, response: Response, signed_value: str) -> None:
        """写出会话 Cookie（HttpOnly + SameSite，生产环境 Secure）。"""
        response.set_cookie(
            SESSION_COOKIE,
            signed_value,
            max_age=self.max_age,
            httponly=True,
            samesite="lax",
            secure=self.settings.is_production,
            path="/",
        )

    def clear_cookie(self, response: Response) -> None:
        """清除会话 Cookie。"""
        response.delete_cookie(SESSION_COOKIE, path="/")
