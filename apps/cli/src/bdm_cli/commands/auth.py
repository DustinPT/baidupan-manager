"""认证与凭证命令（需求 4.2、8.2）。

包含 ``login``、``logout`` 与 ``auth status``：

- ``login``：校验 Web 服务地址与 API Key，拉取设备状态与基础授权信息，
  并安全写入本地凭证存储。
- ``logout``：清除本地凭证。
- ``auth status``：展示当前登录状态、设备信息与 Token 状态。
"""

from __future__ import annotations

import contextlib
import os
import platform
from datetime import datetime

import typer
from rich.table import Table

from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, guard
from bdm_cli.store import Credentials
from bdm_cli.token import TokenManager, token_effective_expires_at, token_needs_refresh
from bdm_cli.version import __version__
from bdm_core.errors import ExitCode

auth_app = typer.Typer(help="认证与凭证管理", no_args_is_help=True)


def _platform_info() -> tuple[str, str]:
    """返回当前操作系统名称与架构。"""
    return platform.system(), platform.machine()


def _format_time(timestamp: int | None) -> str:
    """将 Unix 时间戳格式化为本地日期时间。"""
    if not timestamp:
        return "-"
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


def _resolve_server(context: CliContext, server: str) -> str:
    """按 命令行参数 -> 环境变量 -> 本地记录 顺序解析 Web 服务地址。"""
    resolved = (server or os.environ.get("BDM_SERVER") or context.server or "").strip()
    if not resolved:
        resolved = context.store.active_server()
    if not resolved:
        resolved = typer.prompt("Web 服务地址").strip()
    if not resolved:
        raise CliError("Web 服务地址不能为空", exit_code=ExitCode.USAGE)
    return resolved.rstrip("/")


def _resolve_api_key(api_key: str) -> str:
    """按 命令行参数 -> 环境变量 -> 交互输入 顺序解析 API Key。"""
    resolved = (api_key or os.environ.get("BDM_API_KEY") or "").strip()
    if not resolved:
        resolved = typer.prompt("API Key", hide_input=True).strip()
    if not resolved:
        raise CliError("API Key 不能为空", exit_code=ExitCode.USAGE)
    return resolved


def login(
    ctx: typer.Context,
    server: str = typer.Option("", "--server", "-s", help="Web 服务地址（也可用 BDM_SERVER）"),
    api_key: str = typer.Option("", "--api-key", "-k", help="API Key（也可用 BDM_API_KEY）"),
) -> None:
    """导入 Web 服务 API Key 并保存本地凭证。"""
    context = _context(ctx)
    with guard(context.renderer):
        resolved_server = _resolve_server(context, server)
        resolved_key = _resolve_api_key(api_key)
        if api_key:
            context.renderer.warn(
                "命令行参数会保留在 Shell 历史中，建议改用 BDM_API_KEY 环境变量或交互式输入"
            )
        client = context.client(server=resolved_server, api_key=resolved_key)

        status = client.device_status()
        device = dict(status.get("device") or {})
        account = dict(status.get("account") or {})
        paths = [str(p) for p in status.get("authorized_paths") or []]

        credentials = Credentials(
            server=resolved_server,
            api_key=resolved_key,
            device_uid=str(device.get("device_uid") or ""),
            device_name=str(device.get("name") or ""),
            baidu_name=str(account.get("baidu_name") or ""),
            uk=str(account.get("uk") or ""),
            authorized_paths=paths,
            token_version=int(status.get("token_version") or 0),
        )

        # 上报客户端环境信息（尽力而为，不影响登录结果）
        os_name, os_arch = _platform_info()
        with contextlib.suppress(CliError):
            client.report_device(
                client_version=__version__, os_name=os_name, os_arch=os_arch
            )

        context.store.save(credentials)

        # 若账号已授权，则顺手拉取一次百度 Access Token
        if account.get("authorized"):
            try:
                TokenManager(context).refresh(credentials=credentials)
            except CliError as exc:
                context.renderer.warn(f"已登录，但暂时无法获取百度 Access Token：{exc.message}")

        context.renderer.emit(
            _login_payload(
                credentials,
                authorized=bool(account.get("authorized")),
                backend=context.store.backend,
            ),
            render=lambda console: _render_login(console, credentials),
        )


def _login_payload(credentials: Credentials, *, authorized: bool, backend: str) -> dict:
    """构造登录成功后的 JSON 数据。"""
    return {
        "server": credentials.server,
        # 统一使用受限本地文件后端，便于跨平台和 SSH/无头环境保持一致行为。
        "backend": backend,
        "device": {
            "device_uid": credentials.device_uid,
            "name": credentials.device_name,
        },
        "account": {
            "authorized": authorized,
            "baidu_name": credentials.baidu_name,
            "uk": credentials.uk,
        },
        "authorized_paths": credentials.authorized_paths,
        "token_version": credentials.token_version,
    }


