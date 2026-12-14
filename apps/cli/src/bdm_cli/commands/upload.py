"""上传命令（需求 6.1 – 6.7、8.2）。

实现单文件、批量与目录递归上传，支持冲突策略、进度展示、失败重试、
并发上传与本地断点续传。上传请求由 CLI 直接发送到百度网盘，文件内容
不经过 Web 服务。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from bdm_baidu.errors import BaiduApiError
from bdm_baidu.files import BaiduFile
from bdm_baidu.upload import DEFAULT_BLOCK_SIZE
from bdm_cli.baidu import BaiduSession
from bdm_cli.context import CliContext
from bdm_cli.errors import CliError, exit_code_for, guard
from bdm_cli.output import Renderer
from bdm_cli.transfer import TransferProgress, UploadTask, UploadTaskStore, task_key
from bdm_core.errors import ApiCode, BdmError, ExitCode

# 上传冲突策略（需求 6.3）
UPLOAD_ONDUPS = ("fail", "overwrite", "rename")
# 网络类失败的默认重试次数与退避基数（秒）
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 0.8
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


def _context(ctx: typer.Context) -> CliContext:
    """从 Typer 上下文取出 CLI 运行上下文。"""
    context = ctx.obj
    if not isinstance(context, CliContext):
        raise CliError("CLI 上下文未初始化", exit_code=ExitCode.GENERAL)
    return context


@dataclass(slots=True)
class _UploadJob:
    """一次待执行的上传任务。"""

    local: Path
    remote: str


@dataclass(slots=True)
class _WorkerConfig:
    """并发执行上传时的共享参数。"""

    ondup: str
    resume: bool
    no_progress: bool
    block_size: int


def upload(
    ctx: typer.Context,
    sources: list[str] = typer.Argument(..., help="本地文件或目录路径，可多个"),
    dest: str = typer.Argument("/", help="网盘目标目录"),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="递归上传目录"),
    ondup: str = typer.Option("", "--ondup", help="冲突策略：fail/overwrite/rename"),
) -> None:
    """上传本地文件或目录到百度网盘（直接访问百度 API）。"""
    context = _context(ctx)
    with guard(context.renderer):
        strategy = _resolve_ondup(context, ondup)
        jobs = _collect(sources, dest, recursive=recursive)
        if not jobs:
            empty: dict[str, Any] = {"uploaded": [], "failed": []}
            context.renderer.emit(
                empty, render=lambda console: console.print("没有需要上传的文件")
            )
            return

        config = _WorkerConfig(
            ondup=strategy,
            resume=context.resume,
            no_progress=context.no_progress,
            block_size=DEFAULT_BLOCK_SIZE,
        )
        store = UploadTaskStore(context.store.config_dir)
        session = BaiduSession(context)
        uploaded: list[dict[str, Any]] = []
        failures: list[tuple[str, BdmError]] = []
        try:
            session.client()  # 提前建立连接，避免并发创建客户端
            _dispatch(jobs, session, store, context, config, uploaded, failures)
        finally:
            session.close()

        payload = {
            "uploaded": uploaded,
            "failed": [{"local": local, "message": error.message} for local, error in failures],
        }
        context.renderer.emit(
            payload, render=lambda console: _render_uploaded(console, payload)
        )
        _raise_failures(failures)


def _dispatch(
    jobs: list[_UploadJob],
    session: BaiduSession,
    store: UploadTaskStore,
    context: CliContext,
    config: _WorkerConfig,
    uploaded: list[dict[str, Any]],
    failures: list[tuple[str, BdmError]],
) -> None:
    """按并发配置执行全部上传任务，单个文件失败不影响其他文件。"""
    workers = max(1, context.parallel)
    if workers > 1 and len(jobs) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_run_job, job, session, store, context.renderer, config): job
                for job in jobs
            }
            for future in as_completed(futures):
                job = futures[future]
                _collect_result(future, job, uploaded, failures)
        return
    for job in jobs:
        try:
            uploaded.append(_run_job(job, session, store, context.renderer, config))
        except Exception as exc:  # noqa: BLE001 - 单文件失败不中断整体
            failures.append((str(job.local), _as_bdm_error(exc)))


def _collect_result(
    future: Any,
    job: _UploadJob,
    uploaded: list[dict[str, Any]],
    failures: list[tuple[str, BdmError]],
) -> None:
    """汇总一个并发任务的结果。"""
    try:
        uploaded.append(future.result())
    except Exception as exc:  # noqa: BLE001 - 单文件失败不中断整体
        failures.append((str(job.local), _as_bdm_error(exc)))


def _run_job(
    job: _UploadJob,
    session: BaiduSession,
    store: UploadTaskStore,
    renderer: Renderer,
    config: _WorkerConfig,
) -> dict[str, Any]:
    """执行一次上传：冲突处理、断点续传记录、进度与重试。"""
    target, need_delete = _resolve_target(session, job.remote, config.ondup)
    _ensure_dir(session, _dirname(target))
    if need_delete:
        _delete_remote(session, target)

    stat = job.local.stat()
    key = task_key(job.local, target)
    task = store.load(key) if config.resume else None
    reuse = bool(task and task.uploadid and task.matches(job.local))
    state: dict[str, Any] = {
        "uploadid": task.uploadid if reuse and task else "",
        "done": list(task.done_parts) if reuse and task else [],
    }

    def record(status: str) -> None:
        store.save(
            key,
            UploadTask(
                local_path=str(job.local),
                size=stat.st_size,
                mtime=int(stat.st_mtime),
                remote_path=target,
                uploadid=str(state["uploadid"]),
                block_size=config.block_size,
                done_parts=list(state["done"]),
                status=status,
            ),
        )

    def on_session(uploadid: str) -> None:
        state["uploadid"] = uploadid
        record("uploading")

    def on_part(index: int) -> None:
        state["done"].append(index)
        record("uploading")

    with TransferProgress(
        renderer, total=stat.st_size, description=job.local.name, no_progress=config.no_progress
    ) as bar:
        result = _with_retry(
            lambda: session.execute(
                lambda client: client.upload.upload(
                    job.local,
                    target,
                    progress=bar.advance,
                    on_session=on_session,
                    on_part=on_part,
                    uploadid=state["uploadid"],
                    done_parts=list(state["done"]),
                )
            ),
            attempts=RETRY_ATTEMPTS,
        )

    store.remove(key)
    return {
        "local": str(job.local),
        "path": result.path or target,
        "size": result.size,
        "fsid": result.fsid,
        "blocks_uploaded": result.uploaded_blocks,
        "blocks_skipped": result.skipped_blocks,
    }


# --------------------------------------------------------------------------
# 冲突处理
# --------------------------------------------------------------------------
def _resolve_ondup(context: CliContext, ondup: str) -> str:
    """确定生效的冲突策略，命令行显式值优先于全局 ``--overwrite``。"""
    if ondup:
        value = ondup
    elif context.overwrite:
        value = "overwrite"
    else:
        value = "fail"
    if value not in UPLOAD_ONDUPS:
        raise CliError(
            f"不支持的冲突策略：{value}（可选 {'/'.join(UPLOAD_ONDUPS)}）",
            exit_code=ExitCode.USAGE,
        )
    return value


def _resolve_target(session: BaiduSession, remote: str, ondup: str) -> tuple[str, bool]:
    """返回最终可写入路径与是否需先删除同名远程文件。"""
    if _remote_stat(session, remote) is None:
        return remote, False
    if ondup == "fail":
        raise CliError(f"目标文件已存在：{remote}", exit_code=ExitCode.CONFLICT)
    if ondup == "overwrite":
        return remote, True
    return _next_available(session, remote), False


def _next_available(session: BaiduSession, remote: str) -> str:
    """为 ``rename`` 策略生成不冲突的目标路径。"""
    directory, name = _split(remote)
    stem, ext = _split_ext(name)
    for index in range(1, 1000):
        candidate = _join(directory, f"{stem} ({index}){ext}")
        if _remote_stat(session, candidate) is None:
            return candidate
    raise CliError("无法生成可用的目标文件名", exit_code=ExitCode.CONFLICT)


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


def _ensure_dir(session: BaiduSession, remote_dir: str) -> None:
    """确保远程目录存在（仅创建缺失的层级）。

    在百度「目录授权」下，重复创建已存在的系统级祖先目录（如 ``/apps``）会因
    不在授权写范围内而返回 ``errno=102``，因此这里逐级判断，仅为真正不存在的
    层级发起创建请求，避免误触授权范围之外的目录。
    """
    if not remote_dir or remote_dir == "/":
        return
    current = ""
    for part in (p for p in remote_dir.strip("/").split("/") if p):
        current = f"{current}/{part}"
        if _remote_stat(session, current) is None:
            session.execute(_mkdir_call(current))


def _mkdir_call(path: str) -> Callable[[Any], int]:
    """返回绑定 ``path`` 的 mkdir 调用闭包（仅创建单级目录）。"""

    def call(client: Any) -> int:
        return client.files.mkdir(path, exist_ok=True, parents=False)

    return call


def _delete_remote(session: BaiduSession, path: str) -> None:
    """删除已存在的远程文件，用于 ``overwrite`` 策略。"""
    session.execute(_delete_call(path))


def _delete_call(path: str) -> Callable[[Any], Any]:
    """返回绑定 ``path`` 的删除调用闭包。"""

    def call(client: Any) -> Any:
        return client.files.delete([path])

    return call


# --------------------------------------------------------------------------
# 重试与错误归一
# --------------------------------------------------------------------------
def _with_retry[T](func: Callable[[], T], *, attempts: int) -> T:
    """对网络类失败执行有限次数重试。"""
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except BdmError as exc:
            if not _is_retriable(exc) or attempt >= attempts:
                raise
            time.sleep(RETRY_BACKOFF * attempt)
    raise BdmError(ApiCode.INTERNAL_ERROR, "重试逻辑异常终止")  # pragma: no cover


def _is_retriable(error: BdmError) -> bool:
    """判断错误是否属于可重试的网络/上游类错误。"""
    return error.code in {ApiCode.UPSTREAM_ERROR, ApiCode.RATE_LIMITED}


def _as_bdm_error(exc: Exception) -> BdmError:
    """把任意异常归一为携带退出码的业务错误。"""
    if isinstance(exc, BdmError):
        return exc
    if isinstance(exc, CliError):
        return BdmError(_CODE_FOR_EXIT.get(exc.exit_code, ApiCode.INTERNAL_ERROR), exc.message)
    return BdmError(ApiCode.INTERNAL_ERROR, str(exc) or "上传失败")


def _failure_exit(error: BdmError) -> ExitCode:
    """上传失败统一映射到传输失败退出码（无法细分时）。"""
    code = exit_code_for(error)
    return ExitCode.TRANSFER if code == ExitCode.GENERAL else code


def _raise_failures(failures: list[tuple[str, BdmError]]) -> None:
    """存在失败项时以首个失败的退出码结束进程。"""
    if failures:
        raise typer.Exit(code=int(_failure_exit(failures[0][1])))


# --------------------------------------------------------------------------
# 路径与本地文件收集
# --------------------------------------------------------------------------
def _collect(sources: list[str], dest: str, *, recursive: bool) -> list[_UploadJob]:
    """展开本地来源为「本地文件 → 远程路径」列表，保持目录结构。"""
    jobs: list[_UploadJob] = []
    for raw in sources:
        source = Path(raw)
        if not source.exists():
            raise CliError(f"本地路径不存在：{raw}", exit_code=ExitCode.NOT_FOUND)
        if source.is_dir():
            if not recursive:
                raise CliError(
                    f"上传目录需显式指定 --recursive：{raw}", exit_code=ExitCode.USAGE
                )
            base = _join(dest, source.name)
            for item in sorted(source.rglob("*")):
                if item.is_file():
                    relative = item.relative_to(source).as_posix()
                    jobs.append(_UploadJob(item, _join(base, relative)))
        else:
            jobs.append(_UploadJob(source, _join(dest, source.name)))
    return jobs


def _join(directory: str, name: str) -> str:
    """拼接网盘路径。"""
    base = directory.rstrip("/")
    return f"{base}/{name}" if base else f"/{name}"


def _dirname(remote: str) -> str:
    """返回远程路径的父目录。"""
    return _split(remote)[0]


def _split(remote: str) -> tuple[str, str]:
    """拆分远程路径为（父目录, 名称）。"""
    trimmed = remote.rstrip("/")
    index = trimmed.rfind("/")
    if index <= 0:
        return "/", trimmed.lstrip("/")
    return trimmed[:index] or "/", trimmed[index + 1 :]


def _split_ext(name: str) -> tuple[str, str]:
    """拆分文件名为（主名, 扩展名），扩展名包含前导点。"""
    index = name.rfind(".")
    if index <= 0:
        return name, ""
    return name[:index], name[index:]


# --------------------------------------------------------------------------
# 人类可读渲染
# --------------------------------------------------------------------------
def _render_uploaded(console: Any, payload: dict[str, Any]) -> None:
    """以表格形式展示上传结果；存在失败项时列出失败原因。"""
    table = Table(title="上传结果")
    table.add_column("本地文件")
    table.add_column("网盘路径")
    table.add_column("大小", justify="right")
    for item in payload["uploaded"]:
        table.add_row(item["local"], item["path"], _human_size(int(item["size"])))
    console.print(table)
    failed = payload["failed"]
    if failed:
        detail = Table(title="失败明细", title_style="red")
        detail.add_column("本地文件")
        detail.add_column("原因")
        for item in failed:
            detail.add_row(item["local"], item["message"])
        console.print(detail)
    console.print(f"成功 {len(payload['uploaded'])} 个，失败 {len(failed)} 个")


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
