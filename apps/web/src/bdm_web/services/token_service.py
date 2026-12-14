"""百度 Token 生命周期管理（需求 3.3、3.4.3）。

关键设计：

- **刷新互斥**：通过数据库条件更新抢占刷新锁，保证同一账号同一时刻只有一个
  刷新任务；锁带过期时间，进程异常退出后不会永久占锁。
- **原子更新**：网络请求在数据库写事务之外执行，刷新成功后再以单个事务
  整体更新 Access Token、Refresh Token 与过期时间，避免凭证部分更新。
- **失败安全**：任何失败都保留原有可用凭证，仅记录错误与失败计数，
  绝不覆盖为无效状态。
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import or_, update

from bdm_baidu.errors import BaiduApiError, BaiduOAuthError
from bdm_baidu.oauth import BaiduOAuthClient
from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import get_logger
from bdm_core.timeutil import seconds_from_now, utcnow
from bdm_web import db as db_module
from bdm_web.enums import (
    ActorType,
    AuditEvent,
    AuditResult,
    CredentialStatus,
    RotationStatus,
)
from bdm_web.models import BaiduAccount, BaiduCredential
from bdm_web.services import audit, credentials
from bdm_web.services.baidu_app import build_oauth_client

logger = get_logger("bdm_web.token")

# 刷新锁的过期时间：超过该时长视为陈旧锁可被抢占
LOCK_STALE_SECONDS = 180

# 刷新失败后的退避重试：从 60 秒起指数增长，最长 30 分钟
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 1800


@dataclass(slots=True)
class RefreshOutcome:
    """一次 Token 刷新的结果。"""

    # refreshed / skipped / locked / no_credential / failed
    status: str
    message: str = ""
    token_version: int = 0
    error_code: str = ""

    @property
    def ok(self) -> bool:
        """是否属于成功或无需刷新的情况。"""
        return self.status in {"refreshed", "skipped"}


class TokenService:
    """百度 Token 刷新与轮换服务。"""

    def __init__(
        self,
        settings: Settings,
        cipher: CredentialCipher,
        *,
        oauth_factory: Callable[[], BaiduOAuthClient] | None = None,
    ) -> None:
        self.settings = settings
        self.cipher = cipher
        self._oauth_factory = oauth_factory or (lambda: build_oauth_client(settings))

    # ------------------------------------------------------------------
    # 定时入口
    # ------------------------------------------------------------------
    def refresh_if_due(self) -> RefreshOutcome:
        """定时任务入口：检查是否进入续期窗口，需要时执行刷新。"""
        with db_module.session_scope() as db:
            account = credentials.get_account(db)
            if account is None:
                return RefreshOutcome("no_credential", "尚未绑定百度账号")
            credential = credentials.get_credential(db, account.id)
            if credential is None or not credential.refresh_token_enc:
                return RefreshOutcome("no_credential", "缺少百度凭证")
            if credential.status == CredentialStatus.REFRESH_REQUIRED.value:
                return RefreshOutcome("skipped", "凭证需要重新授权")
            if not self._is_due(credential):
                return RefreshOutcome("skipped", "尚未进入续期窗口")
        return self.refresh(reason="schedule")

    def _is_due(self, credential: BaiduCredential) -> bool:
        """判断凭证是否进入续期窗口。"""
        now = utcnow()
        ahead = timedelta(seconds=self.settings.token_refresh_ahead)
        if credential.next_refresh_at is not None and credential.next_refresh_at <= now:
            return True
        if credential.expires_at is not None:
            return credential.expires_at - ahead <= now
        return False

    # ------------------------------------------------------------------
    # 刷新主流程
    # ------------------------------------------------------------------
    def refresh(self, *, reason: str = "manual", bump_version: bool = False) -> RefreshOutcome:
        """执行一次 Token 刷新。

        :param reason: 刷新原因，用于审计记录。
        :param bump_version: 是否递增全局 Token 版本（全局轮换）。
        """
        # 阶段一：抢占刷新锁并取出 Refresh Token
        with db_module.session_scope() as db:
            account = credentials.get_account(db)
            if account is None:
                return RefreshOutcome("no_credential", "尚未绑定百度账号")
            credential = credentials.get_credential(db, account.id)
            if credential is None or not credential.refresh_token_enc:
                return RefreshOutcome("no_credential", "缺少百度 Refresh Token，请重新授权")

            lock_token = secrets.token_urlsafe(16)
            if not self._acquire_lock(db, credential.id, lock_token):
                return RefreshOutcome("locked", "已有 Token 刷新任务在执行")

            account_id = account.id
            credential_id = credential.id
            try:
                refresh_token = credentials.decrypt_refresh_token(self.cipher, credential)
            except BdmError as exc:
                self._handle_failure(
                    db, credential_id, exc, reason=reason, bump_version=bump_version
                )
                self._release_lock(db, credential_id, lock_token)
                return RefreshOutcome("failed", exc.message, error_code=str(int(exc.code)))

        # 阶段二：调用百度续期接口（不持有数据库写事务）
        try:
            bundle = self._oauth_factory().refresh_access_token(refresh_token)
        except (BaiduOAuthError, BaiduApiError) as exc:
            with db_module.session_scope() as db:
                self._handle_failure(
                    db, credential_id, exc, reason=reason, bump_version=bump_version
                )
                self._release_lock(db, credential_id, lock_token)
            return RefreshOutcome("failed", exc.message, error_code=str(int(exc.code)))
        except Exception as exc:  # noqa: BLE001 - 兜底，避免调度线程崩溃
            logger.exception("Token 续期出现未预期异常：%s", exc)
            with db_module.session_scope() as db:
                self._handle_failure(
                    db,
                    credential_id,
                    BdmError(ApiCode.UPSTREAM_ERROR, "Token 续期出现未预期异常"),
                    reason=reason,
                    bump_version=bump_version,
                )
                self._release_lock(db, credential_id, lock_token)
            return RefreshOutcome("failed", "Token 续期出现未预期异常")

        # 阶段三：原子更新凭证
        with db_module.session_scope() as db:
            try:
                credential = db.get(BaiduCredential, credential_id)
                account = db.get(BaiduAccount, account_id)
                if credential is None or account is None:
                    return RefreshOutcome("no_credential", "凭证已被移除")
                credentials.store_token_bundle(
                    db,
                    self.cipher,
                    account=account,
                    bundle=bundle,
                    requested_scope=self.settings.baidu_scope,
                    refresh_ahead_seconds=self.settings.token_refresh_ahead,
                    bump_version=bump_version,
                )
                credentials.sync_authorized_paths(db, account_id, bundle.authorized_paths)
                audit.record(
                    db,
                    event=(
                        AuditEvent.TOKEN_ROTATE if bump_version else AuditEvent.TOKEN_REFRESH
                    ),
                    actor_type=ActorType.SYSTEM,
                    result=AuditResult.SUCCESS,
                    message="全局 Token 轮换成功" if bump_version else "Token 续期成功",
                    detail={"reason": reason, "token_version": credential.token_version},
                )
                version = credential.token_version
            finally:
                self._release_lock(db, credential_id, lock_token)

        return RefreshOutcome(
            "refreshed",
            "Token 轮换成功" if bump_version else "Token 续期成功",
            token_version=version,
        )

    def rotate(self, *, reason: str = "manual") -> RefreshOutcome:
        """主动轮换：刷新 Token 并递增全局版本，使旧 Access Token 失效（尽力而为）。"""
        return self.refresh(reason=reason, bump_version=True)

    # ------------------------------------------------------------------
    # 锁与失败处理
    # ------------------------------------------------------------------
    def _acquire_lock(self, db, credential_id: int, lock_token: str) -> bool:
        """抢占刷新锁，成功返回 True。"""
        stale_before = utcnow() - timedelta(seconds=LOCK_STALE_SECONDS)
        result = db.execute(
            update(BaiduCredential)
            .where(BaiduCredential.id == credential_id)
            .where(
                or_(
                    BaiduCredential.refresh_lock_token == "",
                    BaiduCredential.refresh_lock_at.is_(None),
                    BaiduCredential.refresh_lock_at < stale_before,
                )
            )
            .values(refresh_lock_token=lock_token, refresh_lock_at=utcnow())
        )
        db.flush()
        return (result.rowcount or 0) == 1

    def _release_lock(self, db, credential_id: int, lock_token: str) -> None:
        """释放刷新锁（仅释放自己持有的锁）。"""
        db.execute(
            update(BaiduCredential)
            .where(BaiduCredential.id == credential_id)
            .where(BaiduCredential.refresh_lock_token == lock_token)
            .values(refresh_lock_token="", refresh_lock_at=None)
        )
        db.flush()

    def _handle_failure(
        self,
        db,
        credential_id: int,
        error: BdmError,
        *,
        reason: str,
        bump_version: bool,
    ) -> None:
        """记录刷新失败：保留原有凭证，仅更新错误状态与计数。"""
        credential = db.get(BaiduCredential, credential_id)
        if credential is None:
            return

        credential.refresh_failure_count += 1
        credential.last_refresh_error = error.message
        if isinstance(error, BaiduOAuthError) and error.error in {
            "invalid_grant",
            "invalid_client",
        }:
            credential.status = CredentialStatus.REFRESH_REQUIRED.value
            credential.next_refresh_at = None
        else:
            credential.status = CredentialStatus.ERROR.value
            # 指数退避：失败越多重试间隔越长，避免持续冲击百度接口
            exponent = min(credential.refresh_failure_count - 1, 5)
            delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2**exponent))
            credential.next_refresh_at = seconds_from_now(delay)

        if bump_version:
            credential.rotation_status = RotationStatus.FAILED.value

        audit.record(
            db,
            event=(
                AuditEvent.TOKEN_ROTATE_FAILED if bump_version else AuditEvent.TOKEN_REFRESH_FAILED
            ),
            actor_type=ActorType.SYSTEM,
            result=AuditResult.FAILURE,
            message=error.message,
            error_code=str(int(error.code)),
            detail={
                "reason": reason,
                "failure_count": credential.refresh_failure_count,
            },
        )
        logger.warning(
            "百度 Token 刷新失败（第 %d 次）：%s", credential.refresh_failure_count, error.message
        )
