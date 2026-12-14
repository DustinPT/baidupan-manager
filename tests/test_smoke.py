"""工程基线冒烟测试：验证工作区包可导入且核心工具可用。"""

from __future__ import annotations

import re

from bdm_core import __version__
from bdm_core.crypto import CredentialCipher, generate_key
from bdm_core.errors import ApiCode, BdmError, ExitCode
from bdm_core.logging import redact
from bdm_core.security import (
    generate_api_key,
    hash_password,
    verify_api_key,
    verify_password,
)


def test_version_present() -> None:
    assert re.match(r"^\d+\.\d+\.\d+$", __version__)


def test_error_maps_status_and_exit_code() -> None:
    err = BdmError(ApiCode.UNAUTHENTICATED, "未认证")
    assert err.http_status == 401
    assert err.exit_code == ExitCode.UNAUTHENTICATED


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("s3cret-password")
    assert hashed != "s3cret-password"
    assert verify_password("s3cret-password", hashed)
    assert not verify_password("wrong", hashed)


def test_api_key_generation_and_verification() -> None:
    plain, hashed, digest = generate_api_key()
    assert plain.startswith("bdmk_")
    assert hashed != plain
    assert digest.startswith("…")
    assert verify_api_key(plain, hashed)
    assert not verify_api_key(plain + "x", hashed)


def test_credential_cipher_roundtrip() -> None:
    cipher = CredentialCipher(generate_key())
    token = cipher.encrypt("baidu-access-token")
    assert token != "baidu-access-token"
    assert cipher.decrypt(token) == "baidu-access-token"


def test_redact_sensitive_values() -> None:
    text = "GET https://api.example.com/x?access_token=abcdef&code=xyz X-API-Key: bdmk_secret"
    cleaned = redact(text)
    assert "abcdef" not in cleaned
    assert "xyz" not in cleaned
    assert "bdmk_secret" not in cleaned
    assert "***REDACTED***" in cleaned
