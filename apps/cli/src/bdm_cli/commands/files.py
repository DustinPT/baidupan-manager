"""百度网盘文件管理命令（需求 5.4 – 5.11、8.2）。

包含查询类命令 ``whoami``、``quota``、``ls``、``tree``、``search``、``stat``
与变更类命令 ``mkdir``、``rm``、``mv``、``cp``、``rename``。所有命令通过
:class:`bdm_cli.baidu.BaiduSession` 访问百度 API，并统一由 :func:`guard`
转换为一致的退出码；人类可读输出与 ``--json`` 纯 JSON 输出严格隔离。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any

import typer
from rich.table import Table
from rich.tree import Tree

from bdm_baidu.client import BaiduPanClient
from bdm_baidu.errors import ERRNO_MAP, BaiduApiError
from bdm_baidu.files import ORDER_FIELDS, BaiduFile, OperationResult
from bdm_cli.baidu import BaiduSession
from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, exit_code_for, guard
from bdm_core.errors import ApiCode, BdmError, ExitCode

# 移动/复制时的冲突策略（百度 ondup 取值）
ONDUP_CHOICES = ("fail", "overwrite", "newcopy")
_BYTE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


def _human_size(size: int) -> str:
    """将字节数格式化为人类可读字符串。"""
    if size <= 0:
        return "-"
    value = float(size)
    index = 0
    while value >= 1024 and index < len(_BYTE_UNITS) - 1:
        value /= 1024
        index += 1
    if index == 0:
        return f"{int(value)} {_BYTE_UNITS[index]}"
    return f"{value:.1f} {_BYTE_UNITS[index]}"


def _format_time(timestamp: int) -> str:
    """将 Unix 时间戳格式化为本地日期时间。"""
    if timestamp <= 0:
        return "-"
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def _arrange(items: list[BaiduFile], sort_by: str, reverse: bool) -> list[BaiduFile]:
    """按「目录优先 + 指定字段」排序，保证输出稳定。"""
    keys = {
        "name": lambda f: f.filename.lower(),
        "time": lambda f: f.mtime,
        "size": lambda f: f.size,
    }
    ordered = sorted(items, key=keys[sort_by], reverse=reverse)
    return sorted(ordered, key=lambda f: not f.isdir)


def _raise_failures(failures: list[tuple[str, BdmError]]) -> None:
    """存在失败项时以首个失败的退出码结束进程。"""
    if failures:
        raise typer.Exit(code=int(exit_code_for(failures[0][1])))


# --------------------------------------------------------------------------
# 查询类命令
# --------------------------------------------------------------------------
def whoami(ctx: typer.Context) -> None:
    """查看百度账号信息。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        try:
            info = session.execute(lambda client: client.user.uinfo())
        finally:
            session.close()
        payload = {
            "uk": info.uk,
            "baidu_name": info.baidu_name,
            "netdisk_name": info.netdisk_name,
            "vip_type": info.vip_type,
            "avatar_url": info.avatar_url,
        }
        context.renderer.emit(payload, render=lambda console: _render_whoami(console, payload))


def quota(ctx: typer.Context) -> None:
    """查看网盘容量。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        try:
            data = session.execute(lambda client: client.user.quota())
        finally:
            session.close()
        payload = {
            "total": data.total,
            "used": data.used,
            "free": data.free,
            "used_ratio": round(data.used_ratio, 4),
        }
        context.renderer.emit(payload, render=lambda console: _render_quota(console, payload))


def ls(
    ctx: typer.Context,
    path: str = typer.Argument("/", help="要列出的目录路径"),
    sort_by: str = typer.Option("name", "--sort", help="排序字段：name/time/size"),
    reverse: bool = typer.Option(False, "--reverse", help="按降序排列"),
    limit: int = typer.Option(0, "--limit", help="最多显示条数，0 表示不限制"),
) -> None:
    """列出目录内容。"""
    context = _context(ctx)
    with guard(context.renderer):
        if sort_by not in ORDER_FIELDS:
            raise CliError(f"不支持的排序字段：{sort_by}", exit_code=ExitCode.USAGE)
        session = BaiduSession(context)
        try:
            items = session.execute(lambda client: list(client.files.iter_dir(path)))
        finally:
            session.close()
        arranged = _arrange(items, sort_by, reverse)
        if limit > 0:
            arranged = arranged[:limit]
        context.renderer.emit(
            [item.to_dict() for item in arranged],
            render=lambda console: _render_listing(console, arranged),
        )


def tree(
    ctx: typer.Context,
    path: str = typer.Argument("/", help="要展示的目录路径"),
    depth: int = typer.Option(0, "--depth", help="最大递归深度，0 表示不限制"),
) -> None:
    """展示目录树。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        try:
            root = session.execute(lambda client: _build_tree(client, path, depth))
        finally:
            session.close()
        context.renderer.emit(root, render=lambda console: _render_tree(console, root))


