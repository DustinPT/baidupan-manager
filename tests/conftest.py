"""测试夹具。

每个测试使用独立的临时数据目录与数据库引擎，避免相互污染。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from bdm_core.config import Settings
from bdm_core.crypto import generate_key
from bdm_web import db as db_module


@pytest.fixture(autouse=True)
def _reset_db_engine() -> Iterator[None]:
    """确保每个测试使用全新的数据库引擎。"""
    db_module.dispose_engine()
    yield
    db_module.dispose_engine()


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """屏蔽仓库根目录的 ``.env``，避免开发者本地配置污染测试。

    pydantic-settings 在直接构造 ``Settings(...)`` 时仍会读取 ``.env``，
    导致本地已配置的初始管理员、百度应用等泄漏进测试。测试期间统一将
    ``env_file`` 置空，仅使用显式传入的参数与默认值。
    """
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    """构造指向临时目录的测试配置。"""
    return Settings(
        env="development",
        data_dir=tmp_path / "data",
        secret_key="test-secret-key-for-session-signing",
        encryption_key=generate_key(),
        init_admin_username="admin",
        init_admin_password="admin-password-123",
        public_base_url="http://testserver",
        baidu_app_key="test-app-key",
        baidu_secret_key="test-secret-key",
        baidu_app_name="test-app-name",
        token_scheduler_enabled=False,
    )
