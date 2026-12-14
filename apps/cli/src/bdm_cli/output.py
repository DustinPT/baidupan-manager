"""CLI 输出渲染（需求 8.4）。

统一处理人类可读输出与 ``--json`` 输出：

- ``--json``：向标准输出写入合法 JSON 信封，不混入任何进度条、日志或调试信息。
- 人类可读：调用调用方提供的渲染函数输出表格或文本。
- 提示、警告、错误：写入标准错误，避免污染 ``--json`` 的管道输出。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from rich.console import Console


class Renderer:
    """命令输出渲染器。

    :param json_output: 是否启用 JSON 输出模式。
    :param quiet: 安静模式，抑制非结果类提示。
    """

    def __init__(self, *, json_output: bool = False, quiet: bool = False) -> None:
        self.json_output = json_output
        self.quiet = quiet
        self._stdout = Console()
        self._stderr = Console(stderr=True)

    @property
    def console(self) -> Console:
        """人类可读模式下的标准输出控制台。"""
        return self._stdout

    def emit(self, data: Any, *, render: Callable[[Console], None] | None = None) -> None:
        """输出命令结果。

        JSON 模式下写标准输出；人类模式下调用 ``render`` 完成格式化输出。
        """
        if self.json_output:
            payload = {
                "success": True,
                "code": 0,
                "message": "success",
                "data": data,
            }
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return
        if render is not None:
            render(self._stdout)

    def info(self, message: str) -> None:
        """输出普通提示（JSON 模式与安静模式下抑制）。"""
        if self.json_output or self.quiet:
            return
        self._stdout.print(message)

    def warn(self, message: str) -> None:
        """输出警告到标准错误。"""
        self._stderr.print(f"[yellow]{message}[/yellow]")

    def error(self, message: str) -> None:
        """输出错误到标准错误。"""
        self._stderr.print(f"[red]{message}[/red]")
