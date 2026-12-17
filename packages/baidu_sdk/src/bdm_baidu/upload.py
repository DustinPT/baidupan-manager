"""百度网盘上传接口（需求 6.1 – 6.7）。

同时封装两类上传能力：

1. 单步上传：一次 HTTP 请求完成文件内容上传与文件创建；
2. 分片上传：``precreate`` -> ``superfile2`` -> ``create`` 三阶段流程。

文件内容始终由本地流直接发送给百度，不经过 Web 服务；
默认分片大小为 4 MB，可在构造或调用时调整以控制内存占用。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from bdm_baidu.errors import BaiduApiError
from bdm_baidu.http import PAN_HOST, BaiduHttp, parse_json, raise_for_errno
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import get_logger

# 默认上传分片大小（百度普通用户上限 4 MB）
DEFAULT_BLOCK_SIZE = 4 * 1024 * 1024
# 空内容分片 MD5（百度要求始终提供分片校验值）
EMPTY_BLOCK_MD5 = hashlib.md5(b"").hexdigest()
# 分片上传接口主机
PCS_HOST = "https://d.pcs.baidu.com"
# 单步上传候选主机。优先尝试常见可写 host，最后回退到既有 PCS_HOST。
SINGLE_UPLOAD_HOSTS = (
    "https://c.pcs.baidu.com",
    "https://c3.pcs.baidu.com",
    "https://panup.pcs.baidu.com",
    PCS_HOST,
)
RETRYABLE_BAIDU_ERRNO_DELAYS: dict[int, tuple[float, ...]] = {
    -1: (2.0, 4.0),
    2: (2.0, 4.0),
    20012: (2.0, 5.0, 10.0),
    31034: (2.0, 5.0, 10.0),
    20033: (3.0, 6.0, 12.0),
}

logger = get_logger("bdm_baidu.upload")
T = TypeVar("T")


class RewindableStream(Protocol):
    """可回到开头的顺序二进制流。

    本地文件对象、内存缓冲、spool 缓冲与 Multipart 逻辑流都满足该协议，
    因此上传接口无需感知输入的具体形态。
    """

    def read(self, size: int = ...) -> bytes:
        """读取至多 ``size`` 字节，到达末尾时返回空字节串。"""
        ...

    def seek(self, offset: int, whence: int = ...) -> int:
        """移动读取位置，上传流程只会调用 ``seek(0)``。"""
        ...


def _rewind(source: RewindableStream) -> None:
    """把输入流回到开头，保证可重复读取。"""
    source.seek(0)


def _upload_url(host: str) -> str:
    """构造上传接口完整 URL。"""
    return f"{host.rstrip('/')}/rest/2.0/pcs/file"


def _retryable_baidu_delay(exc: BaiduApiError) -> tuple[float, ...]:
    """返回百度业务错误对应的退避序列。"""
    return RETRYABLE_BAIDU_ERRNO_DELAYS.get(exc.errno, ())


def _call_with_baidu_backoff(operation: str, func: Callable[[], T]) -> T:
    """按百度业务错误码执行长退避重试。"""
    attempt = 0
    while True:
        try:
            return func()
        except BaiduApiError as exc:
            delays = _retryable_baidu_delay(exc)
            if attempt >= len(delays):
                raise
            delay = delays[attempt]
            logger.warning(
                "百度上传接口将按错误码退避重试（第 %d/%d 次） operation=%s errno=%s reason=%s delay=%.1fs",
                attempt + 1,
                len(delays),
                operation,
                exc.errno,
                exc,
                delay,
            )
            time.sleep(delay)
            attempt += 1


@dataclass(slots=True)
class PrecreateResult:
    """预上传结果。

    :param path: 百度规范化后的目标路径。
    :param uploadid: 本次上传会话标识，后续分片与创建均复用。
    :param block_list: 仍需上传的分片序号；为空表示全部命中秒传。
    """

    path: str
    uploadid: str
    block_list: list[int]


@dataclass(slots=True)
class UploadResult:
    """单个文件上传完成后的信息（需求 6.2 第 9 步）。"""

    path: str
    fsid: int
    size: int
    md5: str = ""
    uploaded_blocks: int = 0
    skipped_blocks: int = 0


UploadOnDup = str


class BaiduUploadApi:
    """百度网盘上传接口。

    :param access_token: 百度 Access Token。
    :param http: 可选的网盘 HTTP 客户端，便于测试注入或连接复用。
    :param pcs_http: 可选的分片上传 HTTP 客户端。
    :param block_size: 默认分片大小（字节）。
    """

    def __init__(
        self,
        access_token: str,
        *,
        http: BaiduHttp | None = None,
        pcs_http: BaiduHttp | None = None,
        block_size: int = DEFAULT_BLOCK_SIZE,
    ) -> None:
        self.access_token = access_token
        self.block_size = block_size
        self._http = http or BaiduHttp(base_url=PAN_HOST)
        self._owns_http = http is None
        self._pcs = pcs_http or BaiduHttp(base_url=PCS_HOST)
        self._owns_pcs = pcs_http is None

    # ---------- 分片校验 ----------
    def block_md5s(
        self, local_path: str | Path, *, block_size: int | None = None
    ) -> list[str]:
        """按分片流式计算本地文件的 MD5 列表（内存占用不超过一个分片）。"""
        chunk = block_size or self.block_size
        digests: list[str] = []
        with open(local_path, "rb") as handle:
            while True:
                block = handle.read(chunk)
                if not block:
                    break
                digests.append(hashlib.md5(block).hexdigest())
        return digests or [EMPTY_BLOCK_MD5]

    def iter_block_md5s(
        self, source: RewindableStream, *, block_size: int | None = None
    ) -> Iterator[str]:
        """按分片顺序迭代输入流的 MD5（每次仅驻留一个分片）。

        :param source: 可回读的顺序二进制流，迭代前应保证位于开头。
        """
        chunk = block_size or self.block_size
        while True:
            block = source.read(chunk)
            if not block:
                return
            yield hashlib.md5(block).hexdigest()

    def collect_block_md5s(
        self, source: RewindableStream, *, block_size: int | None = None
    ) -> list[str]:
        """返回输入流的完整分片 MD5 列表，空流返回单条空分片摘要。"""
        digests = list(self.iter_block_md5s(source, block_size=block_size))
        return digests or [EMPTY_BLOCK_MD5]

    # ---------- 单步上传 ----------
    def upload_once(
        self,
        local_path: str | Path,
        remote_path: str,
        *,
        ondup: UploadOnDup = "fail",
    ) -> UploadResult:
        """使用百度单步上传接口上传本地文件。"""
        source = Path(local_path)
        with source.open("rb") as handle:
            return self.upload_once_stream(
                handle,
                remote_path,
                size=source.stat().st_size,
                ondup=ondup,
                filename=source.name,
            )

    def upload_once_stream(
        self,
        source: RewindableStream,
        remote_path: str,
        *,
        size: int,
        ondup: UploadOnDup = "fail",
        filename: str = "upload.bin",
    ) -> UploadResult:
        """使用百度单步上传接口上传可回读流。"""
        last_error: BdmError | None = None
        for host in SINGLE_UPLOAD_HOSTS:
            _rewind(source)
            response = self._pcs.post(
                _upload_url(host),
                params={
                    "method": "upload",
                    "access_token": self.access_token,
                    "path": remote_path,
                    "ondup": ondup,
                },
                files={"file": (filename, source, "application/octet-stream")},
            )
            if response.status_code >= 500:
                last_error = BdmError(
                    ApiCode.UPSTREAM_ERROR,
                    f"百度单步上传接口返回 HTTP {response.status_code}",
                )
                continue
            payload = parse_json(response, context="百度单步上传接口")
            raise_for_errno(payload, context="upload")
            return UploadResult(
                path=str(payload.get("path") or remote_path),
                fsid=int(payload.get("fs_id") or payload.get("fsid") or 0),
                size=int(payload.get("size") or size),
                md5=str(payload.get("md5") or ""),
            )
        raise last_error or BdmError(ApiCode.UPSTREAM_ERROR, "百度单步上传接口不可用")

    # ---------- 三个上传步骤 ----------
    def precreate(
        self, path: str, size: int, md5s: Sequence[str], *, rtype: int = 0
    ) -> PrecreateResult:
        """调用预上传接口，返回 ``uploadid`` 与仍需上传的分片序号。

        :param rtype: 文件冲突策略；0 失败，1 重命名，2 按内容差异重命名，3 覆盖。
        """
        return _call_with_baidu_backoff(
            "precreate",
            lambda: self._precreate_once(path, size, md5s, rtype=rtype),
        )

    def _precreate_once(
        self, path: str, size: int, md5s: Sequence[str], *, rtype: int = 0
    ) -> PrecreateResult:
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={"method": "precreate", "access_token": self.access_token},
            data={
                "path": path,
                "size": size,
                "isdir": 0,
                "autoinit": 1,
                "rtype": str(rtype),
                "block_list": json.dumps(list(md5s)),
            },
        )
        payload = parse_json(response, context="百度预上传接口")
        raise_for_errno(payload, context="precreate")
        raw = payload.get("block_list")
        # 未返回该字段时按「全部需要上传」处理，保证兼容性
        needed = list(range(len(md5s))) if raw is None else [int(i) for i in raw]
        return PrecreateResult(
            path=str(payload.get("path") or path),
            uploadid=str(payload.get("uploadid") or ""),
            block_list=needed,
        )

    def upload_slice(self, path: str, uploadid: str, partseq: int, data: bytes) -> str:
        """上传单个分片，返回百度回传的分片 MD5。"""
        return _call_with_baidu_backoff(
            f"superfile2[{partseq}]",
            lambda: self._upload_slice_once(path, uploadid, partseq, data),
        )

    def _upload_slice_once(self, path: str, uploadid: str, partseq: int, data: bytes) -> str:
        response = self._pcs.post(
            "/rest/2.0/pcs/superfile2",
            params={
                "method": "upload",
                "access_token": self.access_token,
                "type": "tmpfile",
                "path": path,
                "uploadid": uploadid,
                "partseq": partseq,
            },
            files={"file": (f"part{partseq}", data)},
        )
        payload = parse_json(response, context="百度分片上传接口")
        raise_for_errno(payload, context="superfile2")
        return str(payload.get("md5") or "")

    def create_file(
        self,
        path: str,
        size: int,
        md5s: Sequence[str],
        uploadid: str,
        *,
        rtype: int = 0,
    ) -> UploadResult:
        """提交上传，创建最终文件。

        :param rtype: 文件冲突策略；必须与预上传阶段保持一致。
        """
        return _call_with_baidu_backoff(
            "create",
            lambda: self._create_file_once(path, size, md5s, uploadid, rtype=rtype),
        )

    def _create_file_once(
        self,
        path: str,
        size: int,
        md5s: Sequence[str],
        uploadid: str,
        *,
        rtype: int = 0,
    ) -> UploadResult:
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={"method": "create", "access_token": self.access_token},
            data={
                "path": path,
                "size": size,
                "isdir": 0,
                "rtype": str(rtype),
                "uploadid": uploadid,
                "block_list": json.dumps(list(md5s)),
            },
        )
        payload = parse_json(response, context="百度创建文件接口")
        raise_for_errno(payload, context="create")
        return UploadResult(
            path=str(payload.get("path") or path),
            fsid=int(payload.get("fsid") or 0),
            size=int(payload.get("size") or size),
            md5=str(payload.get("md5") or ""),
        )

    # ---------- 组合流程 ----------
    def upload(
        self,
        local_path: str | Path,
        remote_path: str,
        *,
        progress: Callable[[int], None] | None = None,
        on_session: Callable[[str], None] | None = None,
        on_part: Callable[[int], None] | None = None,
        uploadid: str = "",
        done_parts: Iterable[int] = (),
        block_size: int | None = None,
        rtype: int = 0,
    ) -> UploadResult:
        """完成一次完整上传。

        :param progress: 每上传一个分片后回调，参数为该分片字节数。
        :param on_session: 预上传完成后回调，参数为 ``uploadid``，便于本地
            记录断点状态。
        :param on_part: 每个分片成功后回调，参数为该分片序号。
        :param uploadid: 断点续传时复用的上传会话标识；为空则重新预上传。
        :param done_parts: 断点续传时已成功的分片序号，将被跳过。
        :param rtype: 文件冲突策略；必须与预上传/创建文件两个阶段保持一致。
        """
        source = Path(local_path)
        size = source.stat().st_size
        chunk = block_size or self.block_size
        md5s = self.block_md5s(source, block_size=chunk)

        if uploadid:
            # 断点续传：沿用已有会话，仅补传未完成分片
            session_id = uploadid
            finished = set(int(i) for i in done_parts)
            needed = [i for i in range(len(md5s)) if i not in finished]
            skipped = len(md5s) - len(needed)
        else:
            pre = self.precreate(remote_path, size, md5s, rtype=rtype)
            session_id = pre.uploadid
            needed = pre.block_list
            skipped = len(md5s) - len(needed)

        if on_session is not None:
            on_session(session_id)

        uploaded = 0
        with source.open("rb") as handle:
            for index in needed:
                handle.seek(index * chunk)
                block = handle.read(chunk)
                self.upload_slice(remote_path, session_id, index, block)
                uploaded += 1
                if progress is not None:
                    progress(len(block))
                if on_part is not None:
                    on_part(index)

        result = self.create_file(remote_path, size, md5s, session_id, rtype=rtype)
        result.uploaded_blocks = uploaded
        result.skipped_blocks = skipped
        return result

    def upload_stream(
        self,
        source: RewindableStream,
        remote_path: str,
        size: int,
        *,
        block_size: int | None = None,
        progress: Callable[[int], None] | None = None,
        on_session: Callable[[str], None] | None = None,
        on_part: Callable[[int], None] | None = None,
        rtype: int = 0,
    ) -> UploadResult:
        """从可回读流完成一次完整上传（内存缓冲、spool、逻辑流均可）。

        :param source: 可回读的顺序二进制流；本方法会两次顺序读取（先算摘要、
            再逐块上传），调用前无需关心当前位置。
        :param size: 对象总字节数。
        :param progress: 每上传一个分片后回调，参数为该分片字节数。
        :param on_session: 预上传完成后回调，参数为 ``uploadid``。
        :param on_part: 每个分片成功后回调，参数为该分片序号。
        :param rtype: 文件冲突策略；必须与预上传/创建文件两个阶段保持一致。
        """
        chunk = block_size or self.block_size
        _rewind(source)
        md5s = self.collect_block_md5s(source, block_size=chunk)

        pre = self.precreate(remote_path, size, md5s, rtype=rtype)
        needed = {int(i) for i in pre.block_list}
        if on_session is not None:
            on_session(pre.uploadid)

        _rewind(source)
        uploaded = 0
        index = 0
        while True:
            block = source.read(chunk)
            if not block:
                break
            if index in needed:
                self.upload_slice(remote_path, pre.uploadid, index, block)
                uploaded += 1
                if progress is not None:
                    progress(len(block))
                if on_part is not None:
                    on_part(index)
            index += 1

        result = self.create_file(remote_path, size, md5s, pre.uploadid, rtype=rtype)
        result.uploaded_blocks = uploaded
        result.skipped_blocks = len(md5s) - uploaded
        return result

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_http:
            self._http.close()
        if self._owns_pcs:
            self._pcs.close()
