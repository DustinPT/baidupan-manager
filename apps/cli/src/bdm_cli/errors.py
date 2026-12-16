"""CLI 错误类型与退出码映射（需求 8.5）。

CLI 侧错误有两类来源：

- 本地错误（未登录、凭证存储失败、参数错误等），统一由 :class:`CliError` 表达。
- Web 服务返回的业务错误，由 :class:`bdm_core.errors.BdmError` 表达。

两者都携带明确的进程退出码，保证所有命令的退出码语义一致。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol

import typer

from bdm_core.errors import BdmError, ExitCode


class ErrorReporter(Protocol):
    """能够向标准错误输出错误提示的对象。"""

    def error(self, message: str) -> None:
        """输出一条错误提示。"""
        ...


class CliError(Exception):
    """CLI 本地错误。

    :param message: 面向用户的错误描述，不得包含任何敏感凭证。
    :param exit_code: 进程退出码。
    :param api_code: 由 Web 业务错误映射而来的业务错误码；本地错误为 0。
    """

    def __init__(
        self,
        message: str,
        *,
        exit_code: ExitCode = ExitCode.GENERAL,
        api_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.api_code = api_code


def exit_code_for(error: Exception) -> ExitCode:
    """将异常映射为 CLI 退出码。"""
    if isinstance(error, CliError):
        return error.exit_code
    if isinstance(error, BdmError):
        return error.exit_code
    return ExitCode.GENERAL


@contextmanager
def guard(reporter: ErrorReporter) -> Iterator[None]:
    """统一捕获命令异常并转换为退出码。

    中断（``KeyboardInterrupt``）视为用户取消；本地错误与业务错误映射为
    对应退出码，并在标准错误输出面向用户的提示。
    """
    try:
        yield
    except typer.Exit:
        raise
    except KeyboardInterrupt as exc:  # 用户中断视为取消
        raise typer.Exit(code=int(ExitCode.CANCELLED)) from exc
    except CliError as exc:
        reporter.error(exc.message)
        raise typer.Exit(code=int(exc.exit_code)) from exc
    except BdmError as exc:
        reporter.error(exc.message)
        raise typer.Exit(code=int(exc.exit_code)) from exc
