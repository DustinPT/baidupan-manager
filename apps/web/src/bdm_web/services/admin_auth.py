"""管理员认证服务（需求 3.1）。

负责首次初始化、登录校验、密码修改与会话失效联动。登录失败实施频率限制，
所有认证行为写入审计日志。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from bdm_core.errors import ApiCode, BdmError
from bdm_core.security import hash_password, verify_password
from bdm_core.timeutil import utcnow
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.models import AdminUser
from bdm_web.ratelimit import SlidingWindowLimiter
from bdm_web.services import audit

# 密码最小长度
MIN_PASSWORD_LENGTH = 8


def _validate_password(password: str) -> None:
    """校验密码强度下限。"""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise BdmError(
            ApiCode.PARAMETER_ERROR, f"密码长度不得少于 {MIN_PASSWORD_LENGTH} 位"
        )


def count_admins(db: OrmSession) -> int:
    """返回管理员数量。"""
    return int(db.scalar(select(func.count()).select_from(AdminUser)) or 0)


def has_admin(db: OrmSession) -> bool:
    """是否已存在管理员账户。"""
    return count_admins(db) > 0


def get_admin(db: OrmSession) -> AdminUser | None:
    """获取唯一管理员账户。"""
    return db.scalar(select(AdminUser).order_by(AdminUser.id).limit(1))


def create_admin(db: OrmSession, username: str, password: str) -> AdminUser:
    """创建管理员账户（不校验唯一性，由调用方保证）。"""
    _validate_password(password)
    admin = AdminUser(username=username.strip(), password_hash=hash_password(password))
    db.add(admin)
    db.flush()
    return admin


def ensure_initial_admin(
    db: OrmSession, username: str, password: str
) -> AdminUser | None:
    """按环境变量在首次启动时初始化管理员（需求 3.1.1）。

    系统不内置默认账号或密码；仅当数据库无管理员且提供了初始化凭证时创建。

    :return: 新创建的管理员；未创建时返回 None。
    """
    if not username or not password:
        return None
    if has_admin(db):
        return None
    return create_admin(db, username, password)


def authenticate(
    db: OrmSession,
    *,
    username: str,
    password: str,
    ip: str,
    limiter: SlidingWindowLimiter,
) -> AdminUser:
    """校验管理员用户名与密码。

    :raises BdmError: 限流、凭证错误或账户不存在时抛出。
    """
    limit_key = f"{ip}:{username.strip().lower()}"
    if not limiter.allow(limit_key):
        retry_after = limiter.retry_after(limit_key)
        audit.record(
            db,
            event=AuditEvent.ADMIN_LOGIN_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=username,
            result=AuditResult.FAILURE,
            error_code=str(int(ApiCode.RATE_LIMITED)),
            message="登录尝试过于频繁",
            ip=ip,
            detail={"retry_after": retry_after},
        )
        raise BdmError(ApiCode.RATE_LIMITED, "登录尝试过于频繁，请稍后再试")

    admin = db.scalar(select(AdminUser).where(AdminUser.username == username.strip()))
    if admin is None or not verify_password(password, admin.password_hash):
        audit.record(
            db,
            event=AuditEvent.ADMIN_LOGIN_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=username,
            result=AuditResult.FAILURE,
            error_code=str(int(ApiCode.UNAUTHENTICATED)),
            message="用户名或密码错误",
            ip=ip,
        )
        raise BdmError(ApiCode.UNAUTHENTICATED, "用户名或密码错误")

    limiter.reset(limit_key)
    return admin


def change_password(
    db: OrmSession,
    admin: AdminUser,
    *,
    old_password: str,
    new_password: str,
    ip: str = "",
) -> None:
    """修改管理员密码，并使已有会话失效（需求 3.1.2）。"""
    if not verify_password(old_password, admin.password_hash):
        raise BdmError(ApiCode.UNAUTHENTICATED, "原密码不正确")
    _validate_password(new_password)
    admin.password_hash = hash_password(new_password)
    admin.password_changed_at = utcnow()
    db.flush()
    audit.record(
        db,
        event=AuditEvent.ADMIN_PASSWORD_CHANGED,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="管理员修改密码",
        ip=ip,
    )