def _render_login(console, credentials: Credentials) -> None:
    """渲染登录成功提示。"""
    console.print(f"[green]已登录[/green]：{credentials.server}")
    console.print(f"设备：{credentials.device_name or '-'}（{credentials.device_uid or '-'}）")
    if credentials.baidu_name or credentials.uk:
        console.print(f"百度账号：{credentials.baidu_name or '-'}（{credentials.uk or '-'}）")


def logout(
    ctx: typer.Context,
    server: str = typer.Option("", "--server", "-s", help="仅清除指定服务的凭证"),
) -> None:
    """清除本地凭证。"""
    context = _context(ctx)
    with guard(context.renderer):
        target = (server or context.server or "").strip() or None
        removed = context.store.clear(target)
        if removed:
            context.renderer.emit(
                {"logged_out": True, "server": target or ""},
                render=lambda console: console.print("[green]已清除本地凭证[/green]"),
            )
        else:
            context.renderer.emit(
                {"logged_out": False},
                render=lambda console: console.print("本地无已保存的凭证"),
            )


@auth_app.command("status")
def status(ctx: typer.Context) -> None:
    """查看当前认证状态。"""
    context = _context(ctx)
    with guard(context.renderer):
        credentials = context.store.load(context.server or None)
        if credentials is None or not credentials.api_key:
            payload = {"authenticated": False}
            context.renderer.emit(
                payload,
                render=lambda console: console.print("未登录，请先执行 bdm-cli login"),
            )
            raise typer.Exit(code=int(ExitCode.UNAUTHENTICATED))

        offline_message = ""

        # 优先同步一次服务端状态；若 Web 暂时离线，则回退展示本地缓存信息。
        try:
            client = context.client(server=credentials.server, api_key=credentials.api_key)
            server_status = client.device_status()
            server_version = int(server_status.get("token_version") or 0)
            if TokenManager.sync_token_version(credentials, server_version):
                context.store.save(credentials)
        except CliError as exc:
            if exc.exit_code != ExitCode.NETWORK:
                raise
            offline_message = exc.message
            context.renderer.warn("Web 服务暂时不可达，以下展示本地缓存信息")

        payload = _status_payload(
            credentials,
            backend=context.store.backend,
            server_reachable=not bool(offline_message),
            server_message=offline_message,
        )
        context.renderer.emit(
            payload, render=lambda console: _render_status(console, payload)
        )


def _status_payload(
    credentials: Credentials,
    *,
    backend: str,
    server_reachable: bool,
    server_message: str,
) -> dict:
    """构造认证状态数据。"""
    return {
        "authenticated": True,
        "server": credentials.server,
        "backend": backend,
        "server_reachable": server_reachable,
        "server_message": server_message,
        "device": {
            "device_uid": credentials.device_uid,
            "name": credentials.device_name,
        },
        "account": {
            "baidu_name": credentials.baidu_name,
            "uk": credentials.uk,
        },
        "authorized_paths": credentials.authorized_paths,
        "token_version": credentials.token_version,
        "token_cached": not token_needs_refresh(credentials),
        "token_refreshed_at": credentials.updated_at or None,
        "token_expires_at": token_effective_expires_at(credentials) or None,
    }


def _render_status(console, payload: dict) -> None:
    """渲染认证状态表格。"""
    table = Table(title="认证状态", show_header=False)
    table.add_column("项", style="bold")
    table.add_column("值")
    table.add_row("Web 服务", str(payload["server"]))
    table.add_row("服务状态", "在线" if payload.get("server_reachable") else "离线（本地缓存）")
    device = payload["device"]
    table.add_row("设备", f"{device.get('name') or '-'}（{device.get('device_uid') or '-'}）")
    account = payload["account"]
    table.add_row("百度账号", f"{account.get('baidu_name') or '-'}（{account.get('uk') or '-'}）")
    table.add_row("Token 版本", f"v{payload['token_version']}")
    table.add_row("本地 Token", "有效" if payload["token_cached"] else "待刷新")
    table.add_row("刷新时间", _format_time(payload.get("token_refreshed_at")))
    table.add_row("过期时间", _format_time(payload.get("token_expires_at")))
    console.print(table)
    if payload.get("server_message"):
        console.print(f"说明：{payload['server_message']}")
