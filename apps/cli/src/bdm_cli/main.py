"""``bdm-cli`` CLI 入口（需求 8.1、8.2、8.3）。

定义全局参数、命令注册与统一退出码体系。全局参数通过 Typer 回调解析并写入
:class:`bdm_cli.context.CliContext`，供各子命令复用。
"""

from __future__ import annotations

import logging

import typer

from bdm_cli.client import DEFAULT_TIMEOUT
from bdm_cli.commands.auth import auth_app, login, logout
from bdm_cli.commands.device import device_app
from bdm_cli.commands.download import download
from bdm_cli.commands.files import (
    cp,
    ls,
    mkdir,
    mv,
    quota,
    rename,
    rm,
    search,
    stat,
    tree,
    whoami,
)
from bdm_cli.commands.s3 import s3_app
from bdm_cli.commands.upload import upload
from bdm_cli.context import CliContext
from bdm_cli.output import Renderer
from bdm_cli.store import CredentialStore
from bdm_cli.version import __version__
from bdm_core.logging import configure_logging

app = typer.Typer(
    name="bdm-cli",
    help="百度网盘个人管理 CLI：登录、查看账号与设备，并直接调用百度网盘 API。",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="安静模式，仅输出结果"),
    verbose: bool = typer.Option(False, "--verbose", help="输出详细日志"),
    server: str = typer.Option("", "--server", "-s", help="Web 服务地址（也可用 BDM_SERVER）"),
    timeout: float = typer.Option(DEFAULT_TIMEOUT, "--timeout", help="请求超时秒数"),
    no_progress: bool = typer.Option(False, "--no-progress", help="关闭进度显示"),
    assume_yes: bool = typer.Option(False, "--yes", "-y", help="自动确认破坏性操作"),
    overwrite: bool = typer.Option(False, "--overwrite", help="覆盖目标文件"),
    resume: bool = typer.Option(False, "--resume", help="恢复未完成任务"),
    parallel: int = typer.Option(0, "--parallel", help="并发数，0 表示使用默认值"),
) -> None:
    """解析全局参数并初始化命令上下文。"""
    configure_logging(logging.DEBUG if verbose else logging.WARNING)
    context = CliContext(
        renderer=Renderer(json_output=json_output, quiet=quiet),
        store=CredentialStore(),
        server=server,
        timeout=timeout,
        no_progress=no_progress,
        assume_yes=assume_yes,
        overwrite=overwrite,
        resume=resume,
        parallel=parallel,
    )
    ctx.obj = context
    ctx.call_on_close(context.close)


@app.command("version")
def version_command(ctx: typer.Context) -> None:
    """查看 CLI 版本。"""
    context: CliContext = ctx.obj
    context.renderer.emit(
        {"version": __version__},
        render=lambda console: console.print(f"bdm-cli {__version__}"),
    )


# 顶层命令
app.command("login")(login)
app.command("logout")(logout)
app.command("whoami")(whoami)
app.command("quota")(quota)
app.command("ls")(ls)
app.command("tree")(tree)
app.command("search")(search)
app.command("stat")(stat)
app.command("mkdir")(mkdir)
app.command("rm")(rm)
app.command("mv")(mv)
app.command("cp")(cp)
app.command("rename")(rename)
app.command("upload")(upload)
app.command("download")(download)

# 子命令组
app.add_typer(auth_app, name="auth")
app.add_typer(device_app, name="device")
app.add_typer(s3_app, name="s3")


def main() -> None:
    """以命令行方式启动 CLI。"""
    app()


if __name__ == "__main__":
    main()
