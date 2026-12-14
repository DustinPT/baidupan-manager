"""下载命令（需求 7.1 – 7.5、8.2）。

实现单文件、批量、目录递归与按 ``fsid`` 下载，支持本地冲突策略、进度展示、
HTTP Range 断点续传与完整性校验。下载请求由 CLI 直接发送到百度网盘下载地址，
文件内容不经过 Web 服务，也不在 Web 服务端产生临时文件。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from bdm_baidu.download import DownloadInfo
from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile
from bdm_cli.baidu import BaiduSession
from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, exit_code_for, guard
from bdm_cli.transfer import TransferProgress
from bdm_core.errors import ApiCode, BdmError, ExitCode

# 本地同名文件的处理策略（需求 7.5：默认不覆盖）
DOWNLOAD_ONDUPS = ("fail", "overwrite", "rename")
# 百度「文件不存在」errno
_NOT_FOUND_ERRNOS = frozenset({-9, -11})
# 由本地退出码反查业务错误码，用于把 CliError 归一为 BdmError
_CODE_FOR_EXIT: dict[ExitCode, ApiCode] = {
    ExitCode.USAGE: ApiCode.PARAMETER_ERROR,
    ExitCode.UNAUTHENTICATED: ApiCode.UNAUTHENTICATED,
    ExitCode.FORBIDDEN: ApiCode.FORBIDDEN,
    ExitCode.NOT_FOUND: ApiCode.NOT_FOUND,
    ExitCode.CONFLICT: ApiCode.CONFLICT,
    ExitCode.NETWORK: ApiCode.UPSTREAM_ERROR,
}


@dataclass(slots=True)
class _DownloadJob:
    """一次待执行的下载任务。

    :param relative: 相对本地目标目录的路径，用于保持目录结构。
    """

    remote: str
    fsid: int
    size: int
    relative: str


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


def download(
    ctx: typer.Context,
    sources: list[str] = typer.Argument(None, help="网盘文件或目录路径，可多个"),
    dest: str = typer.Argument(".", help="本地目标目录，或单文件下载时的目标文件路径"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="递归下载目录"),
    fsid: list[int] = typer.Option(None, "--fsid", help="按文件 ID 下载，可重复"),
    ondup: str = typer.Option("", "--ondup", help="本地同名冲突策略：fail/overwrite/rename"),
) -> None:
    """从百度网盘下载文件或目录到本地（直接访问百度 API）。"""
    context = _context(ctx)
    with guard(context.renderer):
        strategy = _resolve_ondup(context, ondup)
        session = BaiduSession(context)
        downloaded: list[dict[str, Any]] = []
        failures: list[tuple[str, BdmError]] = []
        try:
            session.client()  # 提前建立连接，认证失败时立即返回
            jobs = _collect(session, sources or [], fsid or [], recursive=recursive)
            if not jobs:
                empty: dict[str, Any] = {"downloaded": [], "failed": []}
                context.renderer.emit(
                    empty, render=lambda console: console.print("没有需要下载的文件")
                )
                return
            root = Path(dest)
            file_mode = len(jobs) == 1 and not _is_directory(dest)
            for job in jobs:
                target = root if file_mode else root / Path(job.relative)
                _ensure_inside(root.parent if file_mode else root, target)
                try:
                    downloaded.append(_run_job(job, target, session, context, strategy))
                except Exception as exc:  # noqa: BLE001 - 单文件失败不中断整体
                    failures.append((job.remote, _as_bdm_error(exc)))
        finally:
            session.close()

        payload = {
            "downloaded": downloaded,
            "failed": [{"path": path, "message": err.message} for path, err in failures],
        }
        context.renderer.emit(
            payload, render=lambda console: _render_downloaded(console, payload)
        )
        _raise_failures(failures)


def _run_job(
    job: _DownloadJob,
    target: Path,
    session: BaiduSession,
    context: CliContext,
    strategy: str,
) -> dict[str, Any]:
    """执行一次下载：本地冲突处理、进度展示与完整性校验。"""
    resolved = _resolve_local(target, strategy)
    with TransferProgress(
        context.renderer,
        total=job.size,
        description=resolved.name,
        no_progress=context.no_progress,
    ) as bar:
        result = session.execute(
            lambda client: client.download.download(
                job.remote,
                resolved,
                fsid=job.fsid,
                progress=bar.advance,
                resume=context.resume,
            )
        )
    return {
        "path": result.path or job.remote,
        "local": result.local_path,
        "size": result.size,
        "md5": result.md5,
        "resumed_from": result.resumed_from,
        "verified": result.verified,
    }


# --------------------------------------------------------------------------
# 冲突处理（需求 7.5）
# --------------------------------------------------------------------------
def _resolve_ondup(context: CliContext, ondup: str) -> str:
    """确定生效的冲突策略，命令行显式值优先于全局 ``--overwrite``。"""
    if ondup:
        value = ondup
    elif context.overwrite:
        value = "overwrite"
    else:
        value = "fail"
    if value not in DOWNLOAD_ONDUPS:
        raise CliError(
            f"不支持的冲突策略：{value}（可选 {'/'.join(DOWNLOAD_ONDUPS)}）",
            exit_code=ExitCode.USAGE,
        )
    return value


def _resolve_local(local: Path, ondup: str) -> Path:
    """按冲突策略确定最终写入的本地路径（默认不覆盖已有文件）。"""
    if not local.exists():
        return local
    if ondup == "fail":
        raise CliError(f"本地文件已存在：{local}", exit_code=ExitCode.CONFLICT)
    if ondup == "overwrite":
        return local
    return _next_local(local)


def _next_local(local: Path) -> Path:
    """为 ``rename`` 策略生成不冲突的本地文件名。"""
    stem, ext = _split_ext(local.name)
    for index in range(1, 1000):
        candidate = local.with_name(f"{stem} ({index}){ext}")
        if not candidate.exists():
            return candidate
    raise CliError("无法生成本地可用文件名", exit_code=ExitCode.CONFLICT)


def _is_directory(dest: str) -> bool:
    """判断本地目标是否为目录（以分隔符结尾或已存在的目录）。"""
    if dest.endswith(("/", "\\")):
        return True
    return Path(dest).is_dir()


def _ensure_inside(directory: Path, target: Path) -> None:
    """确保本地目标路径不会写到指定目录之外（需求 7.5）。"""
    root = directory.resolve()
    resolved = target.resolve()
    if resolved != root and root not in resolved.parents:
        raise CliError(f"目标路径超出下载目录：{target}", exit_code=ExitCode.USAGE)


def _safe_relative(relative: str) -> str:
    """校验网盘返回的相对路径，防止路径穿越与非法文件名（需求 7.5）。"""
    parts: list[str] = []
    for piece in relative.replace("\\", "/").split("/"):
        if not piece or piece == ".":
            continue
        if piece == ".." or "\x00" in piece:
            raise CliError(f"不安全的文件名：{relative}", exit_code=ExitCode.USAGE)
        parts.append(piece)
    if not parts:
        raise CliError(f"无法解析文件名：{relative}", exit_code=ExitCode.USAGE)
    return "/".join(parts)


# --------------------------------------------------------------------------
# 远程文件收集（需求 7.1）
# --------------------------------------------------------------------------
def _collect(
    session: BaiduSession,
    sources: list[str],
    fsids: list[int],
    *,
    recursive: bool,
) -> list[_DownloadJob]:
    """展开网盘来源为待下载文件列表，保持目录结构。"""
    if not sources and not fsids:
        raise CliError("请至少指定一个网盘路径或 --fsid", exit_code=ExitCode.USAGE)
    jobs: list[_DownloadJob] = []
    for raw in sources:
        entry = _remote_stat(session, raw)
        if entry is None:
            raise CliError(f"网盘路径不存在：{raw}", exit_code=ExitCode.NOT_FOUND)
        if entry.isdir:
            if not recursive:
                raise CliError(
                    f"下载目录需显式指定 --recursive：{raw}", exit_code=ExitCode.USAGE
                )
            jobs.extend(_collect_dir(session, raw, entry))
        else:
            name = entry.filename or _basename(raw)
            jobs.append(
                _DownloadJob(
                    remote=entry.path or raw,
                    fsid=entry.fsid,
                    size=entry.size,
                    relative=_safe_relative(name),
                )
            )
    for value in fsids:
        info = session.execute(_resolve_call(int(value)))
        name = _basename(info.path or str(value))
        jobs.append(
            _DownloadJob(
                remote=info.path,
                fsid=info.fsid,
                size=info.size,
                relative=_safe_relative(name),
            )
        )
    return jobs


def _collect_dir(session: BaiduSession, root: str, entry: BaiduFile) -> list[_DownloadJob]:
    """递归收集目录下的全部文件，并保持相对目录结构。"""
    trimmed = root.rstrip("/")
    base = _safe_relative(entry.filename or _basename(trimmed))
    jobs: list[_DownloadJob] = []
    for item in session.execute(_iter_call(trimmed)):
        if item.isdir:
            continue
        relative = item.path[len(trimmed) :].lstrip("/") if item.path.startswith(trimmed) else ""
        jobs.append(
            _DownloadJob(
                remote=item.path,
                fsid=item.fsid,
                size=item.size,
                relative=f"{base}/{_safe_relative(relative or item.filename)}",
            )
        )
    return jobs


def _remote_stat(session: BaiduSession, path: str) -> BaiduFile | None:
    """查询远程路径；不存在时返回 ``None``。"""
    try:
        return session.execute(_stat_call(path))
    except BaiduApiError as exc:
        if exc.errno in _NOT_FOUND_ERRNOS:
            return None
        raise


def _stat_call(path: str) -> Callable[[Any], BaiduFile]:
    """返回绑定 ``path`` 的 stat 调用闭包。"""

    def call(client: Any) -> BaiduFile:
        return client.files.stat(path)

    return call


def _resolve_call(fsid: int) -> Callable[[Any], DownloadInfo]:
    """返回绑定 ``fsid`` 的下载信息解析闭包。"""

    def call(client: Any) -> DownloadInfo:
        return client.download.resolve(fsid=fsid)

    return call


def _iter_call(root: str) -> Callable[[Any], list[BaiduFile]]:
    """返回绑定 ``root`` 的递归目录迭代闭包（一次性取回结果）。"""

    def call(client: Any) -> list[BaiduFile]:
        return list(client.files.iter_dir(root, recursion=True))

    return call


# --------------------------------------------------------------------------
# 错误归一与结果输出
# --------------------------------------------------------------------------
def _as_bdm_error(exc: Exception) -> BdmError:
    """把任意异常归一为携带退出码的业务错误。"""
    if isinstance(exc, BdmError):
        return exc
    if isinstance(exc, CliError):
        return BdmError(_CODE_FOR_EXIT.get(exc.exit_code, ApiCode.INTERNAL_ERROR), exc.message)
    return BdmError(ApiCode.INTERNAL_ERROR, str(exc) or "下载失败")


def _failure_exit(error: BdmError) -> ExitCode:
    """下载失败统一映射到传输失败退出码（无法细分时）。"""
    code = exit_code_for(error)
    return ExitCode.TRANSFER if code == ExitCode.GENERAL else code


def _raise_failures(failures: list[tuple[str, BdmError]]) -> None:
    """存在失败项时以首个失败的退出码结束进程。"""
    if failures:
        raise typer.Exit(code=int(_failure_exit(failures[0][1])))


def _basename(path: str) -> str:
    """返回网盘路径的最后一段。"""
    return path.rstrip("/").rsplit("/", 1)[-1]


def _split_ext(name: str) -> tuple[str, str]:
    """拆分文件名为（主名, 扩展名），扩展名包含前导点。"""
    index = name.rfind(".")
    if index <= 0:
        return name, ""
    return name[:index], name[index:]


def _render_downloaded(console: Any, payload: dict[str, Any]) -> None:
    """以表格形式展示下载结果；存在失败项时列出失败原因。"""
    table = Table(title="下载结果")
    table.add_column("网盘路径")
    table.add_column("本地文件")
    table.add_column("大小", justify="right")
    for item in payload["downloaded"]:
        table.add_row(item["path"], item["local"], _human_size(int(item["size"])))
    console.print(table)
    failed = payload["failed"]
    if failed:
        detail = Table(title="失败明细", title_style="red")
        detail.add_column("网盘路径")
        detail.add_column("原因")
        for item in failed:
            detail.add_row(item["path"], item["message"])
        console.print(detail)
    console.print(f"成功 {len(payload['downloaded'])} 个，失败 {len(failed)} 个")


def _human_size(size: int) -> str:
    """将字节数格式化为人类可读字符串。"""
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    if size <= 0:
        return "-"
    value = float(size)
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    return f"{int(value)} {units[index]}" if index == 0 else f"{value:.1f} {units[index]}"
