"""CLI 传输任务状态与进度展示（需求 6.4、6.6）。

- :class:`UploadTask` / :class:`UploadTaskStore`：在本地保存上传任务状态
  （本地文件信息、目标路径、``uploadid``、分片大小、已完成分片等），
  供断点续传复用，不依赖 Web 服务。
- :class:`TransferProgress`：人类可读模式下的 Rich 进度展示；在 JSON、安静
  或显式关闭进度时退化为空实现，确保 ``--json`` 输出不被污染。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from bdm_cli.output import Renderer

_TASKS_DIR = "tasks"
# 任务状态允许保留的最长天数，超期任务在保存时顺带清理
TASK_RETENTION_DAYS = 7


@dataclass(slots=True)
class UploadTask:
    """一次上传任务的本地断点状态（需求 6.6 字段）。"""

    local_path: str
    size: int
    mtime: int
    remote_path: str
    uploadid: str
    block_size: int
    content_md5: str = ""
    done_parts: list[int] = field(default_factory=list)
    created_at: int = 0
    status: str = "pending"

    def matches(self, path: Path) -> bool:
        """判断任务是否仍适用于给定本地文件（大小与修改时间一致）。"""
        try:
            stat = path.stat()
        except OSError:
            return False
        return stat.st_size == self.size and int(stat.st_mtime) == self.mtime


def task_key(local_path: Path, remote_path: str) -> str:
    """根据本地绝对路径与目标路径生成稳定的任务标识。"""
    raw = f"{local_path.resolve()}\n{remote_path}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class UploadTaskStore:
    """上传任务状态的本地存储（受限权限文件）。"""

    def __init__(self, config_dir: Path | str) -> None:
        self._dir = Path(config_dir) / _TASKS_DIR

    def path_for(self, key: str) -> Path:
        """返回指定任务的状态文件路径。"""
        return self._dir / f"{key}.json"

    def load(self, key: str) -> UploadTask | None:
        """读取任务状态，文件损坏或不存在时返回 ``None``。"""
        target = self.path_for(key)
        if not target.exists():
            return None
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return UploadTask(
            local_path=str(data.get("local_path") or ""),
            size=int(data.get("size") or 0),
            mtime=int(data.get("mtime") or 0),
            remote_path=str(data.get("remote_path") or ""),
            uploadid=str(data.get("uploadid") or ""),
            block_size=int(data.get("block_size") or 0),
            content_md5=str(data.get("content_md5") or ""),
            done_parts=[int(i) for i in data.get("done_parts") or []],
            created_at=int(data.get("created_at") or 0),
            status=str(data.get("status") or "pending"),
        )

    def save(self, key: str, task: UploadTask) -> None:
        """保存任务状态并顺带清理超期任务。"""
        if not task.created_at:
            task.created_at = int(time.time())
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        target = self.path_for(key)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(task), ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(target)
        os.chmod(target, 0o600)
        self.purge_expired()

    def remove(self, key: str) -> None:
        """删除任务状态（上传成功或确定放弃时调用）。"""
        target = self.path_for(key)
        try:
            target.unlink()
        except FileNotFoundError:
            return

    def purge_expired(self, *, now: int | None = None) -> None:
        """清理创建时间超出保留期的任务状态。"""
        if not self._dir.exists():
            return
        cutoff = (now if now is not None else int(time.time())) - TASK_RETENTION_DAYS * 86400
        for item in self._dir.glob("*.json"):
            try:
                data = json.loads(item.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if int(data.get("created_at") or 0) < cutoff:
                try:
                    item.unlink()
                except OSError:
                    continue


class TransferProgress:
    """Rich 进度展示；不可用时为空实现。

    :param renderer: 输出渲染器，用于判断当前是否处于 JSON/安静模式。
    :param total: 总字节数，未知时传 0。
    :param description: 进度描述（通常为文件名）。
    """

    def __init__(
        self,
        renderer: Renderer,
        *,
        total: int = 0,
        description: str = "",
        no_progress: bool = False,
    ) -> None:
        self._enabled = not (renderer.json_output or renderer.quiet or no_progress)
        self._total = total
        self._description = description
        self._progress: Progress | None = None
        self._task_id: Any = None
        self._uploaded = 0

    @property
    def enabled(self) -> bool:
        """当前是否实际展示进度。"""
        return self._enabled

    def __enter__(self) -> TransferProgress:
        if self._enabled:
            self._progress = Progress(
                TextColumn("[bold]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
            )
            self._progress.start()
            self._task_id = self._progress.add_task(
                self._description or "上传", total=self._total or None
            )
        return self

    def advance(self, amount: int) -> None:
        """推进进度。"""
        self._uploaded += amount
        if self._progress is not None and self._task_id is not None:
            self._progress.advance(self._task_id, amount)

    def __exit__(self, *_exc: object) -> None:
        if self._progress is not None:
            self._progress.stop()
            self._progress = None
