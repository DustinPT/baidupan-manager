"""Web 服务基础能力测试：健康检查、初始化、登录、会话与 CSRF。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from bdm_core.config import Settings
from bdm_web.app import create_app


def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def test_healthz(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["code"] == 0
        assert body["data"]["status"] == "ok"
        assert resp.headers.get("X-Request-ID")


def test_security_headers_present(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/healthz")
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"


def test_initial_admin_created_and_login_flow(settings: Settings) -> None:
    with _client(settings) as client:
        # 未登录访问首页应跳转登录页
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"

        # 使用环境变量初始化的管理员登录
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "admin-password-123"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/"
        assert "bdm_session" in resp.cookies

        resp = client.get("/")
        assert resp.status_code == 200
        assert "控制台概览" in resp.text


def test_login_rejects_wrong_password(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "wrong-password"},
        )
        assert resp.status_code == 200
        assert "用户名或密码错误" in resp.text


def test_api_login_and_status(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.post(
            "/api/v1/admin/login",
            json={"username": "admin", "password": "admin-password-123"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["username"] == "admin"

        resp = client.get("/api/v1/admin/status")
        assert resp.status_code == 200
        assert resp.json()["data"]["username"] == "admin"


def test_unauthenticated_api_returns_401_envelope(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/api/v1/admin/status")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["code"] == 40101


def test_setup_page_available_without_admin(tmp_path) -> None:
    from bdm_core.crypto import generate_key

    settings = Settings(
        env="development",
        data_dir=tmp_path / "data2",
        secret_key="another-secret-key",
        encryption_key=generate_key(),
        public_base_url="http://testserver",
    )
    with _client(settings) as client:
        resp = client.get("/login", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/setup"

        resp = client.get("/setup")
        assert resp.status_code == 200
        assert "初始化管理员" in resp.text


def test_logs_page_filters_by_time_type_and_result(settings: Settings) -> None:
    """任务 9.2：系统日志页面支持按时间、类型与状态筛选（需求 13.4）。"""
    from bdm_core.timeutil import utcnow

    today = utcnow().strftime("%Y-%m-%d")
    with _client(settings) as client:
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "admin-password-123"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        # 命中当天区间：应能看到登录审计记录
        resp = client.get("/logs", params={"start": today, "end": today})
        assert resp.status_code == 200
        assert "暂无符合条件的日志记录" not in resp.text
        assert "admin_login" in resp.text

        # 同区间但只看失败记录：登录成功应被过滤掉
        resp = client.get("/logs", params={"result": "failure", "start": today, "end": today})
        assert resp.status_code == 200
        assert "暂无符合条件的日志记录" in resp.text

        # 未来区间应无任何记录
        resp = client.get("/logs", params={"start": "2999-01-01"})
        assert resp.status_code == 200
        assert "暂无符合条件的日志记录" in resp.text

        # 非法日期参数被忽略，退化为不按时间筛选
        resp = client.get("/logs", params={"start": "not-a-date"})
        assert resp.status_code == 200
        assert "admin_login" in resp.text


def test_production_enforces_https(settings: Settings) -> None:
    """需求 11.1 / 14.7：生产环境强制 HTTPS 并启用 HSTS。"""
    prod = settings.model_copy(
        update={"env": "production", "public_base_url": "https://testserver"}
    )
    with TestClient(create_app(prod), base_url="http://testserver") as client:
        # 明文请求被拒绝并重定向到 HTTPS，保留查询串
        resp = client.get("/login?next=/", follow_redirects=False)
        assert resp.status_code == 308
        assert resp.headers["location"] == "https://testserver/login?next=/"

        # 经反向代理已标记为 HTTPS 的请求正常放行，并带上 HSTS
        resp = client.get("/login", headers={"X-Forwarded-Proto": "https"})
        assert resp.status_code == 200
        assert resp.headers["Strict-Transport-Security"].startswith("max-age=")

        # 健康检查豁免跳转，保证容器存活探测可用
        resp = client.get("/healthz", follow_redirects=False)
        assert resp.status_code == 200


def test_production_fails_fast_on_missing_config(settings: Settings) -> None:
    """生产环境缺少必填项时启动即失败，避免带病上线。"""
    prod = settings.model_copy(
        update={
            "env": "production",
            "public_base_url": "https://testserver",
            "baidu_app_key": "",
        }
    )
    with pytest.raises(ValueError, match="BDM_BAIDU_APP_KEY"):
        create_app(prod)


def test_development_skips_production_validation(settings: Settings) -> None:
    """非生产环境不做必填项强校验。"""
    dev = settings.model_copy(update={"baidu_app_key": "", "baidu_secret_key": ""})
    with TestClient(create_app(dev)) as client:
        assert client.get("/healthz").status_code == 200


def test_account_page_shows_bind_button_when_unbound(settings: Settings) -> None:
    """需求 14.1：未绑定百度账号时，账号页应展示明确的「绑定」入口。"""
    with _client(settings) as client:
        resp = client.post(
            "/login",
            data={"username": "admin", "password": "admin-password-123"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        resp = client.get("/account")
        assert resp.status_code == 200
        assert "绑定百度账号" in resp.text
        assert "/baidu/oauth/start" in resp.text
        # 未绑定时不展示仅对已绑定账号有意义的操作
        assert "解除本地绑定" not in resp.text
        assert "主动轮换 Token" not in resp.text


