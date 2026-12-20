"""S3 控制面测试（S3 兼容网关设计 8.3）。

覆盖三层：

- ``bdm-web`` 管理端页面与 JSON API：Bucket 创建/启停、S3 凭据创建/吊销，
  以及 CSRF 与登录校验。
- CLI 设备专用资源接口：``/api/v1/cli/s3/resources``、``auth-context``，
  包含实时生效（停用 Bucket、吊销凭据后下一次请求立即失效）。
- ``bdm-cli s3 status`` 命令：登录态校验与实时资源渲染。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from bdm_cli import client as client_module
from bdm_cli.client import WebApiClient
from bdm_cli.main import app as cli_app
from bdm_cli.store import Credentials, CredentialStore
from bdm_core.config import Settings
from bdm_core.errors import ApiCode, ExitCode
from bdm_web.app import create_app

runner = CliRunner()

BUCKET = "photos"


# --------------------------------------------------------------------------
# 管理端夹具与辅助
# --------------------------------------------------------------------------
def _client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def _login(client: TestClient) -> str:
    """登录管理员并返回 CSRF Token。"""
    resp = client.post(
        "/api/v1/admin/login",
        json={"username": "admin", "password": "admin-password-123"},
    )
    assert resp.status_code == 200, resp.text
    status = client.get("/api/v1/admin/status")
    assert status.status_code == 200
    return status.json()["data"]["csrf_token"]


def _csrf(csrf: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf}


def _create_bucket(client: TestClient, csrf: str, name: str = BUCKET) -> dict:
    resp = client.post(
        "/api/v1/admin/s3/buckets",
        json={"name": name, "note": ""},
        headers=_csrf(csrf),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["bucket"]


def _create_credential(client: TestClient, csrf: str, *, name: str = "备份工具") -> dict:
    resp = client.post(
        "/api/v1/admin/s3/credentials",
        json={"name": name, "buckets": []},
        headers=_csrf(csrf),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _device_api_key(client: TestClient, csrf: str) -> str:
    """创建一台 CLI 设备并返回其 API Key。"""
    resp = client.post(
        "/api/v1/admin/devices", json={"name": "网关设备"}, headers=_csrf(csrf)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["api_key"]


# --------------------------------------------------------------------------
# 管理端页面
# --------------------------------------------------------------------------
def test_s3_page_requires_login(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/s3", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"


def test_s3_page_lists_buckets_for_logged_in_admin(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        _create_bucket(client, csrf)
        resp = client.get("/s3")
        assert resp.status_code == 200
        assert BUCKET in resp.text


# --------------------------------------------------------------------------
# 管理端 JSON API：Bucket
# --------------------------------------------------------------------------
def test_admin_s3_bucket_lifecycle(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        bucket = _create_bucket(client, csrf)
        assert bucket["name"] == BUCKET
        assert bucket["enabled"] is True
        assert bucket["root_path"] == f"/apps/{settings.baidu_app_name}/oss/buckets/{BUCKET}"

        listed = client.get("/api/v1/admin/s3/buckets").json()["data"]["buckets"]
        assert [item["name"] for item in listed] == [BUCKET]

        toggled = client.post(
            f"/api/v1/admin/s3/buckets/{bucket['id']}/toggle", headers=_csrf(csrf)
        )
        assert toggled.status_code == 200, toggled.text
        assert toggled.json()["data"]["bucket"]["enabled"] is False


def test_admin_s3_bucket_rejects_invalid_name(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        resp = client.post(
            "/api/v1/admin/s3/buckets",
            json={"name": "Bad_Name", "note": ""},
            headers=_csrf(csrf),
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == int(ApiCode.PARAMETER_ERROR)


def test_admin_s3_bucket_rejects_duplicate(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        _create_bucket(client, csrf)
        resp = client.post(
            "/api/v1/admin/s3/buckets",
            json={"name": BUCKET, "note": ""},
            headers=_csrf(csrf),
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == int(ApiCode.CONFLICT)


def test_admin_s3_bucket_requires_csrf(settings: Settings) -> None:
    with _client(settings) as client:
        _login(client)
        resp = client.post(
            "/api/v1/admin/s3/buckets", json={"name": BUCKET, "note": ""}
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == int(ApiCode.CSRF_FAILED)


def test_admin_s3_requires_login(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/api/v1/admin/s3/buckets")
        assert resp.status_code == 401
        assert resp.json()["code"] == int(ApiCode.UNAUTHENTICATED)


# --------------------------------------------------------------------------
# 管理端 JSON API：S3 凭据
# --------------------------------------------------------------------------
def test_admin_s3_credential_returns_one_time_secret(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        created = _create_credential(client, csrf)
        assert created["access_key"].startswith("BDM")
        assert created["secret_key"]
        assert created["credential"]["status"] == "active"

        listed = client.get("/api/v1/admin/s3/credentials").json()["data"]["credentials"]
        assert len(listed) == 1
        # 列表中绝不返回明文 Secret Key
        assert "secret_key" not in listed[0]
        assert "secret_key_enc" not in listed[0]


def test_admin_s3_credential_revoke(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        created = _create_credential(client, csrf)
        credential_id = created["credential"]["id"]

        resp = client.post(
            f"/api/v1/admin/s3/credentials/{credential_id}/revoke", headers=_csrf(csrf)
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["credential"]["status"] == "revoked"


def test_admin_s3_credential_rejects_blank_name_via_api(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        resp = client.post(
            "/api/v1/admin/s3/credentials",
            json={"name": "", "buckets": []},
            headers=_csrf(csrf),
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == int(ApiCode.PARAMETER_ERROR)
        assert "凭据名称不能为空" in json.dumps(resp.json()["data"], ensure_ascii=False)


def test_admin_s3_credential_rejects_whitespace_name_via_api(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        resp = client.post(
            "/api/v1/admin/s3/credentials",
            json={"name": "   ", "buckets": []},
            headers=_csrf(csrf),
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["code"] == int(ApiCode.PARAMETER_ERROR)
        assert "凭据名称不能为空" in json.dumps(resp.json()["data"], ensure_ascii=False)


def test_s3_page_rejects_blank_credential_name(settings: Settings) -> None:
    with _client(settings) as client:
        _login(client)
        page = client.get("/s3")
        assert page.status_code == 200
        assert "name=\"name\" required" in page.text

        resp = client.post(
            "/s3/credentials/create",
            data={
                "name": "   ",
                "buckets": "",
                "csrf_token": page.text.split('name="csrf_token" value="')[1].split('"', 1)[0],
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert (
            "error=%E5%87%AD%E6%8D%AE%E5%90%8D%E7%A7%B0%E4%B8%8D%E8%83%BD%E4%B8%BA%E7%A9%BA"
            in resp.headers["location"]
        )


# --------------------------------------------------------------------------
# CLI 设备专用资源接口
# --------------------------------------------------------------------------
def _cli_headers(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key}


def test_cli_s3_requires_api_key(settings: Settings) -> None:
    with _client(settings) as client:
        resp = client.get("/api/v1/cli/s3/resources")
        assert resp.status_code == 401
        assert resp.json()["code"] == 40102


def test_cli_s3_resources_returns_buckets_and_summaries(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        _create_bucket(client, csrf)
        _create_credential(client, csrf, name="rclone")

        resp = client.get("/api/v1/cli/s3/resources", headers=_cli_headers(api_key))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert [b["name"] for b in data["buckets"]] == [BUCKET]
        assert data["buckets"][0]["root_path"].endswith(f"oss/buckets/{BUCKET}")
        summary = data["credentials_summary"][0]
        assert summary["name"] == "rclone"
        # 摘要中绝不包含 Secret Key
        assert "secret_key" not in summary


def test_cli_s3_auth_context_returns_secret_and_permissions(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        _create_bucket(client, csrf)
        created = _create_credential(client, csrf)

        resp = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": created["access_key"], "bucket": BUCKET, "method": "GET"},
            headers=_cli_headers(api_key),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["secret_key"] == created["secret_key"]
        assert data["credential_status"] == "active"
        assert data["bucket_root_path"].endswith(f"oss/buckets/{BUCKET}")
        assert "authorized_paths" in data


def test_cli_s3_auth_context_rejects_unknown_key(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        resp = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": "BDMUNKNOWN", "bucket": ""},
            headers=_cli_headers(api_key),
        )
        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == int(ApiCode.UNAUTHENTICATED)


def test_cli_s3_auth_context_disabled_bucket_returns_not_found(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        bucket = _create_bucket(client, csrf)
        created = _create_credential(client, csrf)
        client.post(f"/api/v1/admin/s3/buckets/{bucket['id']}/toggle", headers=_csrf(csrf))

        resp = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": created["access_key"], "bucket": BUCKET},
            headers=_cli_headers(api_key),
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["code"] == int(ApiCode.NOT_FOUND)


def test_cli_s3_auth_context_forbidden_bucket_is_denied(settings: Settings) -> None:
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        _create_bucket(client, csrf)
        _create_bucket(client, csrf, name="private")
        # 凭据仅授予 photos 权限，访问 private 应被拒绝
        resp_cred = client.post(
            "/api/v1/admin/s3/credentials",
            json={"name": "受限", "buckets": [BUCKET]},
            headers=_csrf(csrf),
        )
        created = resp_cred.json()["data"]

        resp = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": created["access_key"], "bucket": "private"},
            headers=_cli_headers(api_key),
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == int(ApiCode.FORBIDDEN)


def test_cli_s3_revocation_takes_effect_on_next_request(settings: Settings) -> None:
    """吊销凭据后，网关下一次鉴权请求立即失败（无本地缓存）。"""
    with _client(settings) as client:
        csrf = _login(client)
        api_key = _device_api_key(client, csrf)
        _create_bucket(client, csrf)
        created = _create_credential(client, csrf)

        first = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": created["access_key"], "bucket": BUCKET},
            headers=_cli_headers(api_key),
        )
        assert first.status_code == 200

        client.post(
            f"/api/v1/admin/s3/credentials/{created['credential']['id']}/revoke",
            headers=_csrf(csrf),
        )

        second = client.post(
            "/api/v1/cli/s3/auth-context",
            json={"access_key": created["access_key"], "bucket": BUCKET},
            headers=_cli_headers(api_key),
        )
        assert second.status_code == 401
        assert second.json()["code"] == int(ApiCode.UNAUTHENTICATED)


# --------------------------------------------------------------------------
# CLI 命令：s3 status
# --------------------------------------------------------------------------
@pytest.fixture()
def cli_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """将 CLI 配置目录隔离到临时目录。"""
    config_dir = tmp_path / "cli-cfg"
    monkeypatch.setenv("BDM_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("BDM_SERVER", raising=False)
    monkeypatch.delenv("BDM_API_KEY", raising=False)
    return config_dir


def _patch_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    """以固定数据替换控制面接口，避免真实网络请求。"""

    def fake_request(
        self: WebApiClient,
        method: str,
        path: str,
        *,
        api_key: str | None = None,
        json: object = None,
        params: object = None,
    ) -> object:
        if path == "/api/v1/cli/s3/resources":
            return {
                "buckets": [
                    {
                        "name": BUCKET,
                        "enabled": True,
                        "note": "",
                        "root_path": f"/apps/baidupan-manager/oss/buckets/{BUCKET}",
                    }
                ],
                "credentials_summary": [
                    {
                        "access_key": "BDMABCDEF",
                        "name": "rclone",
                        "status": "active",
                        "buckets": [],
                    }
                ],
            }
        raise AssertionError(f"未预期的请求路径：{path}")

    monkeypatch.setattr(client_module.WebApiClient, "request", fake_request)


def _seed_login(config_dir: Path) -> None:
    CredentialStore(config_dir=config_dir).save(
        Credentials(
            server="https://a.example",
            api_key="bdmk_test",
            device_name="网关设备",
            baidu_name="用户",
            authorized_paths=["/apps/demo"],
        )
    )


def test_cli_s3_status_requires_login(cli_config_dir: Path) -> None:
    result = runner.invoke(cli_app, ["--json", "s3", "status"])
    assert result.exit_code == int(ExitCode.UNAUTHENTICATED)


def test_cli_s3_status_renders_realtime_resources(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_login(cli_config_dir)
    _patch_control_plane(monkeypatch)

    result = runner.invoke(cli_app, ["--json", "s3", "status"])
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    payload = json.loads(result.stdout)["data"]
    assert [b["name"] for b in payload["buckets"]] == [BUCKET]
    assert payload["credentials"][0]["access_key"] == "BDMABCDEF"
    assert payload["login"]["baidu_name"] == "用户"
    # 输出绝不包含任何 Secret
    assert "secret" not in result.stdout.lower()
