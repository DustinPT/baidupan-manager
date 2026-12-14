"""CLI 运行上下文（需求 8.3）。

汇总全局参数解析结果，并提供构建 Web 客户端、读取本地凭证等共享能力，
供各命令通过 Typer 的 ``ctx.obj`` 访问。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from bdm_cli.client import DEFAULT_TIMEOUT, WebApiClient
from bdm_cli.errors import CliError
from bdm_cli.output import Renderer
from bdm_cli.store import Credentials, CredentialStore
from bdm_core.errors import ExitCode


@dataclass(slots=True)
class CliContext:
    """命令共享上下文。

    :param renderer: 输出渲染器。
    :param store: 本地凭证存储。
    :param server: 命令行指定的 Web 服务地址，空表示回退到本地记录或环境变量。
    :param timeout: 请求超时秒数。
    :param no_progress: 是否关闭进度显示。
    :param assume_yes: 是否自动确认破坏性操作。
    :param overwrite: 是否覆盖目标文件。
    :param resume: 是否恢复未完成任务。
    :param parallel: 并发数，0 表示使用默认值。
    """

    renderer: Renderer
    store: CredentialStore
    server: str = ""
    timeout: float = DEFAULT_TIMEOUT
    no_progress: bool = False
    assume_yes: bool = False
    overwrite: bool = False
    resume: bool = False
    parallel: int = 0
    _clients: list[WebApiClient] = field(default_factory=list, repr=False)

    def client(self, *, server: str = "", api_key: str = "", timeout: float = 0.0) -> WebApiClient:
        """构建 Web 客户端并登记，命令结束后统一关闭。

        :raises CliError: 未配置 Web 服务地址时抛出。
        """
        resolved = (server or self.server or self.store.active_server()).strip()
        if not resolved:
            raise CliError(
                "尚未配置 Web 服务地址，请先执行 bdm-cli login",
                exit_code=ExitCode.UNAUTHENTICATED,
            )
        client = WebApiClient(
            resolved,
            api_key=api_key,
            timeout=timeout or self.timeout,
        )
        self._clients.append(client)
        return client

    def require_credentials(self) -> Credentials:
        """读取本地凭证，未登录时抛出认证错误。

        :raises CliError: 尚无有效本地凭证时抛出。
        """
        credentials = self.store.load(self.server or None)
        if credentials is None or not credentials.api_key:
            raise CliError(
                "尚未登录，请先执行 bdm-cli login",
                exit_code=ExitCode.UNAUTHENTICATED,
            )
        return credentials

    def close(self) -> None:
        """关闭上下文内创建的全部客户端。"""
        for client in self._clients:
            client.close()
        self._clients.clear()
