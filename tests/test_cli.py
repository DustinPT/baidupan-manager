"""任务 5：CLI 认证、凭证存储、Web 客户端与令牌同步测试。"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from bdm_cli import client as client_module
from bdm_cli.client import WebApiClient
from bdm_cli.errors import CliError
from bdm_cli.main import app as cli_app
from bdm_cli.store import Credentials, CredentialStore
from bdm_cli.token import TokenManager, token_needs_refresh
from bdm_cli.version import __version__
from bdm_core.errors import ExitCode

runner = CliRunner()


# --------------------------------------------------------------------------
# 本地凭证存储
# --------------------------------------------------------------------------
def _file_store(config_dir: Path) -> CredentialStore:
    """构造使用受限文件后端的凭证存储。"""
    return CredentialStore(config_dir=config_dir)


def _credentials_file(config_dir: Path) -> Path:
    """返回测试用凭证文件路径。"""
    return config_dir / "credentials.json"


def test_store_roundtrip_and_active_server(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    store = _file_store(config_dir)

    store.save(Credentials(server="https://a.example", api_key="bdmk_1", device_uid="d1"))
    loaded = store.load()
    assert loaded is not None
    assert loaded.server == "https://a.example"
    assert loaded.api_key == "bdmk_1"
    assert loaded.device_uid == "d1"
    assert store.active_server() == "https://a.example"
    assert store.list_servers() == ["https://a.example"]

    # 保存第二个服务后活动服务切换，且旧服务会被清理
    store.save(Credentials(server="https://b.example", api_key="bdmk_2"))
    assert store.active_server() == "https://b.example"
    assert store.list_servers() == ["https://b.example"]
    assert store.load("https://a.example") is None

    # 再次切回原服务时，仍然只保留当前这一条
    store.save(Credentials(server="https://a.example", api_key="bdmk_1b"))
    assert store.active_server() == "https://a.example"
    assert store.list_servers() == ["https://a.example"]
    loaded_a = store.load()
    assert loaded_a is not None
    assert loaded_a.api_key == "bdmk_1b"

    credentials_file = json.loads(_credentials_file(config_dir).read_text(encoding="utf-8"))
    assert list(credentials_file.keys()) == ["payload"]
    assert isinstance(credentials_file["payload"], str)
    assert "https://a.example" not in credentials_file["payload"]


def test_store_clear_removes_credentials(tmp_path: Path) -> None:
    store = _file_store(tmp_path / "cfg")
    store.save(Credentials(server="https://a.example", api_key="bdmk_1"))

    assert store.clear("https://a.example") is True
    assert store.load("https://a.example") is None
    assert store.active_server() == ""
    assert (store.config_dir / "credentials.json").exists() is False
    # 再次清除已不存在的记录返回 False
    assert store.clear("https://a.example") is False


def test_store_active_server_reads_from_credentials_file(tmp_path: Path) -> None:
    store = _file_store(tmp_path / "cfg")
    store.save(Credentials(server="https://a.example", api_key="bdmk_test"))

    assert store.active_server() == "https://a.example"
    assert store.list_servers() == ["https://a.example"]


def test_store_encrypts_sensitive_values_at_rest(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    store = _file_store(config_dir)
    store.save(
        Credentials(
            server="https://a.example",
            api_key="bdmk_secret",
            access_token="tok-secret",
            baidu_name="用户",
        )
    )

    raw = _credentials_file(config_dir).read_text(encoding="utf-8")
    assert "bdmk_secret" not in raw
    assert "tok-secret" not in raw
    assert "用户" not in raw

    loaded = store.load("https://a.example")
    assert loaded is not None
    assert loaded.api_key == "bdmk_secret"
    assert loaded.access_token == "tok-secret"


def test_store_load_returns_none_for_other_server(tmp_path: Path) -> None:
    store = _file_store(tmp_path / "cfg")
    store.save(Credentials(server="https://a.example", api_key="bdmk_plain"))

    assert store.load("https://b.example") is None


def test_store_save_removes_legacy_state_file(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    store = _file_store(config_dir)
    state_file = config_dir / "state.json"
    store._write_json_secure(state_file, {"active": "https://old.example"})

    store.save(Credentials(server="https://a.example", api_key="bdmk_1"))

    assert state_file.exists() is False


@pytest.mark.skipif(os.name != "posix", reason="文件权限断言仅在 POSIX 平台有效")
def test_store_file_permissions_are_restricted(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    store = _file_store(config_dir)
    store.save(Credentials(server="https://a.example", api_key="bdmk_1"))

    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((config_dir / "credentials.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((config_dir / "encryption_key").stat().st_mode) == 0o600


# --------------------------------------------------------------------------
# Token 同步与刷新判定
# --------------------------------------------------------------------------
def test_token_needs_refresh() -> None:
    assert token_needs_refresh(Credentials(server="s", api_key="k")) is True
    now = int(time.time())
    far = Credentials(
        server="s",
        api_key="k",
        access_token="t",
        access_token_expires_at=now + 3600,
        updated_at=now,
    )
    assert token_needs_refresh(far) is False
    near = Credentials(
        server="s",
        api_key="k",
        access_token="t",
        access_token_expires_at=now + 10,
        updated_at=now,
    )
    assert token_needs_refresh(near) is True
    stale_cache = Credentials(
        server="s",
        api_key="k",
        access_token="t",
        access_token_expires_at=now + 3600,
        updated_at=now - 400,
    )
    assert token_needs_refresh(stale_cache) is True
    no_expiry = Credentials(server="s", api_key="k", access_token="t", access_token_expires_at=0)
    assert token_needs_refresh(no_expiry) is True


def test_sync_token_version_invalidates_cache() -> None:
    credentials = Credentials(
        server="s",
        api_key="k",
        access_token="old",
        access_token_expires_at=123,
        token_version=1,
    )
    assert TokenManager.sync_token_version(credentials, 1) is False
    assert credentials.access_token == "old"

    assert TokenManager.sync_token_version(credentials, 2) is True
    assert credentials.token_version == 2
    assert credentials.access_token == ""
    assert credentials.access_token_expires_at == 0


# --------------------------------------------------------------------------
# Web 服务客户端
# --------------------------------------------------------------------------
def _api(handler, api_key: str = "k") -> WebApiClient:
    """构造基于 MockTransport 的客户端，便于断言请求与响应处理。"""
    transport = httpx.MockTransport(handler)
    http_client = httpx.Client(transport=transport)
    return WebApiClient("http://testserver", api_key=api_key, client=http_client)


def test_client_returns_data_on_success() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "code": 0, "message": "success", "data": {"ok": 1}},
        )

    api = _api(handler)
    try:
        assert api.device_status() == {"ok": 1}
    finally:
        api.close()


def test_client_maps_error_code_to_exit_code() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"success": False, "code": 40102, "message": "需要有效的 API Key"},
        )

    api = _api(handler)
    try:
        with pytest.raises(CliError) as excinfo:
            api.device_status()
        assert excinfo.value.exit_code == ExitCode.UNAUTHENTICATED
        assert "需要有效的 API Key" in excinfo.value.message
    finally:
        api.close()


def test_client_network_error_maps_to_network_exit_code() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    api = _api(handler)
    try:
        with pytest.raises(CliError) as excinfo:
            api.device_status()
        assert excinfo.value.exit_code == ExitCode.NETWORK
    finally:
        api.close()


def test_client_retries_transient_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("temporary eof", request=request)
        return httpx.Response(200, json={"success": True, "data": {"ok": 1}})

    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    api = _api(handler)
    try:
        assert api.device_status() == {"ok": 1}
        assert attempts == 3
    finally:
        api.close()


def test_api_key_sent_in_header_not_url() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key_header"] = request.headers.get("X-API-Key", "")
        return httpx.Response(200, json={"success": True, "data": {}})

    api = _api(handler, api_key="bdmk_secret_value")
    try:
        api.device_status()
    finally:
        api.close()

    assert "bdmk_secret_value" not in seen["url"]
    assert seen["key_header"] == "bdmk_secret_value"


# --------------------------------------------------------------------------
# CLI 命令（隔离配置目录，走文件后端）
# --------------------------------------------------------------------------
@pytest.fixture()
def cli_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """将 CLI 配置目录隔离到临时目录。"""
    config_dir = tmp_path / "cli-cfg"
    monkeypatch.setenv("BDM_CLI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("BDM_SERVER", raising=False)
    monkeypatch.delenv("BDM_API_KEY", raising=False)
    return config_dir


def _patch_web(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """以固定数据替换 Web 客户端的底层请求。"""

    def fake_request(
        self: WebApiClient,
        method: str,
        path: str,
        *,
        api_key: str | None = None,
        json: object = None,
        params: object = None,
    ) -> object:
        if path == client_module.PATH_DEVICE:
            return {
                "device": {
                    "device_uid": "d1",
                    "name": "测试设备",
                    "status": "active",
                    "client_version": __version__,
                    "os_name": "Darwin",
                    "os_arch": "arm64",
                },
                "account": {"authorized": True, "baidu_name": "用户", "uk": "999"},
                "authorized_paths": ["/apps/demo"],
                "token_version": 1,
            }
        if path == client_module.PATH_DEVICE_REPORT:
            return {}
        if path == client_module.PATH_BAIDU_TOKEN:
            return {
                "access_token": "tok-1",
                "expires_at": int(time.time()) + 3600,
                "token_version": 1,
                "scope": "basic,netdisk",
                "authorized_paths": ["/apps/demo"],
                "account": {"baidu_name": "用户", "uk": "999"},
            }
        raise AssertionError(f"未预期的请求路径：{path}")

    monkeypatch.setattr(client_module.WebApiClient, "request", fake_request)


def test_cli_version_json() -> None:
    result = runner.invoke(cli_app, ["--json", "version"])
    assert result.exit_code == int(ExitCode.SUCCESS)
    payload = json.loads(result.stdout)
    assert payload["success"] is True
    assert payload["data"]["version"] == __version__


def test_cli_login_saves_credentials(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_web(monkeypatch)

    result = runner.invoke(
        cli_app,
        ["--json", "login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    payload = json.loads(result.stdout)
    assert payload["data"]["server"] == "https://a.example"
    assert payload["data"]["account"]["authorized"] is True

    saved = _file_store(cli_config_dir).load()
    assert saved is not None
    assert saved.api_key == "bdmk_test"
    assert saved.device_uid == "d1"
    # 已授权账号登录时顺手缓存了 Access Token
    assert saved.access_token == "tok-1"
    assert saved.token_version == 1


def test_cli_auth_status_after_login(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_web(monkeypatch)
    runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    result = runner.invoke(cli_app, ["--json", "auth", "status"])
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    payload = json.loads(result.stdout)
    assert payload["data"]["authenticated"] is True
    assert payload["data"]["token_cached"] is True


def test_cli_auth_status_renders_authorized_paths(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_web(monkeypatch)
    runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    result = runner.invoke(cli_app, ["auth", "status"])

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert "授权目录" in result.stdout
    assert "/apps/demo" in result.stdout


def test_cli_auth_status_unauthenticated(cli_config_dir: Path) -> None:
    result = runner.invoke(cli_app, ["--json", "auth", "status"])
    assert result.exit_code == int(ExitCode.UNAUTHENTICATED)
    payload = json.loads(result.stdout)
    assert payload["data"]["authenticated"] is False


def test_cli_logout_clears_credentials(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_web(monkeypatch)
    runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    result = runner.invoke(cli_app, ["--json", "logout"])
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    payload = json.loads(result.stdout)
    assert payload["data"]["logged_out"] is True
    assert _file_store(cli_config_dir).load() is None


def test_cli_login_maps_api_error(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(self: WebApiClient, *args: object, **kwargs: object) -> object:
        raise CliError("API Key 无效", exit_code=ExitCode.UNAUTHENTICATED)

    monkeypatch.setattr(client_module.WebApiClient, "request", fake_request)

    result = runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "invalid"],
    )
    assert result.exit_code == int(ExitCode.UNAUTHENTICATED)


def test_cli_auth_status_reads_local_cache_only(cli_config_dir: Path) -> None:
    store = _file_store(cli_config_dir)
    store.save(
        Credentials(
            server="https://a.example",
            api_key="bdmk_test",
            access_token="old",
            access_token_expires_at=int(time.time()) + 3600,
            token_version=1,
        )
    )

    result = runner.invoke(cli_app, ["--json", "auth", "status"])
    assert result.exit_code == int(ExitCode.SUCCESS), result.output

    reloaded = store.load()
    assert reloaded is not None
    assert reloaded.token_version == 1
    assert reloaded.access_token == "old"
    payload = json.loads(result.stdout)["data"]
    assert payload["token_version"] == 1
    assert payload["token_cached"] is False


def test_cli_device_list(cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_web(monkeypatch)
    runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    result = runner.invoke(cli_app, ["--json", "device", "list"])
    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    payload = json.loads(result.stdout)
    assert payload["data"]["device"]["device_uid"] == "d1"
    assert payload["data"]["authorized_paths"] == ["/apps/demo"]


# --------------------------------------------------------------------------
# 需求 9.2 / 11.3：凭证后端透明化与敏感输出保护
# --------------------------------------------------------------------------
def test_cli_login_reports_backend_and_warns(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """透明展示实际使用的凭证后端，并对命令行明文 API Key 给出安全提示。"""
    _patch_web(monkeypatch)

    result = runner.invoke(
        cli_app,
        ["--json", "login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert json.loads(result.stdout)["data"]["backend"] == "file"
    # 安全提示写入标准错误，不污染 --json 的标准输出
    assert "Shell 历史" in result.stderr


def test_cli_auth_status_reports_backend(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_web(monkeypatch)
    runner.invoke(
        cli_app,
        ["login", "--server", "https://a.example", "--api-key", "bdmk_test"],
    )

    result = runner.invoke(cli_app, ["--json", "auth", "status"])

    assert result.exit_code == int(ExitCode.SUCCESS), result.output
    assert json.loads(result.stdout)["data"]["backend"] == "file"


def test_cli_output_never_leaks_credentials(
    cli_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API Key 与百度 Access Token 不得出现在命令输出中。"""
    _patch_web(monkeypatch)

    login_result = runner.invoke(
        cli_app,
        ["--json", "login", "--server", "https://a.example", "--api-key", "bdmk_secret_key"],
    )
    status_result = runner.invoke(cli_app, ["--json", "auth", "status"])

    for result in (login_result, status_result):
        assert result.exit_code == int(ExitCode.SUCCESS), result.output
        assert "bdmk_secret_key" not in result.stdout
        assert "tok-1" not in result.stdout
