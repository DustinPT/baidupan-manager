"""安全工具：密码哈希、API Key 与随机数生成、常量时间比较。

- 管理员密码使用 Argon2id 哈希（需求 3.1.1）。
- CLI API Key 使用高强度随机熵生成，服务端仅保存 SHA-256 哈希与末尾摘要
  （需求 4.3.1），高熵令牌无需慢哈希。
- OAuth ``state`` 使用密码学安全随机数（需求 3.2.2）。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# argon2-cffi 的默认类型即为 Argon2id
_hasher = PasswordHasher()

# API Key 前缀，便于识别与日志脱敏
API_KEY_PREFIX = "bdmk_"
# 原始随机熵不低于 32 字节（需求 4.3.1）
API_KEY_ENTROPY_BYTES = 32
# 摘要保留长度
_DIGEST_LENGTH = 6


def hash_password(password: str) -> str:
    """使用 Argon2id 计算密码哈希。"""
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """校验密码是否与哈希匹配，任何异常均视为校验失败。"""
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """判断已有哈希是否需要按当前参数重新计算。"""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (VerificationError, InvalidHashError):
        return True


def generate_api_key() -> tuple[str, str, str]:
    """生成 CLI API Key。

    :return: ``(明文, 哈希, 摘要)``。明文只在生成时返回一次，服务端仅持久化哈希与摘要。
    """
    plain = API_KEY_PREFIX + secrets.token_urlsafe(API_KEY_ENTROPY_BYTES)
    return plain, hash_api_key(plain), api_key_digest(plain)


def hash_api_key(plain: str) -> str:
    """计算 API Key 的 SHA-256 哈希（十六进制）。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def api_key_digest(plain: str) -> str:
    """返回 API Key 末尾摘要，用于管理页面展示与人工核对。"""
    visible = plain[-_DIGEST_LENGTH:] if len(plain) >= _DIGEST_LENGTH else plain
    return f"…{visible}"


def verify_api_key(plain: str, expected_hash: str) -> bool:
    """以常量时间比较方式校验 API Key。"""
    if not plain or not expected_hash:
        return False
    return hmac.compare_digest(hash_api_key(plain), expected_hash)


def generate_state(length: int = 32) -> str:
    """生成 OAuth ``state`` 随机串（密码学安全）。"""
    return secrets.token_urlsafe(length)


def generate_token(length: int = 32) -> str:
    """生成通用随机令牌。"""
    return secrets.token_urlsafe(length)


def constant_time_compare(a: str, b: str) -> bool:
    """常量时间字符串比较，用于校验 state、CSRF token 等。"""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
