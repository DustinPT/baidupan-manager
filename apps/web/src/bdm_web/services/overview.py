"""控制台概览数据聚合（需求 13.1）。

汇总百度账号授权状态、Token 版本与剩余有效期、授权目录、最近续期结果与
已授权设备数量，供首页展示。所有输出均不含完整凭证。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from bdm_core.timeutil import epoch_seconds, utcnow
from bdm_web.enums import CredentialStatus, DeviceStatus
from bdm_web.models import AuthorizedPath, BaiduAccount, BaiduCredential, CliDevice


@dataclass(slots=True)
class Overview:
    """首页概览数据。"""

    has_admin: bool = False
    baidu_name: str = ""
    uk: str = ""
    authorized: bool = False
    credential_status: str = ""
    scope: str = ""
    requested_scope: str = ""
    authorized_paths: list[str] = field(default_factory=list)
    token_version: int = 0
    expires_at: datetime | None = None
    remaining_seconds: int = 0
    last_refreshed_at: datetime | None = None
    last_refresh_error: str = ""
    refresh_failure_count: int = 0
    active_device_count: int = 0
    revoked_device_count: int = 0
    rotation_status: str = ""

    @property
    def token_near_expiry(self) -> bool:
        """Access Token 是否即将过期（5 分钟内）。"""
        return 0 < self.remaining_seconds <= 300


def _current_account(db: OrmSession) -> BaiduAccount | None:
    return db.scalar(select(BaiduAccount).order_by(BaiduAccount.id).limit(1))


def build_overview(db: OrmSession, *, has_admin: bool) -> Overview:
    """聚合首页所需数据。"""
    overview = Overview(has_admin=has_admin)

    account = _current_account(db)
    if account is None:
        return overview

    overview.baidu_name = account.baidu_name
    overview.uk = account.uk

    credential = db.scalar(
        select(BaiduCredential).where(BaiduCredential.account_id == account.id)
    )
    if credential is not None:
        overview.authorized = bool(credential.access_token_enc)
        overview.credential_status = credential.status
        overview.scope = credential.scope
        overview.requested_scope = credential.requested_scope
        overview.token_version = credential.token_version
        overview.expires_at = credential.expires_at
        overview.last_refreshed_at = credential.last_refreshed_at
        overview.last_refresh_error = credential.last_refresh_error
        overview.refresh_failure_count = credential.refresh_failure_count
        overview.rotation_status = credential.rotation_status
        if credential.expires_at is not None:
            overview.remaining_seconds = max(
                0, epoch_seconds(credential.expires_at) - epoch_seconds(utcnow())
            )

    overview.authorized_paths = list(
        db.scalars(
            select(AuthorizedPath.path)
            .where(AuthorizedPath.account_id == account.id)
            .order_by(AuthorizedPath.path)
        )
    )

    overview.active_device_count = int(
        db.scalar(
            select(func.count())
            .select_from(CliDevice)
            .where(CliDevice.status == DeviceStatus.ACTIVE.value)
        )
        or 0
    )
    overview.revoked_device_count = int(
        db.scalar(
            select(func.count())
            .select_from(CliDevice)
            .where(CliDevice.status == DeviceStatus.REVOKED.value)
        )
        or 0
    )
    return overview


def credential_near_expiry(credential: BaiduCredential, ahead_seconds: int) -> bool:
    """判断凭证是否进入续期窗口。"""
    if credential.expires_at is None:
        return False
    return epoch_seconds(credential.expires_at) - epoch_seconds(utcnow()) <= ahead_seconds


def credential_is_healthy(credential: BaiduCredential | None) -> bool:
    """凭证是否处于可用状态。"""
    return credential is not None and credential.status == CredentialStatus.ACTIVE.value
