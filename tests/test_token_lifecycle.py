"""任务 3：百度 Token 生命周期（续期、轮换、互斥、退避）与安全边界测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from bdm_baidu.errors import BaiduOAuthError
from bdm_baidu.oauth import TokenBundle
from bdm_baidu.user import BaiduUserInfo
from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import utcnow
from bdm_web import db as db_module
from bdm_web.app import create_app
from bdm_web.enums import CredentialStatus, SecurityBoundary
from bdm_web.models import BaiduOAuthSession
from bdm_web.services import admin_auth, credentials, oauth_session, security_boundary
from bdm_web.services.token_service import TokenService


class _FakeRefreshClient:
    """成功续期的 OAuth 客户端替身。"""

    def __init__(self, bundle: TokenBundle) -> None:
        self._bundle = bundle

    def refresh_access_token(self, refresh_token: str) -> TokenBundle:
        return self._bundle

    def close(self) -> None:
        return None


class _FailingRefreshClient:
    """续期返回明确失效错误的替身。"""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def refresh_access_token(self, refresh_token: str) -> TokenBundle:
        raise self._error

    def close(self) -> None:
        return None


def _prepare(settings: Settings, *, due: bool = True) -> CredentialCipher:
    """初始化数据库并写入一份可续期的百度凭证。"""
    db_module.init_engine(settings)
    db_module.create_all()
    cipher = CredentialCipher(settings.encryption_key)
    with db_module.session_scope() as db:
        account = credentials.get_or_create_account(db, "999")
        credentials.sync_account_info(db, account, BaiduUserInfo(uk="999", baidu_name="用户"))
        credential = credentials.store_token_bundle(
            db,
            cipher,
            account=account,
            bundle=TokenBundle(
                access_token="old-access",
                refresh_token="old-refresh",
                expires_in=3600,
            ),
            requested_scope="basic,netdisk",
            refresh_ahead_seconds=600,
        )
        if due:
            credential.expires_at = utcnow() - timedelta(seconds=1)
            credential.next_refresh_at = utcnow() - timedelta(seconds=1)
        db.flush()
    return cipher


def test_refresh_if_due_without_account(settings: Settings) -> None:
    db_module.init_engine(settings)
    db_module.create_all()
    service = TokenService(settings, CredentialCipher(settings.encryption_key))
    outcome = service.refresh_if_due()
    assert outcome.status == "no_credential"


def test_refresh_if_due_skips_when_not_due(settings: Settings) -> None:
    cipher = _prepare(settings, due=False)
    service = TokenService(settings, cipher)
    outcome = service.refresh_if_due()
    assert outcome.status == "skipped"


def test_refresh_updates_tokens_atomically(settings: Settings) -> None:
    cipher = _prepare(settings)
    bundle = TokenBundle(
        access_token="new-access", refresh_token="new-refresh", expires_in=3600
    )
    service = TokenService(settings, cipher, oauth_factory=lambda: _FakeRefreshClient(bundle))

    outcome = service.refresh(reason="test")
    assert outcome.status == "refreshed"
    assert outcome.token_version == 1

    with db_module.session_scope() as db:
        account = credentials.get_account(db)
        credential = credentials.get_credential(db, account.id)
        assert cipher.decrypt(credential.access_token_enc) == "new-access"
        assert cipher.decrypt(credential.refresh_token_enc) == "new-refresh"
        assert credential.status == CredentialStatus.ACTIVE.value
        assert credential.refresh_failure_count == 0
        # 刷新锁应已释放
        assert credential.refresh_lock_token == ""


def test_rotate_bumps_global_version(settings: Settings) -> None:
    cipher = _prepare(settings)
    bundle = TokenBundle(
        access_token="rotated-access", refresh_token="rotated-refresh", expires_in=3600
    )
    service = TokenService(settings, cipher, oauth_factory=lambda: _FakeRefreshClient(bundle))

    outcome = service.rotate(reason="test")
    assert outcome.status == "refreshed"
    assert outcome.token_version == 2

    with db_module.session_scope() as db:
        account = credentials.get_account(db)
        credential = credentials.get_credential(db, account.id)
        assert credential.token_version == 2


def test_refresh_failure_keeps_credentials_and_requires_reauth(settings: Settings) -> None:
    cipher = _prepare(settings)
    error = BaiduOAuthError("invalid_grant", "授权已失效，请重新授权")
    service = TokenService(settings, cipher, oauth_factory=lambda: _FailingRefreshClient(error))

    outcome = service.refresh(reason="test")
    assert outcome.status == "failed"

    with db_module.session_scope() as db:
        account = credentials.get_account(db)
        credential = credentials.get_credential(db, account.id)
        # 原凭证必须保留，供后续排查与手动恢复
        assert cipher.decrypt(credential.access_token_enc) == "old-access"
        assert credential.status == CredentialStatus.REFRESH_REQUIRED.value
        assert credential.refresh_failure_count == 1
        assert credential.next_refresh_at is None


def test_refresh_failure_backoff_for_transient_error(settings: Settings) -> None:
    cipher = _prepare(settings)
    error = BdmError(ApiCode.UPSTREAM_ERROR, "无法连接百度服务")
    service = TokenService(settings, cipher, oauth_factory=lambda: _FailingRefreshClient(error))

    outcome = service.refresh(reason="test")
    assert outcome.status == "failed"

    with db_module.session_scope() as db:
        account = credentials.get_account(db)
        credential = credentials.get_credential(db, account.id)
        assert credential.status == CredentialStatus.ERROR.value
        # 瞬时错误应安排退避重试
        assert credential.next_refresh_at is not None
        assert credential.next_refresh_at > utcnow()


def test_consume_session_rejects_reuse(settings: Settings) -> None:
    db_module.init_engine(settings)
    db_module.create_all()
    with db_module.session_scope() as db:
        admin = admin_auth.create_admin(db, "admin", "admin-password-123")
        created = oauth_session.create_session(
            db, admin=admin, redirect_uri="http://testserver/cb", ttl_seconds=600
        )
        state = created.state
        oauth_session.consume_session(db, state)

    with db_module.session_scope() as db, pytest.raises(BdmError):
        oauth_session.consume_session(db, state)


def test_consume_session_rejects_expired(settings: Settings) -> None:
    db_module.init_engine(settings)
    db_module.create_all()
    with db_module.session_scope() as db:
        admin = admin_auth.create_admin(db, "admin", "admin-password-123")
        created = oauth_session.create_session(
            db, admin=admin, redirect_uri="http://testserver/cb", ttl_seconds=600
        )
        created.expires_at = utcnow() - timedelta(seconds=1)
        state = created.state
        db.flush()

    with db_module.session_scope() as db, pytest.raises(BdmError):
        oauth_session.consume_session(db, state)

    with db_module.session_scope() as db:
        row = db.scalar(select(BaiduOAuthSession).where(BaiduOAuthSession.state == state))
        assert row is not None
        assert row.expires_at < utcnow()


def test_security_boundary_defaults_to_degraded(settings: Settings) -> None:
    db_module.init_engine(settings)
    db_module.create_all()
    with db_module.session_scope() as db:
        state = security_boundary.get_state(db)
        assert state.status == SecurityBoundary.UNVERIFIED.value
        assert state.degraded is True
        assert state.confirmed is False
        assert "阻止该设备获取新的 Token" in state.notice

        updated = security_boundary.set_state(
            db, status=SecurityBoundary.CONFIRMED, notes="真实环境验证通过"
        )
        assert updated.confirmed is True
        assert updated.verified_at is not None


def test_create_app_wires_scheduler_and_client_factory(settings: Settings) -> None:
    enabled = settings.model_copy(update={"token_scheduler_enabled": True})
    app = create_app(enabled)
    assert app.state.scheduler is not None
    assert app.state.baidu_client_factory is not None
