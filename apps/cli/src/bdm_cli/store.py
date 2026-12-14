"""CLI 本地凭证存储（需求 4.4、11.3）。

优先使用操作系统密钥管理设施保存 API Key 与百度 Access Token：

- macOS：Keychain
- Windows：Credential Manager
- Linux 桌面：Secret Service

当系统密钥设施不可用时（例如无图形界面的服务器），退化为受限权限的本地文件：
文件权限限制为当前用户可读写，且保存位置为系统用户配置目录，绝不落在项目目录或
版本控制目录中。

凭证按 Web 服务地址区分，本地另有非敏感的 ``state.json`` 记录当前活动服务与
已知服务列表。Access Token 采用安全覆盖方式更新，并支持本地清除。
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import user_config_dir

from bdm_cli.errors import CliError
from bdm_core.errors import ExitCode

SERVICE_NAME = "bdm-cli"
LEGACY_SERVICE_NAMES = ("bdm",)
_CREDENTIALS_FILE = "credentials.json"
_STATE_FILE = "state.json"

# 自动化/CI 场景下的覆盖开关（需求 4.4「支持非交互式自动化环境」）
CONFIG_DIR_ENV = "BDM_CLI_CONFIG_DIR"
KEYRING_ENV = "BDM_CLI_KEYRING"


def _env_prefer_keyring(default: bool) -> bool:
    """读取环境变量开关，判断是否启用系统密钥设施。"""
    raw = os.environ.get(KEYRING_ENV)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_config_dir() -> Path | None:
    """读取环境变量指定的配置目录。"""
    raw = os.environ.get(CONFIG_DIR_ENV)
    return Path(raw) if raw else None


@dataclass(slots=True)
class Credentials:
    """一条 CLI 凭证记录（按 Web 服务地址区分）。"""

    server: str
    api_key: str
    device_uid: str = ""
    device_name: str = ""
    baidu_name: str = ""
    uk: str = ""
    scope: str = ""
    authorized_paths: list[str] = field(default_factory=list)
    access_token: str = ""
    access_token_expires_at: int = 0
    token_version: int = 0
    updated_at: int = 0

    def to_json(self) -> str:
        """序列化为 JSON 字符串。"""
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> Credentials:
        """从 JSON 字符串反序列化，字段缺失时使用默认值。"""
        data = json.loads(raw)
        return cls(
            server=str(data.get("server") or ""),
            api_key=str(data.get("api_key") or ""),
            device_uid=str(data.get("device_uid") or ""),
            device_name=str(data.get("device_name") or ""),
            baidu_name=str(data.get("baidu_name") or ""),
            uk=str(data.get("uk") or ""),
            scope=str(data.get("scope") or ""),
            authorized_paths=[str(p) for p in data.get("authorized_paths") or []],
            access_token=str(data.get("access_token") or ""),
            access_token_expires_at=int(data.get("access_token_expires_at") or 0),
            token_version=int(data.get("token_version") or 0),
            updated_at=int(data.get("updated_at") or 0),
        )


def _keyring_available() -> bool:
    """判断当前环境是否存在可用的系统密钥管理设施。"""
    try:
        import keyring
        from keyring.backends import fail

        backend = keyring.get_keyring()
        return not isinstance(backend, fail.Keyring)
    except Exception:  # noqa: BLE001 - 无可用后端时一律退化
        return False


class CredentialStore:
    """本地凭证存储。

    :param prefer_keyring: 是否优先使用系统密钥设施。
    :param config_dir: 自定义配置目录，主要用于测试。
    """

    def __init__(
        self,
        *,
        prefer_keyring: bool = True,
        config_dir: Path | str | None = None,
    ) -> None:
        resolved = Path(config_dir) if config_dir is not None else _env_config_dir()
        self._dir: Path = resolved if resolved is not None else Path(user_config_dir("bdm"))
        self._use_keyring = prefer_keyring and _env_prefer_keyring(True) and _keyring_available()
        self._credentials_file = self._dir / _CREDENTIALS_FILE
        self._state_file = self._dir / _STATE_FILE

    @property
    def backend(self) -> str:
        """当前使用的存储后端名称。"""
        return "keyring" if self._use_keyring else "file"

    @property
    def config_dir(self) -> Path:
        """当前使用的配置目录，供传输任务状态等本地数据复用。"""
        return self._dir

    # ---------- 读取 ----------
    def load(self, server: str | None = None) -> Credentials | None:
        """加载指定服务的凭证；未指定时使用当前活动服务。"""
        target = server or self.active_server()
        if not target:
            return None
        raw = self._read_secret(target)
        if not raw:
            return None
        return Credentials.from_json(raw)

    def active_server(self) -> str:
        """返回当前活动的 Web 服务地址。"""
        return str(self._read_state().get("active") or "")

    def list_servers(self) -> list[str]:
        """返回已保存凭证的服务地址列表。"""
        state = self._read_state()
        servers = [str(s) for s in state.get("servers") or []]
        if servers:
            return servers
        if not self._use_keyring:
            return sorted(self._read_file_map().keys())
        return []

    # ---------- 写入 ----------
    def save(self, credentials: Credentials) -> None:
        """保存或安全覆盖凭证，并将该服务设为活动服务。"""
        self._write_secret(credentials.server, credentials.to_json())
        state = self._read_state()
        servers = list(dict.fromkeys([*(state.get("servers") or []), credentials.server]))
        self._write_state({"active": credentials.server, "servers": servers})

    def clear(self, server: str | None = None) -> bool:
        """清除指定服务的本地凭证，返回是否确实清除了记录。"""
        target = server or self.active_server()
        if not target:
            return False
        removed = self._delete_secret(target)
        state = self._read_state()
        servers = [s for s in state.get("servers") or [] if s != target]
        active = "" if state.get("active") == target else str(state.get("active") or "")
        if not active and servers:
            active = servers[0]
        self._write_state({"active": active, "servers": servers})
        return removed

    # ---------- 密钥设施 ----------
    def _read_secret(self, server: str) -> str | None:
        if self._use_keyring:
            return self._keyring_get(server)
        return self._read_file_map().get(server)

    def _write_secret(self, server: str, value: str) -> None:
        if self._use_keyring:
            self._keyring_set(server, value)
            return
        mapping = self._read_file_map()
        mapping[server] = value
        self._write_json_secure(self._credentials_file, mapping)

    def _delete_secret(self, server: str) -> bool:
        if self._use_keyring:
            return self._keyring_delete(server)
        mapping = self._read_file_map()
        if server not in mapping:
            return False
        del mapping[server]
        self._write_json_secure(self._credentials_file, mapping)
        return True

    def _keyring_get(self, server: str) -> str | None:
        import keyring

        try:
            value = keyring.get_password(SERVICE_NAME, server)
            if value:
                return value
            for legacy_name in LEGACY_SERVICE_NAMES:
                value = keyring.get_password(legacy_name, server)
                if value:
                    return value
            return None
        except Exception as exc:  # noqa: BLE001
            raise CliError(
                "无法读取系统凭证存储，请检查系统密钥管理设施",
                exit_code=ExitCode.GENERAL,
            ) from exc

    def _keyring_set(self, server: str, value: str) -> None:
        import keyring

        try:
            keyring.set_password(SERVICE_NAME, server, value)
        except Exception as exc:  # noqa: BLE001
            raise CliError(
                "无法写入系统凭证存储，请检查系统密钥管理设施",
                exit_code=ExitCode.GENERAL,
            ) from exc

    def _keyring_delete(self, server: str) -> bool:
        import keyring
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(SERVICE_NAME, server)
        except PasswordDeleteError:
            return False
        except Exception as exc:  # noqa: BLE001
            raise CliError(
                "无法清除系统凭证存储中的记录",
                exit_code=ExitCode.GENERAL,
            ) from exc
        return True

    # ---------- 文件后端 ----------
    def _read_file_map(self) -> dict[str, str]:
        if not self._credentials_file.exists():
            return {}
        try:
            data = json.loads(self._credentials_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _read_state(self) -> dict[str, Any]:
        if not self._state_file.exists():
            return {}
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_state(self, state: dict[str, Any]) -> None:
        self._write_json_secure(self._state_file, state)

    def _write_json_secure(self, path: Path, payload: object) -> None:
        """以仅当前用户可读写的方式写入 JSON 文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
        os.chmod(path, 0o600)
