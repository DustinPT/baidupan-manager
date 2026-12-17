"""百度网盘文件管理接口封装（需求 5.4 – 5.11）。

仅在 CLI 侧直接调用，覆盖目录列表、文件搜索、文件详情、创建目录、
删除、移动、复制与重命名。所有接口统一处理百度 ``errno``、分页与中文
文件名/路径，并向调用方返回结构化结果。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from bdm_baidu.errors import BaiduApiError
from bdm_baidu.http import PAN_HOST, BaiduHttp, parse_json, raise_for_errno

# 目录列表排序字段（百度取值：name / time / size）
ORDER_FIELDS = frozenset({"name", "time", "size"})
# 目录列表单页上限
MAX_PAGE_SIZE = 1000
# 表示「已存在」的百度 errno
_EXISTS_ERRNOS = frozenset({-8, -12})
# 表示「不存在」的百度 errno
_NOT_FOUND_ERRNOS = frozenset({-9, -11})


@dataclass(slots=True)
class BaiduFile:
    """百度网盘中的一个文件或目录条目（需求 5.4 字段）。"""

    fsid: int
    filename: str
    path: str
    isdir: bool
    size: int = 0
    category: int = 0
    md5: str = ""
    ctime: int = 0
    mtime: int = 0

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> BaiduFile:
        """从百度返回的条目字典构造实例，兼容字段缺失。

        百度实际返回的时间字段为 ``server_*``（服务端时间）与 ``local_*``（客户端
        记录时间）；此处按「服务端优先、客户端兜底」取值，并兼容 ``mtime`` / ``ctime``
        这类简化字段名。
        """
        return cls(
            fsid=int(entry.get("fs_id") or entry.get("fsid") or 0),
            filename=str(entry.get("server_filename") or entry.get("filename") or ""),
            path=str(entry.get("path") or ""),
            isdir=bool(int(entry.get("isdir") or 0)),
            size=int(entry.get("size") or 0),
            category=int(entry.get("category") or 0),
            md5=str(entry.get("md5") or ""),
            ctime=int(
                entry.get("server_ctime") or entry.get("local_ctime") or entry.get("ctime") or 0
            ),
            mtime=int(
                entry.get("server_mtime") or entry.get("local_mtime") or entry.get("mtime") or 0
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        """转换为对外输出的字典（字段与需求 5.4 一致）。"""
        return {
            "fsid": self.fsid,
            "filename": self.filename,
            "path": self.path,
            "isdir": self.isdir,
            "size": self.size,
            "category": self.category,
            "md5": self.md5,
            "ctime": self.ctime,
            "mtime": self.mtime,
        }


@dataclass(slots=True)
class OperationResult:
    """单个路径的操作结果（删除/移动/复制等批量操作）。"""

    path: str
    errno: int
    message: str = ""

    @property
    def ok(self) -> bool:
        """该路径是否操作成功。"""
        return self.errno == 0


class BaiduFileApi:
    """百度网盘文件管理接口。

    :param access_token: 百度 Access Token。
    :param http: 可选的底层 HTTP 客户端，便于测试注入或连接复用。
    """

    def __init__(self, access_token: str, *, http: BaiduHttp | None = None) -> None:
        self.access_token = access_token
        self._http = http or BaiduHttp(base_url=PAN_HOST)
        self._owns_http = http is None

    # ---------- 目录列表 ----------
    def list_dir(
        self,
        path: str = "/",
        *,
        order: str = "name",
        desc: bool = False,
        start: int = 0,
        limit: int = MAX_PAGE_SIZE,
        recursion: bool = False,
    ) -> list[BaiduFile]:
        """列出指定目录（单页）。

        :param order: 排序字段，取值 ``name``、``time`` 或 ``size``。
        :param desc: 是否降序。
        :param recursion: 是否递归列出子目录。
        """
        if order not in ORDER_FIELDS:
            raise ValueError(f"不支持的排序字段：{order}")
        response = self._http.get(
            "/rest/2.0/xpan/file",
            params={
                "method": "list",
                "access_token": self.access_token,
                "dir": path,
                "order": order,
                "desc": 1 if desc else 0,
                "start": start,
                "limit": limit,
                "web": 1,
                "recursion": 1 if recursion else 0,
            },
        )
        payload = parse_json(response, context="百度目录列表接口")
        raise_for_errno(payload, context="list")
        return [BaiduFile.from_entry(entry) for entry in payload.get("list") or []]

    def iter_dir(
        self,
        path: str = "/",
        *,
        order: str = "name",
        desc: bool = False,
        recursion: bool = False,
    ) -> Iterator[BaiduFile]:
        """分页迭代指定目录下的全部条目。"""
        start = 0
        while True:
            page = self.list_dir(
                path,
                order=order,
                desc=desc,
                start=start,
                limit=MAX_PAGE_SIZE,
                recursion=recursion,
            )
            yield from page
            if len(page) < MAX_PAGE_SIZE:
                break
            start += MAX_PAGE_SIZE

    def list_all(
        self,
        path: str,
        *,
        order: str = "name",
        desc: bool = False,
        start: int = 0,
        limit: int = MAX_PAGE_SIZE,
        recursion: bool = True,
    ) -> tuple[list[BaiduFile], bool, int]:
        """调用 ``listall`` 获取文件列表，并返回分页信息。"""
        if order not in ORDER_FIELDS:
            raise ValueError(f"不支持的排序字段：{order}")
        response = self._http.get(
            "/rest/2.0/xpan/multimedia",
            params={
                "method": "listall",
                "access_token": self.access_token,
                "path": path,
                "order": order,
                "desc": 1 if desc else 0,
                "start": start,
                "limit": limit,
                "web": 1,
                "recursion": 1 if recursion else 0,
            },
        )
        payload = parse_json(response, context="百度递归文件列表接口")
        raise_for_errno(payload, context="listall")
        return (
            [BaiduFile.from_entry(entry) for entry in payload.get("list") or []],
            int(payload.get("has_more") or 0) == 1,
            int(payload.get("cursor") or 0),
        )

    def iter_all(
        self,
        path: str,
        *,
        order: str = "name",
        desc: bool = False,
        recursion: bool = True,
    ) -> Iterator[BaiduFile]:
        """按 ``listall`` 的 ``cursor`` 规则分页迭代文件列表。"""
        start = 0
        while True:
            page, has_more, cursor = self.list_all(
                path,
                order=order,
                desc=desc,
                start=start,
                limit=MAX_PAGE_SIZE,
                recursion=recursion,
            )
            yield from page
            if not has_more:
                break
            start = cursor

    # ---------- 搜索与详情 ----------
    def search(
        self,
        key: str,
        *,
        directory: str = "/",
        recursion: bool = True,
        category: int | None = None,
        page: int = 1,
        page_size: int = 100,
    ) -> list[BaiduFile]:
        """按文件名搜索（需求 5.5）。

        :param directory: 搜索起始目录。
        :param category: 文件类别筛选（百度 category 值）。
        """
        params: dict[str, Any] = {
            "method": "search",
            "access_token": self.access_token,
            "key": key,
            "dir": directory,
            "recursion": 1 if recursion else 0,
            "page": page,
            "num": page_size,
            "web": 1,
        }
        if category is not None:
            params["category"] = category
        response = self._http.get("/rest/2.0/xpan/file", params=params)
        payload = parse_json(response, context="百度文件搜索接口")
        raise_for_errno(payload, context="search")
        return [BaiduFile.from_entry(entry) for entry in payload.get("list") or []]

    def meta(self, fsids: Iterable[int]) -> list[BaiduFile]:
        """按文件 ID 批量获取文件详情（需求 5.6）。"""
        ids = [int(f) for f in fsids]
        if not ids:
            return []
        response = self._http.get(
            "/rest/2.0/xpan/multimedia",
            params={
                "method": "filemetas",
                "access_token": self.access_token,
                "fsids": json.dumps(ids),
                "dlink": 1,
                "extra": 1,
            },
        )
        payload = parse_json(response, context="百度文件详情接口")
        raise_for_errno(payload, context="filemetas")
        return [BaiduFile.from_entry(entry) for entry in payload.get("list") or []]

    def stat(self, path: str) -> BaiduFile:
        """按路径获取文件详情，不存在时抛出 :class:`BaiduApiError`。"""
        normalized = path.rstrip("/") or "/"
        if normalized == "/":
            raise ValueError("无法获取根目录详情，请指定具体路径")
        parent, name = _split_path(normalized)
        for entry in self.iter_dir(parent):
            if entry.filename == name or entry.path == normalized:
                return entry
        raise BaiduApiError(-9, f"文件或目录不存在：{normalized}")

    # ---------- 创建目录 ----------
    def mkdir(self, path: str, *, exist_ok: bool = False, parents: bool = True) -> int:
        """创建目录，返回目录 fsid（需求 5.7）。

        在百度「目录授权」下，授权范围之外的祖先目录（如 ``/apps``）不可写，
        重复创建会返回 ``errno=102``。因此创建链中**已存在的层级一律跳过**，
        仅对缺失层级发起创建请求；当 ``exist_ok=True`` 时，若最末一级目录已存在，
        也直接复用该目录而不再发起创建请求。

        :param exist_ok: 目标目录已存在时是否视为成功。
        :param parents: 为 ``False`` 时只处理目标目录，不涉及父级。
        """
        levels = _mkdir_chain(path)
        if not parents:
            levels = levels[-1:]
        skip_prefix_levels = _known_app_root_levels(levels)
        for level in levels[skip_prefix_levels:-1]:
            if not self._dir_exists(level):
                self._create_dir(level, exist_ok=True)
        if exist_ok:
            try:
                return self.stat(levels[-1]).fsid
            except BaiduApiError as exc:
                if exc.errno not in _NOT_FOUND_ERRNOS:
                    raise
        return self._create_dir(levels[-1], exist_ok=exist_ok)

    def _dir_exists(self, path: str) -> bool:
        """判断目录是否已存在；仅「不存在」返回 ``False``，其余错误照常抛出。"""
        try:
            self.stat(path)
        except BaiduApiError as exc:
            if exc.errno in _NOT_FOUND_ERRNOS:
                return False
            raise
        return True

    def _create_dir(self, path: str, *, exist_ok: bool) -> int:
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={"method": "create", "access_token": self.access_token},
            data={"path": path, "isdir": 1, "rtype": 0, "mode": 0},
        )
        payload = parse_json(response, context="百度创建目录接口")
        errno = int(payload.get("errno") or 0)
        if errno in _EXISTS_ERRNOS:
            if exist_ok:
                return int(payload.get("fsid") or 0)
            raise_for_errno(payload, context="create")
        raise_for_errno(payload, context="create")
        return int(payload.get("fsid") or 0)

    # ---------- 删除 / 移动 / 复制 / 重命名 ----------
    def delete(self, paths: Iterable[str]) -> list[OperationResult]:
        """批量删除文件或目录（需求 5.8）。"""
        return self._filemanager("delete", list(paths), {})

    def move(
        self, paths: Iterable[str], dest: str, *, ondup: str = "fail"
    ) -> list[OperationResult]:
        """批量移动文件或目录，可选重命名（需求 5.9）。"""
        return self._filemanager("move", list(paths), {"dst": dest, "ondup": ondup})

    def copy(
        self, paths: Iterable[str], dest: str, *, ondup: str = "fail"
    ) -> list[OperationResult]:
        """批量复制文件或目录（需求 5.10）。"""
        return self._filemanager("copy", list(paths), {"dst": dest, "ondup": ondup})

    def rename(self, path: str, newname: str) -> list[OperationResult]:
        """重命名文件或目录（需求 5.11）。"""
        return self._filemanager("rename", [path], {"newname": newname})

    def _filemanager(
        self, opera: str, paths: list[str], extra: Mapping[str, Any]
    ) -> list[OperationResult]:
        data: dict[str, Any] = {"filelist": json.dumps(paths, ensure_ascii=False)}
        data.update(extra)
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={
                "method": "filemanager",
                "opera": opera,
                "access_token": self.access_token,
            },
            data=data,
        )
        payload = parse_json(response, context=f"百度文件管理接口（{opera}）")
        raise_for_errno(payload, context=opera)
        return [_operation_result(entry) for entry in payload.get("info") or []]

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_http:
            self._http.close()


def _split_path(path: str) -> tuple[str, str]:
    """将路径拆分为父目录与文件/目录名。"""
    trimmed = path.rstrip("/")
    index = trimmed.rfind("/")
    if index <= 0:
        return "/", trimmed.lstrip("/")
    return trimmed[:index], trimmed[index + 1 :]


def _mkdir_chain(path: str) -> list[str]:
    """返回逐级创建目录所需的路径序列（从最浅层开始）。"""
    trimmed = path.strip()
    if not trimmed or trimmed == "/":
        raise ValueError("目录路径不能为空")
    parts = [p for p in trimmed.split("/") if p]
    return ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]


def _known_app_root_levels(levels: list[str]) -> int:
    """返回应跳过探测的应用根层级数。

    百度应用目录授权下，``/apps`` 与 ``/apps/<appname>`` 是既有授权根。
    对这些层级做存在性探测会触发对 ``/apps`` 的列表请求，部分环境中该请求
    不稳定或不在实际需要的访问范围内。目录创建只需从应用根以下继续即可。
    """
    if len(levels) >= 2 and levels[0] == "/apps":
        return 2
    return 0


def _operation_result(entry: Mapping[str, Any]) -> OperationResult:
    """将百度文件管理结果条目转换为 :class:`OperationResult`。"""
    return OperationResult(
        path=str(entry.get("path") or entry.get("from") or entry.get("to") or ""),
        errno=int(entry.get("errno") or 0),
        message=str(entry.get("errmsg") or ""),
    )