def search(
    ctx: typer.Context,
    keyword: str = typer.Argument(..., help="搜索关键字"),
    directory: str = typer.Option("/", "--dir", help="搜索起始目录"),
    category: int = typer.Option(-1, "--category", help="文件类别筛选，-1 表示不筛选"),
    page: int = typer.Option(1, "--page", help="页码"),
    page_size: int = typer.Option(100, "--page-size", help="每页数量"),
) -> None:
    """按文件名搜索文件。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        try:
            items = session.execute(
                lambda client: client.files.search(
                    keyword,
                    directory=directory,
                    category=None if category < 0 else category,
                    page=page,
                    page_size=page_size,
                )
            )
        finally:
            session.close()
        context.renderer.emit(
            [item.to_dict() for item in items],
            render=lambda console: _render_listing(console, items),
        )


def stat(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="文件或目录路径"),
) -> None:
    """查看文件详情。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        try:
            entry = session.execute(lambda client: client.files.stat(path))
        finally:
            session.close()
        payload = entry.to_dict()
        context.renderer.emit(payload, render=lambda console: _render_stat(console, payload))


# --------------------------------------------------------------------------
# 变更类命令
# --------------------------------------------------------------------------
def mkdir(
    ctx: typer.Context,
    paths: list[str] = typer.Argument(..., help="要创建的目录路径，可多个"),
    parents: bool = typer.Option(True, "--parents/--no-parents", help="自动创建缺失的父目录"),
    exist_ok: bool = typer.Option(False, "--exist-ok", help="目录已存在时视为成功"),
) -> None:
    """创建目录，支持多级创建。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        created: list[str] = []
        failures: list[tuple[str, BdmError]] = []
        try:
            for target in paths:
                try:
                    session.execute(
                        _mkdir_caller(target, exist_ok=exist_ok, parents=parents)
                    )
                    created.append(target)
                except BaiduApiError as exc:
                    failures.append((target, exc))
        finally:
            session.close()
        payload = {
            "created": created,
            "failed": [{"path": p, "message": e.message} for p, e in failures],
        }
        context.renderer.emit(
            payload,
            render=lambda console: _render_operation_result(
                console,
                f"[green]已创建 {len(created)} 个目录[/green]"
                + (f"，失败 {len(failures)} 个" if failures else ""),
                payload,
            ),
        )
        _raise_failures(failures)


def rm(
    ctx: typer.Context,
    paths: list[str] = typer.Argument(..., help="要删除的文件或目录路径，可多个"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="递归删除目录"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过二次确认"),
) -> None:
    """删除文件或目录（默认需要二次确认）。"""
    context = _context(ctx)
    with guard(context.renderer):
        session = BaiduSession(context)
        blocked: list[dict[str, str]] = []
        deletable: list[str] = []
        try:
            for target in paths:
                entry = session.execute(_stat_caller(target))
                if entry.isdir and not recursive:
                    blocked.append({"path": target, "message": "删除目录需显式指定 --recursive"})
                else:
                    deletable.append(target)

            if deletable and not _confirm_delete(context, yes, deletable):
                raise typer.Exit(code=int(ExitCode.CANCELLED))

            results = (
                session.execute(lambda client: client.files.delete(deletable))
                if deletable
                else []
            )
        finally:
            session.close()

        deleted = [r.path for r in results if r.ok]
        failures: list[tuple[str, BdmError]] = [
            (r.path, _failure_error(r.errno, r.message)) for r in results if not r.ok
        ]
        payload = {
            "deleted": deleted,
            "blocked": blocked,
            "failed": [{"path": p, "message": e.message} for p, e in failures],
        }
        context.renderer.emit(
            payload,
            render=lambda console: _render_operation_result(
                console,
                f"[green]已删除 {len(deleted)} 个对象[/green]"
                + (f"，{len(blocked)} 个被拒绝" if blocked else "")
                + (f"，{len(failures)} 个失败" if failures else ""),
                payload,
            ),
        )
        _raise_failures(failures)


def mv(
    ctx: typer.Context,
    sources: list[str] = typer.Argument(..., help="源路径，可多个"),
    dest: str = typer.Argument(..., help="目标目录"),
    ondup: str = typer.Option("fail", "--ondup", help="冲突策略：fail/overwrite/newcopy"),
) -> None:
    """移动文件或目录。"""
    _run_transfer(ctx, sources, dest, ondup, opera="move")


def cp(
    ctx: typer.Context,
    sources: list[str] = typer.Argument(..., help="源路径，可多个"),
    dest: str = typer.Argument(..., help="目标目录"),
    ondup: str = typer.Option("fail", "--ondup", help="冲突策略：fail/overwrite/newcopy"),
) -> None:
    """复制文件或目录。"""
    _run_transfer(ctx, sources, dest, ondup, opera="copy")


def rename(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="要重命名的文件或目录路径"),
    newname: str = typer.Argument(..., help="新的名称"),
) -> None:
    """重命名文件或目录。"""
    context = _context(ctx)
    with guard(context.renderer):
        if not newname or "/" in newname:
            raise CliError("新名称不能为空且不能包含 '/'", exit_code=ExitCode.USAGE)
        session = BaiduSession(context)
        try:
            results = session.execute(lambda client: client.files.rename(path, newname))
        finally:
            session.close()
        payload, failures = _operation_payload(results, key="renamed")
        context.renderer.emit(
            payload,
            render=lambda console: _render_operation_result(
                console,
                f"[green]已重命名 {len(payload['renamed'])} 个对象[/green]"
                + (f"，失败 {len(failures)} 个" if failures else ""),
                payload,
            ),
        )
        _raise_failures(failures)


def _run_transfer(
    ctx: typer.Context, sources: list[str], dest: str, ondup: str, *, opera: str
) -> None:
    """执行移动或复制操作并输出结果。"""
    context = _context(ctx)
    with guard(context.renderer):
        if ondup not in ONDUP_CHOICES:
            raise CliError(
                f"不支持的冲突策略：{ondup}（可选 {'/'.join(ONDUP_CHOICES)}）",
                exit_code=ExitCode.USAGE,
            )
        session = BaiduSession(context)
        try:
            if opera == "move":
                results = session.execute(
                    lambda client: client.files.move(sources, dest, ondup=ondup)
                )
            else:
                results = session.execute(
                    lambda client: client.files.copy(sources, dest, ondup=ondup)
                )
        finally:
            session.close()
        key = "moved" if opera == "move" else "copied"
        payload, failures = _operation_payload(results, key=key)
        verb = "移动" if opera == "move" else "复制"
        context.renderer.emit(
            payload,
            render=lambda console: _render_operation_result(
                console,
                f"[green]已{verb} {len(payload[key])} 个对象[/green]"
                + (f"，失败 {len(failures)} 个" if failures else ""),
                payload,
            ),
        )
        _raise_failures(failures)


# --------------------------------------------------------------------------
# 内部辅助
# --------------------------------------------------------------------------
def _mkdir_caller(
    path: str, *, exist_ok: bool, parents: bool
) -> Callable[[BaiduPanClient], int]:
    """返回绑定 ``path`` 的 mkdir 调用闭包，避免在循环中捕获循环变量。"""

    def call(client: BaiduPanClient) -> int:
        return client.files.mkdir(path, exist_ok=exist_ok, parents=parents)

    return call


def _stat_caller(path: str) -> Callable[[BaiduPanClient], BaiduFile]:
    """返回绑定 ``path`` 的 stat 调用闭包，避免在循环中捕获循环变量。"""

    def call(client: BaiduPanClient) -> BaiduFile:
        return client.files.stat(path)

    return call


def _operation_payload(
    results: list[OperationResult], *, key: str
) -> tuple[dict[str, Any], list[tuple[str, BdmError]]]:
    """将百度操作结果整理为（输出负载, 失败列表）。

    输出负载不含内部字段，失败列表用于确定进程退出码。
    """
    succeeded = [r.path for r in results if r.ok]
    failures: list[tuple[str, BdmError]] = [
        (r.path, _failure_error(r.errno, r.message)) for r in results if not r.ok
    ]
    payload = {
        key: succeeded,
        "failed": [{"path": p, "message": e.message} for p, e in failures],
    }
    return payload, failures


def _failure_error(errno: int, message: str) -> BdmError:
    """将百度 errno 与错误信息转换为携带退出码的业务错误。"""
    code, mapped = ERRNO_MAP.get(errno, (ApiCode.UPSTREAM_ERROR, "操作失败"))
    return BdmError(code, message or mapped)


def _render_operation_result(
    console: Any, summary: str, payload: dict[str, Any]
) -> None:
    """输出操作摘要，并在存在失败项时追加失败明细表（路径 + 原因）。"""
    console.print(summary)
    failures = payload.get("failed") or []
    if not failures:
        return
    table = Table(title="失败明细", title_style="red")
    table.add_column("路径")
    table.add_column("原因")
    for item in failures:
        table.add_row(str(item.get("path", "")), str(item.get("message", "")))
    console.print(table)


def _confirm_delete(context: CliContext, yes: bool, targets: list[str]) -> bool:
    """确认删除操作；非交互环境必须显式传 ``--yes``。"""
    if yes or context.assume_yes:
        return True
    if context.renderer.json_output or not sys.stdin.isatty():
        raise CliError("非交互环境删除需显式指定 --yes", exit_code=ExitCode.USAGE)
    return typer.confirm(f"确认删除 {len(targets)} 个对象？")


def _build_tree(client: Any, path: str, depth: int, level: int = 1) -> dict[str, Any]:
    """递归构建目录树结构。"""
    entries = client.files.list_dir(path)
    node: dict[str, Any] = {"path": path.rstrip("/") or "/", "isdir": True, "children": []}
    for entry in _arrange(entries, "name", False):
        child = entry.to_dict()
        if entry.isdir and (depth == 0 or level < depth):
            child["children"] = _build_tree(client, entry.path, depth, level + 1)["children"]
        node["children"].append(child)
    return node


# --------------------------------------------------------------------------
# 人类可读渲染
# --------------------------------------------------------------------------
def _render_whoami(console: Any, payload: dict[str, Any]) -> None:
    table = Table(title="百度账号", show_header=False)
    table.add_column("项", style="bold")
    table.add_column("值")
    table.add_row("账号名称", payload["baidu_name"] or "-")
    table.add_row("用户标识", payload["uk"] or "-")
    table.add_row("网盘名称", payload["netdisk_name"] or "-")
    table.add_row("会员类型", str(payload["vip_type"]))
    console.print(table)


def _render_quota(console: Any, payload: dict[str, Any]) -> None:
    table = Table(title="网盘容量", show_header=False)
    table.add_column("项", style="bold")
    table.add_column("值")
    table.add_row("总容量", _human_size(int(payload["total"])))
    table.add_row("已使用", _human_size(int(payload["used"])))
    table.add_row("剩余", _human_size(int(payload["free"])))
    table.add_row("使用率", f"{float(payload['used_ratio']) * 100:.1f}%")
    console.print(table)


def _render_listing(console: Any, items: list[BaiduFile]) -> None:
    table = Table()
    table.add_column("NAME")
    table.add_column("TYPE")
    table.add_column("SIZE", justify="right")
    table.add_column("MODIFIED")
    for item in items:
        table.add_row(
            item.filename,
            "DIR" if item.isdir else "FILE",
            "-" if item.isdir else _human_size(item.size),
            _format_time(item.mtime),
        )
    console.print(table)
    console.print(f"{len(items)} items")


def _render_stat(console: Any, payload: dict[str, Any]) -> None:
    table = Table(title="文件详情", show_header=False)
    table.add_column("项", style="bold")
    table.add_column("值")
    table.add_row("文件 ID", str(payload["fsid"]))
    table.add_row("名称", payload["filename"] or "-")
    table.add_row("路径", payload["path"] or "-")
    table.add_row("类型", "目录" if payload["isdir"] else "文件")
    table.add_row("大小", "-" if payload["isdir"] else _human_size(int(payload["size"])))
    table.add_row("MD5", payload["md5"] or "-")
    table.add_row("创建时间", _format_time(int(payload["ctime"])))
    table.add_row("修改时间", _format_time(int(payload["mtime"])))
    console.print(table)


def _render_tree(console: Any, root: dict[str, Any]) -> None:
    tree_view = Tree(str(root["path"]))

    def add_children(node: Any, children: list[dict[str, Any]]) -> None:
        for child in children:
            label = child["filename"] + ("/" if child["isdir"] else "")
            branch = node.add(label)
            if child.get("children"):
                add_children(branch, child["children"])

    add_children(tree_view, root.get("children") or [])
    console.print(tree_view)
