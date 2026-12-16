"""``bdm-cli s3`` 子命令（S3 兼容网关设计 5、9.1）。

提供两个命令：

- ``s3 serve``：启动本地 S3 兼容网关，运行参数完全由命令行参数与默认值决定。
- ``s3 status``：展示实时 Bucket、S3 凭据摘要与当前登录态。

网关依赖本地 CLI 登录态：启动前必须已 ``bdm-cli login``。Bucket 与 S3 凭据
集中在 ``bdm-web`` 管理，网关按请求实时查询。
"""

from __future__ import annotations

import typer
import uvicorn
from rich.table import Table

from bdm_cli.baidu import BaiduSession
from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, guard
from bdm_cli.s3_gateway.app import create_app
from bdm_cli.s3_gateway.config import GatewaySettings, gateway_dir
from bdm_cli.s3_gateway.control_plane import ControlPlaneClient
from bdm_cli.s3_gateway.services import bucket_service, credential_service
from bdm_core.errors import ExitCode

s3_app = typer.Typer(help="本地 S3 兼容网关", no_args_is_help=True)


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


def _control(context: CliContext) -> ControlPlaneClient:
    """按当前登录态构建实时控制面客户端。"""
    credentials = context.require_credentials()
    client = context.client(server=credentials.server, api_key=credentials.api_key)
    return ControlPlaneClient(client)


@s3_app.command("serve")
def serve(
    ctx: typer.Context,
    host: str = typer.Option("", "--host", help="监听地址，默认 127.0.0.1"),
    port: int = typer.Option(0, "--port", help="监听端口，默认 19141"),
    access_log: bool = typer.Option(False, "--access-log", help="输出访问日志"),
    memory_threshold_mb: int = typer.Option(
        0, "--memory-threshold-mb", help="上传缓冲内存阈值（MB），默认 64"
    ),
    max_concurrency: int = typer.Option(
        0, "--max-concurrency", help="最大并发请求数，默认 4"
    ),
) -> None:
    """启动本地 S3 兼容网关。"""
    context = _context(ctx)
    with guard(context.renderer):
        credentials = context.require_credentials()
        control = _control(context)

        settings = GatewaySettings().merged(
            {
                "host": host or None,
                "port": port or None,
                "access_log": access_log or None,
                "memory_threshold_mb": memory_threshold_mb or None,
                "max_concurrency": max_concurrency or None,
            }
        )

        resources = control.resources()
        buckets = bucket_service.enabled_buckets(resources)
        access_keys = [
            str(item.get("access_key"))
            for item in credential_service.credential_summaries(resources)
        ]

        baidu = BaiduSession(context, credentials)
        gateway_path = gateway_dir(context.store.config_dir)
        spool_dir = gateway_path / "parts"
        spool_dir.mkdir(parents=True, exist_ok=True)

        application = create_app(
            settings=settings,
            control=control,
            baidu=baidu,
            spool_dir=spool_dir,
        )
        _print_usage(context, settings, credentials, buckets, access_keys)
        uvicorn.run(
            application,
            host=settings.host,
            port=settings.port,
            log_level="info" if settings.access_log else "warning",
        )


@s3_app.command("status")
def status(ctx: typer.Context) -> None:
    """查看实时 S3 资源与当前登录态。"""
    context = _context(ctx)
    with guard(context.renderer):
        credentials = context.require_credentials()
        control = _control(context)
        resources = control.resources()

        payload = {
            "buckets": bucket_service.enabled_buckets(resources),
            "credentials": credential_service.credential_summaries(resources),
            "login": {
                "server": credentials.server,
                "device_name": credentials.device_name,
                "baidu_name": credentials.baidu_name,
                "authorized_paths": list(credentials.authorized_paths or []),
            },
        }
        context.renderer.emit(payload, render=lambda console: _render_status(console, payload))


def _print_usage(
    context: CliContext,
    settings: GatewaySettings,
    credentials,
    buckets: list[dict],
    access_keys: list[str],
) -> None:
    """打印网关启动信息与接入示例。"""
    console = context.renderer.console
    endpoint = f"http://{settings.host}:{settings.port}"
    console.print(f"S3 网关已启动：{endpoint}")
    console.print(
        f"内存阈值：{settings.memory_threshold_mb} MB，"
        f"最大并发：{settings.max_concurrency}"
    )

    if buckets:
        console.print("可用 Bucket：" + "、".join(str(b.get("name")) for b in buckets))
    else:
        console.print("可用 Bucket：-（请在 bdm-web 中创建 Bucket）")
    if access_keys:
        console.print("可用 Access Key：" + "、".join(access_keys))

    console.print(
        "接入示例：\n"
        f"  export AWS_ACCESS_KEY_ID=<Access Key>\n"
        f"  export AWS_SECRET_ACCESS_KEY=<Secret Key>\n"
        f"  aws --endpoint-url {endpoint} s3 ls"
    )


def _render_status(console, payload: dict) -> None:
    """渲染 ``s3 status`` 输出。"""
    login = payload["login"]
    console.print(f"Web 服务：{login.get('server') or '-'}")
    console.print(f"百度账号：{login.get('baidu_name') or '-'}")
    paths = login.get("authorized_paths") or []
    console.print("授权目录：" + ("、".join(paths) if paths else "-"))

    _render_buckets(console, payload["buckets"])
    _render_credentials(console, payload["credentials"])


def _render_buckets(console, buckets: list[dict]) -> None:
    """渲染 Bucket 列表。"""
    table = Table(title="Bucket")
    table.add_column("名称", style="bold")
    table.add_column("状态")
    table.add_column("百度根目录")
    if not buckets:
        table.add_row("-", "-", "-")
    for bucket in buckets:
        table.add_row(
            str(bucket.get("name") or "-"),
            "启用" if bucket.get("enabled") else "停用",
            str(bucket.get("root_path") or "-"),
        )
    console.print(table)


def _render_credentials(console, credentials: list[dict]) -> None:
    """渲染 S3 凭据摘要（不含任何 Secret）。"""
    table = Table(title="S3 凭据")
    table.add_column("Access Key", style="bold")
    table.add_column("名称")
    table.add_column("状态")
    table.add_column("可访问 Bucket")
    if not credentials:
        table.add_row("-", "-", "-", "-")
    for item in credentials:
        buckets = item.get("buckets") or []
        table.add_row(
            str(item.get("access_key") or "-"),
            str(item.get("name") or "-"),
            str(item.get("status") or "-"),
            "、".join(str(b) for b in buckets) if buckets else "全部",
        )
    console.print(table)
