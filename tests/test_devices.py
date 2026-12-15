"""任务 4：CLI 设备与 API Key 管理、CLI 令牌服务与设备撤销测试。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from bdm_baidu.oauth import TokenBundle
from bdm_baidu.user import BaiduUserInfo
from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_web import db as db_module
from bdm_web.app import create_app
from bdm_web.services import credentials, token_service


class _FakeRefreshClient:
    """成功续期的 OAuth 客户端替身。"""

    def __init__(self, bundle: TokenBundle) -> None:
        self._bundle = bundle

    def refresh_access_token(self, refresh_token: str) -> TokenBundle:
        return self._bundle

    def close(self) -> None:
        return None


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def _login(client: TestClient) -> str:
    """以 JSON 方式登录管理员并返回 CSRF Token。"""
    resp = client.post(
        "/api/v1/admin/login",
        json={"username": "admin", "password": "admin-password-123"},
    )
    assert resp.status_code == 200
    status = client.get("/api/v1/admin/status")
    assert status.status_code == 200
    return status.json()["data"]["csrf_token"]


def _create_device(client: TestClient, csrf: str, name: str = "测试设备") -> dict:
    resp = client.post(
        "/api/v1/admin/devices",
        json={"name": name},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _seed_credential(settings: Settings) -> CredentialCipher:
    """在当前数据库中写入一份可用的百度凭证。"""
    cipher = CredentialCipher(settings.encryption_key)
    with db_module.session_scope() as db:
        account = credentials.get_or_create_account(db, "999")
        credentials.sync_account_info(db, account, BaiduUserInfo(uk="999", baidu_name="用户"))
        credentials.store_token_bundle(
            db,
            cipher,
            account=account,
            bundle=TokenBundle(
                access_token="cli-access", refresh_token="cli-refresh", expires_in=3600
            ),
            requested_scope="basic,netdisk",
            refresh_ahead_seconds=600,
        )
        credentials.sync_authorized_paths(db, account.id, ["/apps/demo"])
    return cipher


# --------------------------------------------------------------------------
# 管理 API
# --------------------------------------------------------------------------
def test_create_device_returns_one_time_api_key(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        data = _create_device(client, csrf)
        assert data["api_key"].startswith("bdmk_")
        assert data["api_key_digest"].startswith("…")
        assert data["device"]["status"] == "active"

        listed = client.get("/api/v1/admin/devices")
        devices = listed.json()["data"]["devices"]
        assert len(devices) == 1
        # 列表与详情响应都不得包含明文 Key 或哈希
        assert "api_key" not in devices[0]
        assert "key_hash" not in devices[0]


def test_rotate_api_key_invalidates_old_key(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        data = _create_device(client, csrf)
        old_key = data["api_key"]

        rotated = client.post(
            f"/api/v1/admin/devices/{_device_pk(client)}/rotate",
            headers={"X-CSRF-Token": csrf},
        )
        assert rotated.status_code == 200, rotated.text
        new_key = rotated.json()["data"]["api_key"]
        assert new_key != old_key

        # 旧 Key 立即失效，新 Key 可用
        assert client.get(
            "/api/v1/cli/device", headers={"X-API-Key": old_key}
        ).status_code == 401
        assert client.get(
            "/api/v1/cli/device", headers={"X-API-Key": new_key}
        ).status_code == 200


def test_rename_and_detail_show_key_history(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        _create_device(client, csrf, name="旧名称")
        device_pk = _device_pk(client)

        renamed = client.post(
            f"/api/v1/admin/devices/{device_pk}/rename",
            json={"name": "新名称", "note": "备注"},
            headers={"X-CSRF-Token": csrf},
        )
        assert renamed.status_code == 200
        assert renamed.json()["data"]["device"]["name"] == "新名称"

        detail = client.get(f"/api/v1/admin/devices/{device_pk}")
        body = detail.json()["data"]
        assert body["device"]["note"] == "备注"
        assert len(body["api_keys"]) == 1
        assert body["api_keys"][0]["status"] == "active"


# --------------------------------------------------------------------------
# CLI 认证与令牌服务
# --------------------------------------------------------------------------
def test_cli_requires_api_key(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/api/v1/cli/device")
        assert resp.status_code == 401
        assert resp.json()["code"] == 40102


def test_cli_invalid_key_rate_limited(settings: Settings) -> None:
    strict = settings.model_copy(update={"apikey_max_attempts": 1})
    with _client(strict) as client:
        first = client.get("/api/v1/cli/device", headers={"X-API-Key": "bdmk_bad"})
        assert first.status_code == 401
        second = client.get("/api/v1/cli/device", headers={"X-API-Key": "bdmk_bad"})
        assert second.status_code == 429
        assert second.json()["code"] == 42901


def test_cli_baidu_token_without_account(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        data = _create_device(client, csrf)
        resp = client.post(
            "/api/v1/cli/baidu-token", headers={"X-API-Key": data["api_key"]}
        )
        assert resp.status_code == 503
        assert resp.json()["code"] == 50003


def test_cli_baidu_token_returns_access_token_only(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        data = _create_device(client, csrf)
        _seed_credential(settings)

        resp = client.post(
            "/api/v1/cli/baidu-token", headers={"X-API-Key": data["api_key"]}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()["data"]
        assert body["access_token"] == "cli-access"
        assert body["token_version"] == 1
        assert body["scope"] == "basic,netdisk"
        assert body["authorized_paths"] == ["/apps/demo"]
        assert body["account"]["uk"] == "999"
        # 绝不返回 Refresh Token
        assert "refresh_token" not in body
        # Token 响应必须禁止缓存
        assert "no-store" in resp.headers["Cache-Control"]


def test_device_page_with_one_time_key_is_not_cacheable(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        resp = client.post(
            "/devices/create",
            data={"name": "页面设备", "csrf_token": csrf},
        )
        assert resp.status_code == 200
        assert "请立即保存以下 API Key" in resp.text
        assert "no-store" in resp.headers["Cache-Control"]


# --------------------------------------------------------------------------
# 设备撤销
# --------------------------------------------------------------------------
def test_revoke_device_invalidates_key(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        data = _create_device(client, csrf)
        device_pk = _device_pk(client)

        revoked = client.post(
            f"/api/v1/admin/devices/{device_pk}/revoke",
            headers={"X-CSRF-Token": csrf},
        )
        assert revoked.status_code == 200, revoked.text
        # 未绑定百度账号时轮换无法完成，但设备仍必须保持已撤销
        assert revoked.json()["data"]["revoked"] is True

        assert client.get(
            "/api/v1/cli/device", headers={"X-API-Key": data["api_key"]}
        ).status_code == 401
        detail = client.get(f"/api/v1/admin/devices/{device_pk}").json()["data"]
        assert detail["device"]["status"] == "revoked"


def test_revoke_triggers_global_token_rotation(
    settings: Settings, monkeypatch
) -> None:
    bundle = TokenBundle(
        access_token="rotated-access", refresh_token="rotated-refresh", expires_in=3600
    )
    monkeypatch.setattr(
        token_service, "build_oauth_client", lambda _settings: _FakeRefreshClient(bundle)
    )

    with _client(settings) as client:
        csrf = _login(client)
        _create_device(client, csrf)
        _seed_credential(settings)
        device_pk = _device_pk(client)

        resp = client.post(
            f"/api/v1/admin/devices/{device_pk}/revoke",
            headers={"X-CSRF-Token": csrf},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["rotation_ok"] is True

        # 应用关闭时会释放数据库引擎，故校验需在客户端上下文内完成
        with db_module.session_scope() as db:
            account = credentials.get_account(db)
            credential = credentials.get_credential(db, account.id)
            assert credential.token_version == 2


def test_revoke_all_devices(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        first = _create_device(client, csrf, name="设备一")
        second = _create_device(client, csrf, name="设备二")

        resp = client.post(
            "/api/v1/admin/devices/revoke-all", headers={"X-CSRF-Token": csrf}
        )
        assert resp.status_code == 200, resp.text

        for key in (first["api_key"], second["api_key"]):
            assert client.get(
                "/api/v1/cli/device", headers={"X-API-Key": key}
            ).status_code == 401
        devices = client.get("/api/v1/admin/devices").json()["data"]["devices"]
        assert all(d["status"] == "revoked" for d in devices)


def _device_pk(client: TestClient) -> int:
    """返回最近创建设备的主键（管理 API 以主键作为路径参数）。"""
    devices = client.get("/api/v1/admin/devices").json()["data"]["devices"]
    assert devices
    return devices[-1]["id"]
