"""任务 3：百度 OAuth 授权、回调校验与凭证落库测试。"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from bdm_baidu.errors import BaiduApiError
from bdm_baidu.http import BaiduHttp
from bdm_baidu.oauth import BaiduOAuthClient, OAuthAppConfig, TokenBundle
from bdm_baidu.user import BaiduUserInfo
from bdm_core.config import Settings
from bdm_web import db as db_module
from bdm_web.app import create_app
from bdm_web.routers import baidu_oauth as oauth_router
from bdm_web.services import credentials

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class _FakeOAuthClient:
    """用于替换真实百度 OAuth 客户端的测试替身。"""

    def __init__(self, bundle: TokenBundle) -> None:
        self._bundle = bundle

    def exchange_code(self, code: str) -> TokenBundle:
        assert code == "test-code"
        return self._bundle

    def build_authorize_url(self, state: str) -> str:
        return f"https://pan.baidu.com/union/oauth/authorize?state={state}"

    def close(self) -> None:
        return None


class _FakeUserApi:
    def __init__(self, info: BaiduUserInfo) -> None:
        self._info = info

    def uinfo(self) -> BaiduUserInfo:
        return self._info


class _FakePanClient:
    def __init__(self, info: BaiduUserInfo) -> None:
        self.user = _FakeUserApi(info)

    def close(self) -> None:
        return None


def _login(client: TestClient) -> str:
    """登录管理员并返回账号页面的 CSRF Token。"""
    resp = client.post(
        "/login",
        data={"username": "admin", "password": "admin-password-123"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = client.get("/account")
    assert page.status_code == 200
    match = CSRF_RE.search(page.text)
    assert match is not None
    return match.group(1)


def _start_oauth(client: TestClient, csrf: str) -> str:
    """发起一次授权并返回回调所需的 state。"""
    resp = client.get(
        "/baidu/oauth/start",
        params={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    query = parse_qs(urlparse(resp.headers["location"]).query)
    return query["state"][0]


def test_start_oauth_redirects_to_baidu(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        csrf = _login(client)
        resp = client.get(
            "/baidu/oauth/start",
            params={"csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        location = resp.headers["location"]
        assert location.startswith("https://pan.baidu.com/union/oauth/authorize?")
        query = parse_qs(urlparse(location).query)
        assert query["client_id"] == ["test-app-key"]
        # 目录授权必须携带 show_dir=1，才会展示目录选择页
        assert query["show_dir"] == ["1"]
        assert "authorization_type" not in query
        assert query["state"][0]


def test_start_oauth_requires_csrf(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        _login(client)
        resp = client.get("/baidu/oauth/start", params={"csrf_token": "wrong"})
        assert resp.status_code == 200
        assert "CSRF 校验失败" in resp.text


def test_callback_stores_credential_and_paths(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings)
    bundle = TokenBundle(
        access_token="access-token-abc",
        refresh_token="refresh-token-xyz",
        expires_in=2592000,
        scope="basic,netdisk",
        authorized_paths=["/apps/demo"],
    )
    info = BaiduUserInfo(uk="12345", baidu_name="测试用户")

    monkeypatch.setattr(oauth_router, "build_oauth_client", lambda _s: _FakeOAuthClient(bundle))
    app.state.baidu_client_factory = lambda _token: _FakePanClient(info)

    with TestClient(app) as client:
        csrf = _login(client)
        state = _start_oauth(client, csrf)

        resp = client.get(
            f"/api/v1/admin/baidu-oauth/callback?code=test-code&state={state}",
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/account?message=")

        cipher = app.state.cipher
        with db_module.session_scope() as db:
            account = credentials.get_account(db)
            assert account is not None
            assert account.uk == "12345"
            assert account.baidu_name == "测试用户"

            credential = credentials.get_credential(db, account.id)
            assert credential is not None
            assert cipher.decrypt(credential.access_token_enc) == "access-token-abc"
            assert cipher.decrypt(credential.refresh_token_enc) == "refresh-token-xyz"
            assert credential.token_version == 1
            assert credentials.list_authorized_paths(db, account.id) == ["/apps/demo"]


def test_callback_rejects_unknown_state(settings: Settings) -> None:
    with TestClient(create_app(settings)) as client:
        _login(client)
        resp = client.get(
            "/api/v1/admin/baidu-oauth/callback?code=test-code&state=unknown",
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "error=" in resp.headers["location"]


def test_callback_state_is_single_use(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings)
    bundle = TokenBundle(
        access_token="access-token-abc",
        refresh_token="refresh-token-xyz",
        expires_in=2592000,
        authorized_paths=["/apps/demo"],
    )
    info = BaiduUserInfo(uk="12345", baidu_name="测试用户")
    monkeypatch.setattr(oauth_router, "build_oauth_client", lambda _s: _FakeOAuthClient(bundle))
    app.state.baidu_client_factory = lambda _token: _FakePanClient(info)

    with TestClient(app) as client:
        csrf = _login(client)
        state = _start_oauth(client, csrf)
        url = f"/api/v1/admin/baidu-oauth/callback?code=test-code&state={state}"

        first = client.get(url, follow_redirects=False)
        assert first.headers["location"].startswith("/account?message=")

        second = client.get(url, follow_redirects=False)
        assert "error=" in second.headers["location"]


def test_baidu_status_api_hides_secrets(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings)
    bundle = TokenBundle(
        access_token="access-token-abc",
        refresh_token="refresh-token-xyz",
        expires_in=2592000,
        authorized_paths=["/apps/demo"],
    )
    info = BaiduUserInfo(uk="12345", baidu_name="测试用户")
    monkeypatch.setattr(oauth_router, "build_oauth_client", lambda _s: _FakeOAuthClient(bundle))
    app.state.baidu_client_factory = lambda _token: _FakePanClient(info)

    with TestClient(app) as client:
        csrf = _login(client)
        state = _start_oauth(client, csrf)
        client.get(f"/api/v1/admin/baidu-oauth/callback?code=test-code&state={state}")

        resp = client.get("/api/v1/admin/baidu/status")
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["authorized"] is True
        assert body["baidu_name"] == "测试用户"
        assert body["authorized_paths"] == ["/apps/demo"]
        assert body["security_boundary"]["status"] == "unverified"
        # 响应体中不得出现任何完整凭证
        text = resp.text
        assert "access-token-abc" not in text
        assert "refresh-token-xyz" not in text


# --------------------------------------------------------------------------
# SDK：目录授权新协议
# --------------------------------------------------------------------------
def _oauth_client(handler: Any) -> BaiduOAuthClient:
    """构造走 MockTransport 的 OAuth 客户端，便于断言请求与解析结果。"""
    config = OAuthAppConfig(
        app_key="test-app-key",
        secret_key="test-secret-key",
        authorize_url="https://pan.baidu.com/union/oauth/authorize",
        token_url="https://pan.baidu.com/xpan/oauth/code2token",
        refresh_token_url="https://pan.baidu.com/xpan/oauth/refreshtoken",
        redirect_uri="https://example.com/api/v1/admin/baidu-oauth/callback",
    )
    transport = httpx.MockTransport(handler)
    return BaiduOAuthClient(config, http=BaiduHttp(client=httpx.Client(transport=transport)))


def test_build_authorize_url_carries_show_dir() -> None:
    """授权链接须指向目录授权页并携带 show_dir=1。"""
    client = _oauth_client(lambda _request: httpx.Response(500))
    query = parse_qs(urlparse(client.build_authorize_url("state-123")).query)
    assert query["client_id"] == ["test-app-key"]
    assert query["state"] == ["state-123"]
    assert query["show_dir"] == ["1"]
    assert "scope" not in query


def test_exchange_code_posts_json_and_parses_paths() -> None:
    """Code 兑换应使用 JSON POST，并解析 errno 与 authorized_paths。"""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "access_token": "access-abc",
                "refresh_token": "refresh-xyz",
                "expires_in": 2592000,
                "scope": "nd_open_read,nd_open_write",
                "authorized_paths": ["/apps/MyApp/图片"],
            },
        )

    bundle = _oauth_client(handler).exchange_code("code-1")
    assert seen["method"] == "POST"
    assert seen["url"] == "https://pan.baidu.com/xpan/oauth/code2token"
    assert seen["body"]["code"] == "code-1"
    assert seen["body"]["redirect_uri"].endswith("/api/v1/admin/baidu-oauth/callback")
    assert bundle.access_token == "access-abc"
    assert bundle.authorized_paths == ["/apps/MyApp/图片"]


def test_refresh_access_token_uses_refresh_endpoint_and_maps_errno() -> None:
    """续期应请求 refreshtoken 端点，并把 errno 映射为可识别的业务错误。"""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(401, json={"errno": 20040, "errmsg": "Token 过期或无效"})

    with pytest.raises(BaiduApiError) as excinfo:
        _oauth_client(handler).refresh_access_token("refresh-old")

    assert seen["url"] == "https://pan.baidu.com/xpan/oauth/refreshtoken"
    assert seen["body"]["refresh_token"] == "refresh-old"
    assert excinfo.value.errno == 20040
    assert excinfo.value.token_expired is True
