"""CLI 本地凭证存储（需求 4.4、11.3）。

所有平台统一使用受限权限的本地文件保存 API Key 与百度 Access Token：

- 配置目录权限固定为 ``0700``
- 加密密钥文件权限固定为 ``0600``
- 凭证文件与状态文件权限固定为 ``0600``
- 保存位置位于系统用户配置目录，绝不落在项目目录或版本控制目录中

敏感凭证内容使用 Fernet 加密后写入 ``credentials.json``；加密密钥独立保存在
同一配置目录下的 ``encryption_key`` 文件中。凭证按 Web 服务地址区分，本地另有
非敏感的 ``state.json`` 记录当前活动服务与已知服务列表。Access Token 采用安全
覆盖方式更新，并支持本地清除。
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from platformdirs import user_config_dir

from bdm_cli.errors import CliError
from bdm_core.crypto import CredentialCipher, generate_key

_CREDENTIALS_FILE = "credentials.json"
_STATE_FILE = "state.json"
_KEY_FILE = "encryption_key"

# 自动化/CI 场景下允许通过环境变量覆盖配置目录（需求 4.4「支持非交互式自动化环境」）
CONFIG_DIR_ENV = "BDM_CLI_CONFIG_DIR"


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


class CredentialStore:
    """本地凭证存储。

    :param config_dir: 自定义配置目录，主要用于测试。
    """

    def __init__(
        self,
        *,
        config_dir: Path | str | None = None,
    ) -> None:
        resolved = Path(config_dir) if config_dir is not None else _env_config_dir()
        self._dir: Path = resolved if resolved is not None else Path(user_config_dir("bdm"))
        self._credentials_file = self._dir / _CREDENTIALS_FILE
        self._state_file = self._dir / _STATE_FILE
        self._key_file = self._dir / _KEY_FILE
        self._cipher: CredentialCipher | None = None

    @property
    def backend(self) -> str:
        """当前使用的存储后端名称。"""
        return "file"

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
        return sorted(self._read_file_map().keys())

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

    def _read_secret(self, server: str) -> str | None:
        raw = self._read_file_map().get(server)
        if not raw:
            return None
        if self._looks_like_legacy_plaintext(raw):
            try:
                # 兼容早期明文文件格式，并在读取时自动迁移为密文。
                Credentials.from_json(raw)
                self._write_secret(server, raw)
                return raw
            except Exception as exc:  # noqa: BLE001 - 本地文件损坏时统一报错
                raise CliError("本地凭证文件损坏，请重新执行 bdm-cli login") from exc
        try:
            return self._get_cipher().decrypt(raw)
        except Exception as exc:  # noqa: BLE001 - 统一转换为面向用户的本地错误
            raise CliError("本地凭证解密失败，请重新执行 bdm-cli login") from exc

    def _write_secret(self, server: str, value: str) -> None:
        mapping = self._read_file_map()
        try:
            mapping[server] = self._get_cipher().encrypt(value)
        except Exception as exc:  # noqa: BLE001 - 统一转换为面向用户的本地错误
            raise CliError("无法写入本地加密凭证，请检查配置目录权限") from exc
        self._write_json_secure(self._credentials_file, mapping)

    def _delete_secret(self, server: str) -> bool:
        mapping = self._read_file_map()
        if server not in mapping:
            return False
        del mapping[server]
        self._write_json_secure(self._credentials_file, mapping)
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

    def _get_cipher(self) -> CredentialCipher:
        """懒加载本地凭证加解密器。"""
        if self._cipher is None:
            try:
                self._cipher = CredentialCipher(self._load_or_create_key())
            except Exception as exc:  # noqa: BLE001 - 密钥损坏或格式错误时统一提示
                raise CliError(
                    "本地凭证加密密钥不可用，请删除配置目录中的 encryption_key 后重新登录"
                ) from exc
        return self._cipher

    def _load_or_create_key(self) -> str:
        """读取本地凭证加密密钥，不存在则生成一份新密钥。"""
        if self._key_file.exists():
            value = self._key_file.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = generate_key()
        self._write_text_secure(self._key_file, value)
        return value

    def _write_text_secure(self, path: Path, value: str) -> None:
        """以受限权限写入纯文本文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(value, encoding="utf-8")
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(tmp, 0o600)
        tmp.replace(path)
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(path, 0o600)

    def _looks_like_legacy_plaintext(self, value: str) -> bool:
        """判断文件项是否仍是旧版明文 JSON。"""
        return value.lstrip().startswith("{")

    def _write_json_secure(self, path: Path, payload: object) -> None:
        """以仅当前用户可读写的方式写入 JSON 文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(tmp, 0o600)
        tmp.replace(path)
        with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
            os.chmod(path, 0o600)
