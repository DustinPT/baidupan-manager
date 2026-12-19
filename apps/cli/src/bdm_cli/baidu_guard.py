"""百度网盘授权目录前置校验。

百度开放接口不会自动阻止应用访问授权目录之外的路径，因此 CLI 与本地 S3
网关在真正调用百度文件接口前，必须先基于 Web 端下发的 ``authorized_paths``
做本地边界校验。
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterable
from typing import Any

from bdm_core.errors import ApiCode, BdmError


def normalize_remote_path(path: str) -> str:
    """规范化百度网盘绝对路径。"""
    raw = (path or "").strip()
    if not raw:
        raise ValueError("网盘路径不能为空")
    if not raw.startswith("/"):
        raise ValueError(f"网盘路径必须为绝对路径：{path}")
    normalized = posixpath.normpath(raw)
    return normalized if normalized.startswith("/") else f"/{normalized}"


def normalize_authorized_paths(paths: Iterable[str]) -> list[str]:
    """规范化授权目录列表并去重。"""
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            path = normalize_remote_path(str(raw))
        except ValueError:
            continue
        if path in seen:
            continue
        normalized.append(path)
        seen.add(path)
    return normalized


class PathAuthorizer:
    """授权目录校验器。"""

    def __init__(self, paths: Iterable[str]) -> None:
        self._paths = tuple(normalize_authorized_paths(paths))

    @property
    def authorized_paths(self) -> list[str]:
        """返回当前生效的授权目录。"""
        return list(self._paths)

    def allows(self, path: str) -> bool:
        """判断路径是否位于任一授权目录之下。"""
        try:
            normalized = normalize_remote_path(path)
        except ValueError:
            return False
        if not self._paths:
            return False
        for allowed in self._paths:
            if allowed == "/":
                return True
            if normalized == allowed or normalized.startswith(f"{allowed}/"):
                return True
        return False

    def ensure_path(self, path: str, *, action: str) -> str:
        """确保路径在授权目录内，否则抛出拒绝访问错误。"""
        normalized = normalize_remote_path(path)
        if self.allows(normalized):
            return normalized
        if not self._paths:
            raise BdmError(
                ApiCode.FORBIDDEN,
                f"当前未同步到任何授权目录，已拒绝{action}：{normalized}",
            )
        raise BdmError(
            ApiCode.FORBIDDEN,
            f"路径超出授权目录，已拒绝{action}：{normalized}",
        )

    def ensure_paths(self, paths: Iterable[str], *, action: str) -> list[str]:
        """确保一组路径均在授权目录内。"""
        return [self.ensure_path(path, action=action) for path in paths]


class AuthorizedBaiduClient:
    """对百度客户端增加授权目录前置检查。"""

    def __init__(self, client: Any, authorized_paths: Iterable[str]) -> None:
        self._client = client
        self._authorizer = PathAuthorizer(authorized_paths)
        self.user = client.user
        self.files = _AuthorizedFiles(client.files, self._authorizer)
        self.upload = _AuthorizedUpload(client.upload, self._authorizer)
        self.download = _AuthorizedDownload(client.download, self._authorizer)

    @property
    def authorized_paths(self) -> list[str]:
        """返回当前生效的授权目录。"""
        return self._authorizer.authorized_paths

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class _AuthorizedFiles:
    """文件接口包装。"""

    def __init__(self, files: Any, authorizer: PathAuthorizer) -> None:
        self._files = files
        self._authorizer = authorizer

    def list_dir(self, path: str = "/", **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="列出目录")
        return self._files.list_dir(path, **kwargs)

    def iter_dir(self, path: str = "/", **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="列出目录")
        return self._files.iter_dir(path, **kwargs)

    def list_all(self, path: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="列出目录")
        return self._files.list_all(path, **kwargs)

    def iter_all(self, path: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="列出目录")
        return self._files.iter_all(path, **kwargs)

    def search(self, key: str, *, directory: str = "/", **kwargs: Any) -> Any:
        self._authorizer.ensure_path(directory, action="搜索目录")
        return self._files.search(key, directory=directory, **kwargs)

    def stat(self, path: str) -> Any:
        self._authorizer.ensure_path(path, action="读取路径")
        return self._files.stat(path)

    def mkdir(self, path: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="创建目录")
        return self._files.mkdir(path, **kwargs)

    def delete(self, paths: Iterable[str]) -> Any:
        targets = list(paths)
        self._authorizer.ensure_paths(targets, action="删除路径")
        return self._files.delete(targets)

    def move(self, paths: Iterable[str], dest: str, **kwargs: Any) -> Any:
        sources = list(paths)
        self._authorizer.ensure_paths(sources, action="移动源路径")
        self._authorizer.ensure_path(dest, action="写入目标目录")
        return self._files.move(sources, dest, **kwargs)

    def copy(self, paths: Iterable[str], dest: str, **kwargs: Any) -> Any:
        sources = list(paths)
        self._authorizer.ensure_paths(sources, action="复制源路径")
        self._authorizer.ensure_path(dest, action="写入目标目录")
        return self._files.copy(sources, dest, **kwargs)

    def rename(self, path: str, newname: str) -> Any:
        self._authorizer.ensure_path(path, action="重命名路径")
        return self._files.rename(path, newname)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._files, name)


class _AuthorizedUpload:
    """上传接口包装。"""

    def __init__(self, upload: Any, authorizer: PathAuthorizer) -> None:
        self._upload = upload
        self._authorizer = authorizer

    def upload(self, local_path: str, remote_path: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(remote_path, action="上传文件")
        return self._upload.upload(local_path, remote_path, **kwargs)

    def upload_stream(self, source: Any, remote_path: str, size: int, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(remote_path, action="上传对象")
        return self._upload.upload_stream(source, remote_path, size, **kwargs)

    def upload_once(self, local_path: str, remote_path: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(remote_path, action="上传文件")
        return self._upload.upload_once(local_path, remote_path, **kwargs)

    def upload_once_stream(
        self, source: Any, remote_path: str, *, size: int, **kwargs: Any
    ) -> Any:
        self._authorizer.ensure_path(remote_path, action="上传文件")
        return self._upload.upload_once_stream(source, remote_path, size=size, **kwargs)

    def precreate(self, path: str, size: int, md5s: Any, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="预创建上传目标")
        return self._upload.precreate(path, size, md5s, **kwargs)

    def upload_slice(self, path: str, uploadid: str, partseq: int, data: bytes) -> Any:
        self._authorizer.ensure_path(path, action="上传分片")
        return self._upload.upload_slice(path, uploadid, partseq, data)

    def create_file(self, path: str, size: int, md5s: Any, uploadid: str, **kwargs: Any) -> Any:
        self._authorizer.ensure_path(path, action="创建上传文件")
        return self._upload.create_file(path, size, md5s, uploadid, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._upload, name)


class _AuthorizedDownload:
    """下载接口包装。"""

    def __init__(self, download: Any, authorizer: PathAuthorizer) -> None:
        self._download = download
        self._authorizer = authorizer

    def resolve(self, *, path: str = "", fsid: int = 0) -> Any:
        if path:
            self._authorizer.ensure_path(path, action="解析下载目标")
            return self._download.resolve(path=path, fsid=fsid)
        if fsid:
            raise BdmError(
                ApiCode.FORBIDDEN,
                "按 fsid 访问无法在访问前校验授权目录，请改用网盘路径",
            )
        return self._download.resolve(path=path, fsid=fsid)

    def download(
        self,
        remote_path: str,
        local_path: str,
        *,
        fsid: int = 0,
        **kwargs: Any,
    ) -> Any:
        if remote_path:
            self._authorizer.ensure_path(remote_path, action="下载文件")
            return self._download.download(remote_path, local_path, fsid=fsid, **kwargs)
        if fsid:
            raise BdmError(
                ApiCode.FORBIDDEN,
                "按 fsid 下载无法在访问前校验授权目录，请改用网盘路径",
            )
        return self._download.download(remote_path, local_path, fsid=fsid, **kwargs)

    def open_stream(self, info: Any, **kwargs: Any) -> Any:
        path = str(getattr(info, "path", "") or "")
        self._authorizer.ensure_path(path, action="读取文件内容")
        return self._download.open_stream(info, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._download, name)
