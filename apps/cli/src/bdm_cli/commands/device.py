"""设备命令（需求 8.2）。

V1 中 CLI 仅提供 ``device list`` 查询当前设备信息；完整的设备管理与其他设备
撤销由 Web 管理页面完成。
"""

from __future__ import annotations

import typer
from rich.table import Table

from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, guard
from bdm_cli.token import TokenManager
from bdm_core.errors import ExitCode

device_app = typer.Typer(help="设备信息", no_args_is_help=True)


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


@device_app.command("list")
def list_devices(ctx: typer.Context) -> None:
    """查询当前 CLI 设备信息。"""
    context = _context(ctx)
    with guard(context.renderer):
        credentials = context.require_credentials()
        client = context.client(server=credentials.server, api_key=credentials.api_key)
        status = client.device_status()

        device = dict(status.get("device") or {})
        account = dict(status.get("account") or {})
        paths = [str(p) for p in status.get("authorized_paths") or []]

        # 同步 token_version，必要时使本地缓存 Token 失效
        server_version = int(status.get("token_version") or 0)
        if TokenManager.sync_token_version(credentials, server_version):
            context.store.save(credentials)

        payload = {
            "device": device,
            "account": account,
            "authorized_paths": paths,
            "token_version": server_version,
        }
        context.renderer.emit(
            payload, render=lambda console: _render_device(console, payload)
        )


def _render_device(console, payload: dict) -> None:
    """渲染当前设备信息。"""
    device = payload["device"]
    account = payload["account"]
    paths = payload["authorized_paths"]

    table = Table(title="当前设备", show_header=False)
    table.add_column("项", style="bold")
    table.add_column("值")
    table.add_row("设备名称", str(device.get("name") or "-"))
    table.add_row("设备 ID", str(device.get("device_uid") or "-"))
    table.add_row("状态", str(device.get("status") or "-"))
    table.add_row("客户端版本", str(device.get("client_version") or "-"))
    os_name = str(device.get("os_name") or "-")
    os_arch = str(device.get("os_arch") or "")
    table.add_row("操作系统", f"{os_name}{' / ' + os_arch if os_arch else ''}")
    table.add_row("百度账号", str(account.get("baidu_name") or "-"))
    table.add_row("Token 版本", f"v{payload['token_version']}")
    console.print(table)

    if paths:
        console.print("授权目录：" + "、".join(paths))
    else:
        console.print("授权目录：-")
