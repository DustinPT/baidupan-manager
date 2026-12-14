"""凭证加密工具。

使用 Fernet（AES-128-CBC + HMAC-SHA256）对百度 Access Token、Refresh Token
等敏感字段做对称加密。加密密钥仅存于服务端环境变量或密钥文件，绝不写入数据库、
响应体或下发给 CLI（需求 11.2）。

命令行生成新密钥::

    uv run python -m bdm_core.crypto
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from bdm_core.errors import ApiCode, BdmError


class CredentialCipher:
    """基于 Fernet 的凭证加解密器。"""

    def __init__(self, key: str) -> None:
        """使用 base64 编码的 Fernet 密钥初始化。

        :param key: 44 位 base64 字符串形式的 Fernet 密钥。
        :raises BdmError: 当密钥格式非法时抛出。
        """
        if not key:
            raise BdmError(ApiCode.CREDENTIAL_ERROR, "未配置凭证加密密钥")
        try:
            self._fernet = Fernet(key.encode("utf-8"))
        except (ValueError, TypeError) as exc:  # pragma: no cover - 配置错误
            raise BdmError(ApiCode.CREDENTIAL_ERROR, "凭证加密密钥格式非法") from exc

    def encrypt(self, plaintext: str) -> str:
        """加密明文字符串，返回 base64 密文。"""
        if plaintext == "":
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        """解密密文，返回明文。

        :raises BdmError: 密文被篡改或密钥不匹配时抛出。
        """
        if token == "":
            return ""
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise BdmError(ApiCode.CREDENTIAL_ERROR, "凭证解密失败") from exc


def generate_key() -> str:
    """生成一个新的 Fernet 密钥（base64 字符串）。"""
    return Fernet.generate_key().decode("ascii")


def main() -> None:
    """打印一个可直接写入 ``BDM_ENCRYPTION_KEY`` 的新密钥。"""
    print(generate_key())


if __name__ == "__main__":
    main()
