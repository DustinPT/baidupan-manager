"""CLI 百度 Token 同步（需求 4.7、5.3）。

CLI 本地缓存百度 Access Token 及其过期时间与全局 token_version：

- 启动或执行需要 Token 的命令时，若本地 Token 已过期，则向 Web 服务请求最新 Token。
- 本地缓存有效期最长 5 分钟；即使服务端返回更长的百度 Token 有效期，CLI 也只在
  5 分钟内复用本地缓存。
- 为避免命中服务端 Token 的临界过期点，本地缓存判定会额外预留一段 skew 余量。
- 当 Web 服务返回的 token_version 与本地不一致（例如发生全局轮换）时，使本地
  缓存的 Token 失效并在下次使用时重新获取。
- 当百度 API 明确返回 Token 失效错误时，命令可强制刷新后有限次数重试。
"""

from __future__ import annotations

import time

from bdm_cli.client import WebApiClient
from bdm_cli.context import CliContext
from bdm_cli.store import Credentials

# CLI 本地缓存百度 Access Token 的最长复用时长（5 分钟）
MAX_CACHE_SECONDS = 300
# 服务端真实过期时间的安全余量，避免使用临界过期 Token
REFRESH_SKEW_SECONDS = 60


def token_effective_expires_at(credentials: Credentials) -> int:
    """返回当前 CLI 本地缓存策略下的实际过期时间戳。"""
    if credentials.access_token_expires_at <= 0:
        return 0
    if credentials.updated_at <= 0:
        return 0
    cache_expires_at = credentials.updated_at + MAX_CACHE_SECONDS
    server_expires_at = credentials.access_token_expires_at - REFRESH_SKEW_SECONDS
    return min(server_expires_at, cache_expires_at)


def token_needs_refresh(credentials: Credentials) -> bool:
    """判断本地缓存的 Access Token 是否需要刷新。"""
    if not credentials.access_token:
        return True
    if credentials.access_token_expires_at <= 0:
        return True
    if credentials.updated_at <= 0:
        return True

    return token_effective_expires_at(credentials) <= int(time.time())


class TokenManager:
    """百度 Access Token 的获取、缓存与版本同步。

    :param context: CLI 运行上下文，用于读取/保存凭证并构建客户端。
    """

    def __init__(self, context: CliContext) -> None:
        self._context = context

    def access_token(self, *, credentials: Credentials, force: bool = False) -> Credentials:
        """确保本地凭证携带有效 Access Token 并返回更新后的凭证。

        :param credentials: 当前本地凭证。
        :param force: 忽略本地缓存强制刷新（Token 失效后重试场景）。
        """
        if not force and not token_needs_refresh(credentials):
            return credentials
        return self.refresh(credentials=credentials)

    def refresh(self, *, credentials: Credentials) -> Credentials:
        """向 Web 服务请求最新 Token 并安全覆盖本地凭证。"""
        client: WebApiClient = self._context.client(
            server=credentials.server, api_key=credentials.api_key
        )
        data = client.baidu_token()

        credentials.access_token = str(data.get("access_token") or "")
        credentials.access_token_expires_at = int(data.get("expires_at") or 0)
        credentials.updated_at = int(time.time())
        credentials.token_version = int(data.get("token_version") or 0)
        credentials.scope = str(data.get("scope") or credentials.scope)
        paths = data.get("authorized_paths")
        if isinstance(paths, list):
            credentials.authorized_paths = [str(p) for p in paths]
        account = data.get("account") or {}
        if isinstance(account, dict):
            credentials.baidu_name = str(account.get("baidu_name") or credentials.baidu_name)
            credentials.uk = str(account.get("uk") or credentials.uk)

        self._context.store.save(credentials)
        return credentials

    @staticmethod
    def sync_token_version(credentials: Credentials, server_token_version: int) -> bool:
        """同步 Web 服务返回的全局 token_version。

        版本不一致说明发生全局轮换，本地缓存的 Access Token 可能已失效，
        返回 ``True`` 表示已使本地缓存失效，需要重新获取。

        :param credentials: 当前本地凭证，将被就地更新。
        :param server_token_version: Web 服务返回的最新 token_version。
        """
        if server_token_version == credentials.token_version:
            return False
        credentials.token_version = server_token_version
        # 版本变化：丢弃本地缓存的 Token 与过期时间，强制下次重新获取
        credentials.access_token = ""
        credentials.access_token_expires_at = 0
        credentials.updated_at = 0
        return True
