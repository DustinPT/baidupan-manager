"""百度网盘上传接口（需求 6.1 – 6.7）。

实现百度开放平台的分片上传流程：

1. 预上传 ``precreate``，得到 ``uploadid`` 与仍需上传的分片序号；
2. 逐片上传到 ``superfile2`` 分片接口；
3. 调用 ``create`` 创建（提交）文件。

文件内容始终在本地按分片读取并直接发送给百度，不经过 Web 服务；
默认分片大小为 4 MB，可在构造或调用时调整以控制内存占用。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from bdm_baidu.http import PAN_HOST, BaiduHttp, parse_json, raise_for_errno

# 默认上传分片大小（百度普通用户上限 4 MB）
DEFAULT_BLOCK_SIZE = 4 * 1024 * 1024
# 空内容分片 MD5（百度要求始终提供分片校验值）
EMPTY_BLOCK_MD5 = hashlib.md5(b"").hexdigest()
# 分片上传接口主机
PCS_HOST = "https://d.pcs.baidu.com"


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

    # ---------- 三个上传步骤 ----------
    def precreate(self, path: str, size: int, md5s: Sequence[str]) -> PrecreateResult:
        """调用预上传接口，返回 ``uploadid`` 与仍需上传的分片序号。"""
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={"method": "precreate", "access_token": self.access_token},
            data={
                "path": path,
                "size": size,
                "isdir": 0,
                "autoinit": 1,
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
        self, path: str, size: int, md5s: Sequence[str], uploadid: str
    ) -> UploadResult:
        """提交上传，创建最终文件。"""
        response = self._http.post(
            "/rest/2.0/xpan/file",
            params={"method": "create", "access_token": self.access_token},
            data={
                "path": path,
                "size": size,
                "isdir": 0,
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
    ) -> UploadResult:
        """完成一次完整上传。

        :param progress: 每上传一个分片后回调，参数为该分片字节数。
        :param on_session: 预上传完成后回调，参数为 ``uploadid``，便于本地
            记录断点状态。
        :param on_part: 每个分片成功后回调，参数为该分片序号。
        :param uploadid: 断点续传时复用的上传会话标识；为空则重新预上传。
        :param done_parts: 断点续传时已成功的分片序号，将被跳过。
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
            pre = self.precreate(remote_path, size, md5s)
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

        result = self.create_file(remote_path, size, md5s, session_id)
        result.uploaded_blocks = uploaded
        result.skipped_blocks = skipped
        return result

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_http:
            self._http.close()
        if self._owns_pcs:
            self._pcs.close()
