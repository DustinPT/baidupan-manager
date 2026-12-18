"""百度 OAuth 授权会话与 Code 兑换（需求 3.2.2、3.2.3、3.2.5、9.2）。

授权流程分三步：

1. 管理员发起授权：服务端生成一次性的 ``state`` 并落库为待处理的授权会话。
2. 百度回调：按 ``state`` 取回会话，校验其存在性、有效期与一次性消费状态。
3. Code 兑换：在服务端完成 ``code`` 兑换、账号信息同步与凭证加密落库。

``state`` 与 ``code`` 均为一次性凭证，任何一次使用都会立即消费对应会话，避免重放。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from bdm_baidu.oauth import TokenBundle
from bdm_baidu.user import BaiduUserInfo
from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.security import generate_state
from bdm_core.timeutil import utcnow
from bdm_web.enums import OAuthSessionStatus
from bdm_web.models import AdminUser, BaiduOAuthSession
from bdm_web.services import credentials


@dataclass(slots=True)
class AuthorizationOutcome:
    """一次成功授权的结果摘要（不含任何凭证明文）。"""

    account_id: int
    uk: str
    baidu_name: str
    token_version: int
    authorized_paths: list[str] = field(default_factory=list)


def create_session(
    db: OrmSession,
    *,
    admin: AdminUser,
    redirect_uri: str,
    ttl_seconds: int,
) -> BaiduOAuthSession:
    """创建一次性的百度授权会话并返回。

    :param admin: 发起授权的管理员账户。
    :param redirect_uri: 本次授权使用的回调地址。
    :param ttl_seconds: 授权会话有效期（秒）。
    """
    session = BaiduOAuthSession(
        state=generate_state(),
        admin_id=admin.id,
        redirect_uri=redirect_uri or "",
        status=OAuthSessionStatus.PENDING.value,
        expires_at=utcnow() + timedelta(seconds=max(60, ttl_seconds)),
    )
    db.add(session)
    db.flush()
    return session


def consume_session(db: OrmSession, state: str) -> BaiduOAuthSession:
    """按 ``state`` 取回并消费授权会话。

    会话被消费后 ``consumed_at`` 非空，重复回调会因状态校验失败而拒绝。

    :raises BdmError: 会话不存在、已消费、状态异常或已过期时抛出。
    """
    if not state:
        raise BdmError(ApiCode.PARAMETER_ERROR, "缺少授权会话标识 state")

    session = db.scalar(
        select(BaiduOAuthSession).where(BaiduOAuthSession.state == state)
    )
    if session is None:
        raise BdmError(ApiCode.PARAMETER_ERROR, "授权会话不存在或已失效")
    if session.consumed_at is not None:
        raise BdmError(ApiCode.PARAMETER_ERROR, "授权会话已被使用，请重新发起授权")
    if session.status != OAuthSessionStatus.PENDING.value:
        raise BdmError(ApiCode.PARAMETER_ERROR, "授权会话状态异常，请重新发起授权")
    if session.expires_at <= utcnow():
        session.status = OAuthSessionStatus.EXPIRED.value
        session.message = "授权会话已过期"
        db.flush()
        raise BdmError(ApiCode.PARAMETER_ERROR, "授权会话已过期，请重新发起授权")

    session.consumed_at = utcnow()
    db.flush()
    return session


def mark_failed(db: OrmSession, session: BaiduOAuthSession, message: str) -> None:
    """标记授权会话失败。"""
    session.status = OAuthSessionStatus.FAILED.value
    session.message = message[:500]
    db.flush()


def mark_success(db: OrmSession, session: BaiduOAuthSession, account_id: int) -> None:
    """标记授权会话成功并关联到百度账号。"""
    session.status = OAuthSessionStatus.SUCCESS.value
    session.account_id = account_id
    db.flush()


def persist_authorization(
    db: OrmSession,
    cipher: CredentialCipher,
    settings: Settings,
    *,
    bundle: TokenBundle,
    info: BaiduUserInfo,
) -> AuthorizationOutcome:
    """将兑换得到的 Token 与账号信息原子写入数据库（需求 3.2.5、3.2.6）。

    :raises BdmError: 百度未返回账号唯一标识时抛出。
    """
    if not info.uk:
        raise BdmError(ApiCode.UPSTREAM_ERROR, "百度未返回账号唯一标识，请重试授权")

    account = credentials.get_or_create_account(db, info.uk)
    existing_credential = credentials.get_credential(db, account.id)
    credentials.sync_account_info(db, account, info)
    credential = credentials.store_token_bundle(
        db,
        cipher,
        account=account,
        bundle=bundle,
        requested_scope=settings.baidu_scope,
        refresh_ahead_seconds=settings.token_refresh_ahead,
        bump_version=existing_credential is not None,
    )
    credentials.sync_authorized_paths(db, account.id, bundle.authorized_paths)
    return AuthorizationOutcome(
        account_id=account.id,
        uk=account.uk,
        baidu_name=account.baidu_name,
        token_version=credential.token_version,
        authorized_paths=credentials.list_authorized_paths(db, account.id),
    )
