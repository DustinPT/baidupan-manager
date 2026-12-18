"""对象服务（S3 兼容网关设计 9.6、10.3 – 10.7、11.3）。

负责 Bucket 到百度目录的路径映射，以及 ``ListObjectsV2``、``HeadObject``、
``GetObject``、``PutObject``、``DeleteObject`` 的实现。所有百度调用都通过
:class:`~bdm_cli.s3_gateway.deps.BaiduProvider` 执行，从而复用登录态与 Token 刷新。

设计要点：

- ``PUT Object`` 使用百度三阶段上传流程；缓冲用于承接客户端请求体，并提供
  百度 ``precreate`` 所需的可重复读取能力。
- 列表、下载均按流式处理，不将整对象读入内存。
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, TypedDict

from bdm_baidu.client import BaiduPanClient
from bdm_baidu.download import DownloadInfo
from bdm_baidu.errors import BaiduApiError
from bdm_cli.s3_gateway.deps import GatewayState
from bdm_cli.s3_gateway.errors import S3Error, to_s3_error
from bdm_cli.s3_gateway.storage import AdaptiveBuffer
from bdm_core.errors import ApiCode, BdmError

# ListObjectsV2 单页上限（与 S3 默认一致）
DEFAULT_MAX_KEYS = 1000
# 目录占位对象按 0 字节文件处理，ETag 固定为空内容 MD5
DIR_PLACEHOLDER_ETAG = "d41d8cd98f00b204e9800998ecf8427e"
# 流式转发下载响应体的分块大小（1 MB）
STREAM_CHUNK_SIZE = 1024 * 1024


# --------------------------------------------------------------------------
# 路径映射
# --------------------------------------------------------------------------
def object_path(root_path: str, key: str) -> str:
    """将 S3 对象 key 映射为百度完整路径。"""
    base = (root_path or "").rstrip("/")
    clean = (key or "").lstrip("/")
    return f"{base}/{clean}" if clean else base


def parent_path(path: str) -> str:
    """返回路径的父目录（根目录返回 ``/``）。"""
    trimmed = (path or "").rstrip("/")
    index = trimmed.rfind("/")
    return trimmed[:index] if index > 0 else "/"


# --------------------------------------------------------------------------
# 上传
# --------------------------------------------------------------------------
def new_buffer(state: GatewayState) -> AdaptiveBuffer:
    """按网关运行参数创建上传缓冲。"""
    return AdaptiveBuffer(
        threshold_bytes=state.settings.memory_threshold_bytes,
        spool_dir=state.spool_dir,
    )


def put_object(
    state: GatewayState,
    *,
    root_path: str,
    key: str,
    buffer: AdaptiveBuffer,
    size: int,
    etag: str,
) -> dict[str, Any]:
    """将缓冲中的对象内容上传到百度。

    :param buffer: 已写入完整对象内容的可回读缓冲。
    :param size: 对象总字节数。
    :param etag: 对外返回的 ETag（通常为对象 MD5）。
    :return: 含 ``etag``、``size``、``path`` 的结果字典。
    """
    target = object_path(root_path, key)
    result = state.baidu.execute(
        lambda client: client.upload.upload_stream(buffer, target, size, rtype=3)
    )
    return {"etag": etag, "size": size, "path": result.path}


# --------------------------------------------------------------------------
# 对象元信息与下载
# --------------------------------------------------------------------------
def head_object(state: GatewayState, *, root_path: str, key: str) -> dict[str, Any]:
    """返回对象元信息（大小、ETag、修改时间）。

    :raises S3Error: 对象不存在或为目录时抛出 ``NoSuchKey``。
    """
    target = _target_path(root_path, key)
    try:
        entry = state.baidu.execute(lambda client: client.files.stat(target))
    except BdmError as exc:
        raise _object_error(exc, key) from exc
    if entry.isdir:
        if not _is_dir_placeholder(key):
            raise S3Error("NoSuchKey", f"对象不存在：{key}", status_code=404)
        return {
            "size": 0,
            "etag": DIR_PLACEHOLDER_ETAG,
            "mtime": entry.mtime,
            "content_type": "application/octet-stream",
        }
    return {
        "size": entry.size,
        "etag": entry.md5,
        "mtime": entry.mtime,
        "content_type": "application/octet-stream",
    }


def get_object_info(state: GatewayState, *, root_path: str, key: str) -> DownloadInfo:
    """解析对象的下载元信息（含临时下载地址）。

    :raises S3Error: 对象不存在时抛出 ``NoSuchKey``。
    """
    target = _target_path(root_path, key)
    try:
        entry = state.baidu.execute(lambda client: client.files.stat(target))
    except BdmError as exc:
        raise _object_error(exc, key) from exc
    if entry.isdir:
        if not _is_dir_placeholder(key):
            raise S3Error("NoSuchKey", f"对象不存在：{key}", status_code=404)
        return DownloadInfo(
            fsid=entry.fsid,
            path=entry.path or target,
            size=0,
            md5=DIR_PLACEHOLDER_ETAG,
            dlink="",
        )
    try:
        return state.baidu.execute(lambda client: client.download.resolve(path=target))
    except BdmError as exc:
        raise _object_error(exc, key) from exc


def stream_object(
    state: GatewayState,
    info: DownloadInfo,
    *,
    offset: int,
    length: int,
    chunk_size: int = STREAM_CHUNK_SIZE,
) -> Iterable[bytes]:
    """边读边转发百度下载响应体，避免整对象驻留内存。"""
    if info.size == 0 and not info.dlink:
        return
    manager = state.baidu.execute(
        lambda client: client.download.open_stream(info, offset=offset, length=length)
    )
    with manager as response:
        if response.status_code >= 400:
            raise S3Error("InternalError", "无法从百度获取对象内容", status_code=502)
        for chunk in response.iter_bytes(chunk_size):
            if chunk:
                yield chunk


def parse_range(header: str, size: int) -> tuple[int, int] | None:
    """解析 HTTP ``Range`` 头，返回 ``(offset, length)``；无有效范围时返回 ``None``。

    :raises S3Error: 范围语法非法或不可满足时抛出。
    """
    if not header or not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].strip()
    start_text, _, end_text = spec.partition("-")
    try:
        if start_text == "":
            suffix = int(end_text)
            if suffix <= 0:
                raise ValueError
            offset = max(0, size - suffix)
            return offset, size - offset
        offset = int(start_text)
        end = int(end_text) if end_text else size - 1
    except ValueError as exc:
        raise S3Error("InvalidArgument", "Range 头格式不正确", status_code=400) from exc
    if offset >= size or offset > end:
        raise S3Error("InvalidRange", "请求的字节范围不可满足", status_code=416)
    end = min(end, size - 1)
    return offset, end - offset + 1


# --------------------------------------------------------------------------
# 删除
# --------------------------------------------------------------------------
def delete_object(state: GatewayState, *, root_path: str, key: str) -> None:
    """删除对象；对象不存在时视为成功（S3 幂等语义）。"""
    target = _target_path(root_path, key)
    try:
        state.baidu.execute(lambda client: client.files.delete([target]))
    except BdmError as exc:
        if exc.code != ApiCode.NOT_FOUND:
            raise _object_error(exc, key) from exc


class DeleteResult(TypedDict):
    """``DeleteObjects`` 结果：成功删除的 key 与逐条错误明细。"""

    deleted: list[str]
    errors: list[dict[str, str]]


def delete_objects(
    state: GatewayState, *, root_path: str, keys: Iterable[str]
) -> DeleteResult:
    """批量删除对象，返回符合 ``DeleteObjects`` 语义的结果。"""
    key_list = [key for key in keys if key]
    if not key_list:
        return {"deleted": [], "errors": []}

    targets = [_target_path(root_path, key) for key in key_list]
    try:
        results = state.baidu.execute(lambda client: client.files.delete(targets))
    except BdmError as exc:
        raise to_s3_error(exc) from exc

    by_path = {result.path: result for result in results}
    deleted: list[str] = []
    errors: list[dict[str, str]] = []
    for key, target in zip(key_list, targets, strict=False):
        result = by_path.get(target)
        if result is None or result.errno in (-11, -9, 0):
            deleted.append(key)
            continue
        mapped = to_s3_error(BaiduApiError(result.errno, result.message or ""), resource=target)
        errors.append({"key": key, "code": mapped.code, "message": mapped.message})
    return {"deleted": deleted, "errors": errors}


# --------------------------------------------------------------------------
# 列表
# --------------------------------------------------------------------------
def list_objects(
    state: GatewayState,
    *,
    root_path: str,
    prefix: str = "",
    delimiter: str = "",
    max_keys: int = DEFAULT_MAX_KEYS,
    continuation_token: str = "",
    start_after: str = "",
) -> dict[str, Any]:
    """实现 ``ListObjectsV2`` 的列表、前缀与分隔符语义。

    :return: 含 ``contents``、``common_prefixes``、``is_truncated``、``next_token``。
    """
    limit = _limit(max_keys)
    entries, listed_directory = _resolve_list_entries(
        state,
        root_path=root_path,
        prefix=prefix,
        delimiter=delimiter,
    )

    contents_map: dict[str, dict[str, Any]] = {}
    prefix_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        entry_path = _entry_path(entry, listed_directory)
        key = _relative_key(root_path, entry_path)
        if entry.isdir:
            key = f"{key}/"
        if prefix and not key.startswith(prefix):
            continue
        remainder = key[len(prefix) :]
        if entry.isdir:
            contents_map[key] = _dir_object(key, mtime=entry.mtime)
            if delimiter and delimiter in remainder:
                index = remainder.index(delimiter)
                common = prefix + remainder[: index + len(delimiter)]
                prefix_map[common] = {"key": common, "prefix": True}
            continue
        if delimiter and delimiter in remainder:
            index = remainder.index(delimiter)
            common = prefix + remainder[: index + len(delimiter)]
            prefix_map[common] = {"key": common, "prefix": True}
            continue
        contents_map[key] = {
            "key": key,
            "size": entry.size,
            "etag": entry.md5,
            "last_modified": _iso(entry.mtime),
        }

    ordered = sorted(
        [*contents_map.values(), *prefix_map.values()],
        key=lambda item: (item["key"], 1 if item.get("prefix") else 0),
    )
    marker = _decode_token(continuation_token) or (start_after or "")
    if marker:
        ordered = [item for item in ordered if item["key"] > marker]

    truncated = len(ordered) > limit
    selected = ordered[:limit]
    contents = [item for item in selected if not item.get("prefix")]
    common_prefixes = [item["key"] for item in selected if item.get("prefix")]
    next_token = _encode_token(selected[-1]["key"]) if truncated and selected else ""
    return {
        "contents": contents,
        "common_prefixes": common_prefixes,
        "is_truncated": truncated,
        "next_token": next_token,
    }


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------
def _object_error(error: BdmError, key: str) -> Exception:
    """将百度错误映射为对象级 S3 错误（不存在映射为 ``NoSuchKey``）。"""
    if error.code == ApiCode.NOT_FOUND:
        return S3Error("NoSuchKey", f"对象不存在：{key}", status_code=404)
    return error


def _list_directory(root_path: str, prefix: str) -> str:
    """根据前缀推导需要列举的百度目录。"""
    if not prefix:
        return (root_path or "").rstrip("/") or "/"
    full = object_path(root_path, prefix)
    if full.endswith("/"):
        return full.rstrip("/") or "/"
    return parent_path(full)


def _resolve_list_entries(
    state: GatewayState,
    *,
    root_path: str,
    prefix: str,
    delimiter: str,
) -> tuple[list[Any], str]:
    """按前缀语义解析实际需要列举的百度目录与条目集合。"""
    recursive = not delimiter
    if not prefix:
        directory = (root_path or "").rstrip("/") or "/"
        return _listall_entries(state, directory, recursive=recursive), directory
    if prefix.endswith("/"):
        directory = object_path(root_path, prefix).rstrip("/") or "/"
        return (
            _listall_entries(
                state,
                directory,
                recursive=recursive,
                missing_returns_empty=True,
            ),
            directory,
        )

    parent_directory = _list_directory(root_path, prefix)
    fragment = prefix.rsplit("/", 1)[-1]
    direct_entries = _listall_entries(
        state,
        parent_directory,
        recursive=False,
        missing_returns_empty=True,
    )
    entries: list[Any] = []
    for entry in direct_entries:
        if not _entry_name(entry).startswith(fragment):
            continue
        entries.append(entry)
        if recursive and entry.isdir and entry.path:
            entries.extend(_listall_entries(state, entry.path, recursive=True))
    return entries, parent_directory


def _target_path(root_path: str, key: str) -> str:
    """将对象 key 解析为百度路径，目录占位对象会去掉末尾斜杠。"""
    clean_key = key[:-1] if _is_dir_placeholder(key) else key
    return object_path(root_path, clean_key)


def _is_dir_placeholder(key: str) -> bool:
    """判断 key 是否表示目录占位对象。"""
    return bool(key) and key.endswith("/")


def _listall_entries(
    state: GatewayState,
    directory: str,
    *,
    recursive: bool,
    missing_returns_empty: bool = False,
) -> list[Any]:
    """优先使用 ``listall`` 列举目录；命中频控时回退到 ``list``。"""
    return state.baidu.execute(
        lambda client: _collect_listall(
            client,
            directory,
            recursive=recursive,
            missing_returns_empty=missing_returns_empty,
        )
    )


def _collect_listall(
    client: BaiduPanClient,
    directory: str,
    *,
    recursive: bool,
    missing_returns_empty: bool,
) -> list[Any]:
    """在单次百度会话内使用 ``listall`` 读取目录列表。"""
    try:
        return list(client.files.iter_all(directory, recursion=recursive))
    except BaiduApiError as exc:
        if missing_returns_empty and _is_listall_missing(exc):
            return []
        if not _should_fallback_walk_dir(exc):
            raise
        try:
            if recursive:
                return _walk_dir(client, directory)
            return list(client.files.iter_dir(directory))
        except BdmError as fallback_exc:
            if missing_returns_empty and fallback_exc.code == ApiCode.NOT_FOUND:
                return []
            raise fallback_exc from exc


def _should_fallback_walk_dir(error: BaiduApiError) -> bool:
    """判断递归 ``listall`` 失败后是否应回退到逐层遍历。"""
    return error.code == ApiCode.RATE_LIMITED


def _is_listall_missing(error: BaiduApiError) -> bool:
    """判断 ``listall`` 是否明确表示目录不存在。"""
    return error.errno == 31066


def _walk_dir(client: BaiduPanClient, directory: str) -> list:
    """逐层遍历目录，在 ``listall`` 命中频控时作为回退路径。"""
    pending = [directory]
    entries: list[Any] = []
    while pending:
        current = pending.pop(0)
        page = client.files.list_dir(current)
        entries.extend(page)
        for entry in page:
            if entry.isdir and entry.path:
                pending.append(entry.path)
    return entries


def _entry_path(entry: Any, directory: str) -> str:
    """返回条目在百度上的完整路径。"""
    if entry.path:
        return entry.path
    return f"{directory.rstrip('/')}/{entry.filename}"


def _entry_name(entry: Any) -> str:
    """返回条目的文件名，兼容替身对象缺失字段的场景。"""
    if entry.filename:
        return entry.filename
    if entry.path:
        return entry.path.rstrip("/").rsplit("/", 1)[-1]
    return ""


def _relative_key(root_path: str, path: str) -> str:
    """将百度完整路径还原为相对 Bucket 根目录的对象 key。"""
    base = (root_path or "").rstrip("/")
    if path == base:
        return ""
    if path.startswith(base + "/"):
        return path[len(base) + 1 :]
    return path.lstrip("/")


def _dir_object(key: str, *, mtime: int) -> dict[str, Any]:
    """将百度目录映射为 ``dir/`` 占位对象。"""
    return {
        "key": key,
        "size": 0,
        "etag": DIR_PLACEHOLDER_ETAG,
        "last_modified": _iso(mtime),
    }


def _limit(max_keys: int) -> int:
    """规范化单页大小，限制在 ``1..DEFAULT_MAX_KEYS``。"""
    try:
        value = int(max_keys)
    except (TypeError, ValueError):
        return DEFAULT_MAX_KEYS
    return max(1, min(value, DEFAULT_MAX_KEYS))


def _iso(mtime: int) -> str:
    """将百度修改时间（Unix 秒）格式化为 S3 的 ISO 8601 形态。

    mtime 缺失时回退到 Unix 纪元：S3 SDK 要求时间字段非空，空字符串会导致
    客户端解析 ``LastModified`` 失败。
    """
    if not mtime:
        return "1970-01-01T00:00:00.000Z"
    return datetime.fromtimestamp(int(mtime), tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _encode_token(key: str) -> str:
    """将续传游标编码为对客户端透明的 token。"""
    return base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii")


def _decode_token(token: str) -> str:
    """解析续传游标；格式非法时返回空串（按从头开始处理）。"""
    if not token:
        return ""
    try:
        return base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return ""
