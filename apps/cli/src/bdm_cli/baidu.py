"""CLI 侧百度 API 会话（需求 5.1、4.7）。

从本地凭证获取可用的百度 Access Token，构建百度网盘客户端，并在百度返回
Token 失效错误时强制刷新后有限次数重试。所有文件类命令通过 :class:`BaiduSession`
访问百度 API，避免在每个命令中重复处理 Token 生命周期与客户端关闭。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, cast

from bdm_baidu.client import BaiduPanClient
from bdm_baidu.errors import BaiduApiError
from bdm_cli.baidu_guard import AuthorizedBaiduClient
from bdm_cli.context import CliContext
from bdm_cli.store import Credentials
from bdm_cli.token import TokenManager

T = TypeVar("T")

# Token 失效后允许的最大重试次数
MAX_TOKEN_RETRY = 1


class BaiduSession:
    """百度 API 会话：管理 Token 有效性、客户端构建与失效重试。

    :param context: CLI 运行上下文。
    :param credentials: 可选的本地凭证；缺省时从上下文读取（未登录即报错）。
    """

    def __init__(self, context: CliContext, credentials: Credentials | None = None) -> None:
        self._context = context
        self._manager = TokenManager(context)
        self._credentials = credentials or context.require_credentials()
        self._client: BaiduPanClient | None = None
        self._guarded_client: AuthorizedBaiduClient | None = None

    @property
    def credentials(self) -> Credentials:
        """当前使用的本地凭证。"""
        return self._credentials

    def ensure_token(self, *, force: bool = False) -> str:
        """确保本地持有有效 Access Token 并返回。"""
        return self._manager.access_token(credentials=self._credentials, force=force).access_token

    def client(self) -> AuthorizedBaiduClient:
        """返回百度网盘客户端（惰性创建，复用同一连接）。"""
        if self._client is None:
            self._client = BaiduPanClient(self.ensure_token())
        if self._guarded_client is None:
            self._guarded_client = AuthorizedBaiduClient(
                self._client, self._credentials.authorized_paths
            )
        return self._guarded_client

    def execute(self, func: Callable[[BaiduPanClient], T]) -> T:
        """执行百度 API 调用；Token 失效时强制刷新后重试（有限次数）。

        :param func: 接收 :class:`BaiduPanClient` 并返回结果的调用。
        """
        try:
            return func(cast(BaiduPanClient, self.client()))
        except BaiduApiError as exc:
            if not exc.token_expired or MAX_TOKEN_RETRY <= 0:
                raise
        # Token 明确失效：强制刷新后重建客户端重试一次
        return func(cast(BaiduPanClient, self._rebuild()))

    def _rebuild(self) -> AuthorizedBaiduClient:
        """强制刷新 Token 并重建客户端。"""
        token = self.ensure_token(force=True)
        if self._client is not None:
            self._client.close()
        self._client = BaiduPanClient(token)
        self._guarded_client = AuthorizedBaiduClient(
            self._client, self._credentials.authorized_paths
        )
        return self._guarded_client

    def set_authorized_paths(self, paths: list[str], *, persist: bool = False) -> None:
        """更新当前会话使用的授权目录。"""
        updated = [str(path) for path in paths]
        if updated == list(self._credentials.authorized_paths or []):
            return
        self._credentials.authorized_paths = updated
        if persist:
            self._context.store.save(self._credentials)
        if self._client is not None:
            self._guarded_client = AuthorizedBaiduClient(self._client, updated)

    def close(self) -> None:
        """关闭客户端连接。"""
        if self._client is not None:
            self._client.close()
            self._client = None
        self._guarded_client = None
