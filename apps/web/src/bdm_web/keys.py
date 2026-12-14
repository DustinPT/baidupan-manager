"""服务端密钥引导。

会话签名密钥与凭证加密密钥优先取自环境变量；未配置时在数据目录下生成并
持久化（文件权限 0600），保证加密密钥独立于数据库存储（需求 11.2）。
"""

from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from bdm_core.config import Settings
from bdm_core.crypto import generate_key


def _load_or_create(path: Path, factory: Callable[[], str]) -> str:
    """从文件读取密钥，不存在则生成并写入。"""
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = factory()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
        os.chmod(path, 0o600)
    return value


def resolve_secret_key(settings: Settings) -> str:
    """解析会话签名密钥。"""
    if settings.secret_key:
        return settings.secret_key
    return _load_or_create(settings.secret_key_path, lambda: secrets.token_urlsafe(48))


def resolve_encryption_key(settings: Settings) -> str:
    """解析凭证加密密钥（Fernet）。"""
    if settings.encryption_key:
        return settings.encryption_key
    return _load_or_create(settings.encryption_key_path, generate_key)
