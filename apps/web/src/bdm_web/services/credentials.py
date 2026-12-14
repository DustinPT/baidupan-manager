"""百度凭证读写服务（需求 3.2.4、3.2.5、3.2.6）。

负责账号与凭证的查询、敏感字段加解密、Token 原子更新、账号信息同步与
授权目录保存。所有敏感字段在数据库中均以密文形式保存。
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.orm import Session as OrmSession

from bdm_baidu.oauth import TokenBundle
from bdm_baidu.user import BaiduUserInfo
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import seconds_from_now, utcnow
from bdm_web.enums import CredentialStatus, RotationStatus
from bdm_web.models import AuthorizedPath, BaiduAccount, BaiduCredential


def get_account(db: OrmSession) -> BaiduAccount | None:
    """获取当前绑定的百度账号。"""
    return db.scalar(select(BaiduAccount).order_by(BaiduAccount.id).limit(1))


def get_credential(db: OrmSession, account_id: int) -> BaiduCredential | None:
    """获取指定账号的百度凭证。"""
    return db.scalar(select(BaiduCredential).where(BaiduCredential.account_id == account_id))


def decrypt_access_token(cipher: CredentialCipher, credential: BaiduCredential) -> str:
    """解密 Access Token。"""
    if not credential.access_token_enc:
        raise BdmError(ApiCode.TOKEN_UNAVAILABLE, "尚未获取百度 Access Token")
    return cipher.decrypt(credential.access_token_enc)


def decrypt_refresh_token(cipher: CredentialCipher, credential: BaiduCredential) -> str:
    """解密 Refresh Token。"""
    if not credential.refresh_token_enc:
        raise BdmError(ApiCode.CREDENTIAL_ERROR, "缺少百度 Refresh Token，请重新授权")
    return cipher.decrypt(credential.refresh_token_enc)


def get_or_create_account(db: OrmSession, uk: str) -> BaiduAccount:
    """按 UK 获取或创建百度账号记录。"""
    account = db.scalar(select(BaiduAccount).where(BaiduAccount.uk == uk))
    if account is None:
        account = BaiduAccount(uk=uk)
        db.add(account)
        db.flush()
    return account


def sync_account_info(db: OrmSession, account: BaiduAccount, info: BaiduUserInfo) -> None:
    """同步百度账号基本信息。"""
    account.baidu_name = info.baidu_name or account.baidu_name
    if info.uk:
        account.uk = info.uk
    account.updated_at = utcnow()
    db.flush()


def store_token_bundle(
    db: OrmSession,
    cipher: CredentialCipher,
    *,
    account: BaiduAccount,
    bundle: TokenBundle,
    requested_scope: str,
    refresh_ahead_seconds: int,
    bump_version: bool = False,
) -> BaiduCredential:
    """原子写入 Token 凭证。

    只有在校验通过后才整体更新，避免出现凭证部分更新（需求 3.3.1）。

    :param bump_version: 是否递增全局 Token 版本（设备撤销触发的全局轮换）。
    """
    credential = get_credential(db, account.id)
    if credential is None:
        credential = BaiduCredential(account_id=account.id)
        db.add(credential)
        db.flush()

    credential.access_token_enc = cipher.encrypt(bundle.access_token)
    if bundle.refresh_token:
        credential.refresh_token_enc = cipher.encrypt(bundle.refresh_token)
    credential.expires_in = bundle.expires_in
    credential.expires_at = seconds_from_now(bundle.expires_in)
    credential.scope = bundle.scope or credential.scope
    credential.requested_scope = requested_scope or credential.requested_scope
    credential.status = CredentialStatus.ACTIVE.value
    credential.last_refreshed_at = utcnow()
    credential.last_refresh_error = ""
    credential.refresh_failure_count = 0
    credential.next_refresh_at = seconds_from_now(
        max(1, bundle.expires_in - refresh_ahead_seconds)
    )
    if bundle.session_key:
        credential.rotation_status = RotationStatus.IDLE.value
    if bump_version:
        credential.token_version += 1
        credential.rotation_status = RotationStatus.COMPLETED.value
    db.flush()
    return credential


def sync_authorized_paths(db: OrmSession, account_id: int, paths: list[str]) -> None:
    """更新授权目录列表（需求 3.2.6）。

    传空列表时表示本次响应未返回目录信息，此时保留原有记录，避免误清空。
    """
    if not paths:
        return
    db.execute(delete(AuthorizedPath).where(AuthorizedPath.account_id == account_id))
    db.flush()
    seen: set[str] = set()
    for path in paths:
        normalized = path if path.startswith("/") else f"/{path}"
        if normalized in seen:
            continue
        seen.add(normalized)
        db.add(AuthorizedPath(account_id=account_id, path=normalized))
    db.flush()


def list_authorized_paths(db: OrmSession, account_id: int) -> list[str]:
    """返回授权目录列表。"""
    return list(
        db.scalars(
            select(AuthorizedPath.path)
            .where(AuthorizedPath.account_id == account_id)
            .order_by(AuthorizedPath.path)
        )
    )


def mark_refresh_required(db: OrmSession, credential: BaiduCredential, reason: str) -> None:
    """标记凭证需要重新授权。"""
    credential.status = CredentialStatus.REFRESH_REQUIRED.value
    credential.last_refresh_error = reason
    db.flush()


def unbind_account(db: OrmSession, account: BaiduAccount) -> None:
    """解除本地账号绑定（不撤销百度侧授权）。"""
    db.execute(delete(AuthorizedPath).where(AuthorizedPath.account_id == account.id))
    db.execute(delete(BaiduCredential).where(BaiduCredential.account_id == account.id))
    db.delete(account)
    db.flush()
