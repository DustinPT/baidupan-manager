"""百度网盘下载接口（需求 7.1 – 7.5）。

实现百度开放平台的下载流程：

1. 获取文件信息（按路径或 ``fsid``）；
2. 通过 ``filemetas``（``dlink=1``）获取临时下载地址；
3. CLI 直接请求该地址，边读边写入本地临时文件；
4. 校验大小与 MD5 后，将临时文件重命名为目标文件。

下载地址带有短时效授权参数，仅用于本次请求，不写入日志（脱敏处理见
:mod:`bdm_baidu.http`）；文件内容始终由 CLI 直接从百度获取，不经过 Web 服务。
半途中断时保留临时文件，配合 HTTP Range 或应用层偏移实现断点续传。
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from bdm_baidu.files import BaiduFile, BaiduFileApi
from bdm_baidu.http import PAN_HOST, BaiduHttp, parse_json, raise_for_errno
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import get_logger

logger = get_logger("bdm_baidu.download")

# 流式读取分块大小（控制本地内存占用）
DEFAULT_CHUNK_SIZE = 1024 * 1024
# 下载临时文件后缀（需求 7.5：临时文件使用安全文件名）
PART_SUFFIX = ".bdm.part"
# 百度下载地址要求使用该 User-Agent
DLINK_USER_AGENT = "pan.baidu.com"
# 标准 MD5 形态（32 位十六进制小写）
_MD5_PATTERN = re.compile(r"[0-9a-f]{32}")


@dataclass(slots=True)
class DownloadInfo:
    """下载所需的文件元信息（需求 7.2 第 1、2 步）。"""

    fsid: int
    path: str
    size: int
    md5: str = ""
    dlink: str = ""


@dataclass(slots=True)
class DownloadResult:
    """单个文件下载完成后的信息。"""

    path: str
    local_path: str
    size: int
    md5: str = ""
    resumed_from: int = 0
    verified: bool = False


class BaiduDownloadApi:
    """百度网盘下载接口。

    :param access_token: 百度 Access Token。
    :param http: 可选的网盘 HTTP 客户端，便于测试注入或连接复用。
    :param dlink_http: 可选的下载地址 HTTP 客户端。
    :param chunk_size: 默认流式读取分块大小（字节）。
    """

    def __init__(
        self,
        access_token: str,
        *,
        http: BaiduHttp | None = None,
        dlink_http: BaiduHttp | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        self.access_token = access_token
        self.chunk_size = chunk_size
        self._http = http or BaiduHttp(base_url=PAN_HOST)
        self._owns_http = http is None
        self._files = BaiduFileApi(access_token, http=self._http)
        self._dlink = dlink_http or BaiduHttp()
        self._owns_dlink = dlink_http is None

    # ---------- 下载地址获取 ----------
    def resolve(self, *, path: str = "", fsid: int = 0) -> DownloadInfo:
        """解析下载元信息与临时下载地址（需求 7.1「按 fsid / 按路径」）。

        :param path: 网盘文件路径，与 ``fsid`` 至少提供一个。
        :param fsid: 文件 ID，优先级高于 ``path``。
        :raises BdmError: 目标不存在、是目录或未返回下载地址时抛出。
        """
        if not fsid and not path:
            raise BdmError(ApiCode.PARAMETER_ERROR, "下载需要指定网盘路径或 fsid")
        if path and not fsid:
            entry = self._files.stat(path)
            if entry.isdir:
                raise BdmError(ApiCode.PARAMETER_ERROR, f"目标是目录，无法直接下载：{path}")
            fsid = entry.fsid
        return self._resolve_fsid(fsid, fallback_path=path)

    def _resolve_fsid(self, fsid: int, *, fallback_path: str = "") -> DownloadInfo:
        """按 ``fsid`` 获取文件详情与下载地址。"""
        response = self._http.get(
            "/rest/2.0/xpan/multimedia",
            params={
                "method": "filemetas",
                "access_token": self.access_token,
                "fsids": f"[{int(fsid)}]",
                "dlink": 1,
                "thumb": 0,
                "extra": 0,
            },
        )
        payload = parse_json(response, context="百度文件详情接口")
        raise_for_errno(payload, context="filemetas")
        entries = payload.get("list") or []
        if not entries:
            raise BdmError(ApiCode.NOT_FOUND, f"未找到文件信息：{fallback_path or fsid}")
        entry = BaiduFile.from_entry(entries[0])
        dlink = str(entries[0].get("dlink") or "")
        if not dlink:
            raise BdmError(ApiCode.UPSTREAM_ERROR, "百度未返回下载地址，请稍后重试")
        return DownloadInfo(
            fsid=entry.fsid or int(fsid),
            path=entry.path or fallback_path,
            size=entry.size,
            md5=entry.md5,
            dlink=dlink,
        )

    # ---------- 流式下载与校验 ----------
    def download(
        self,
        remote_path: str,
        local_path: str | Path,
        *,
        fsid: int = 0,
        progress: Callable[[int], None] | None = None,
        resume: bool = False,
        chunk_size: int | None = None,
        info: DownloadInfo | None = None,
    ) -> DownloadResult:
        """下载单个文件到本地（需求 7.2、7.4、7.5）。

        :param progress: 每写入一块数据后回调，参数为该块字节数。
        :param resume: 是否复用已存在的临时文件续传（优先使用 HTTP Range）。
        :param info: 已解析的下载元信息，缺省时按 ``remote_path`` / ``fsid`` 获取。
        :raises BdmError: 下载失败或完整性校验失败时抛出，临时文件保留以便续传。
        """
        meta = info or self.resolve(path=remote_path, fsid=fsid)
        target = Path(local_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = part_path(target)

        offset = 0
        if part.exists():
            if resume:
                offset = part.stat().st_size
            else:
                part.unlink()
        if offset > meta.size:
            # 临时文件比目标文件还大，视为无效状态，重新下载
            offset = 0
            part.unlink(missing_ok=True)

        reused = 0
        if offset < meta.size:
            reused = self._write_stream(
                meta, part, offset=offset, progress=progress, chunk_size=chunk_size
            )
        verified = self._verify(part, meta)
        os.replace(part, target)
        return DownloadResult(
            path=meta.path,
            local_path=str(target),
            size=meta.size,
            md5=meta.md5,
            resumed_from=reused,
            verified=verified,
        )

    def _write_stream(
        self,
        info: DownloadInfo,
        part: Path,
        *,
        offset: int,
        progress: Callable[[int], None] | None,
        chunk_size: int | None,
    ) -> int:
        """将下载响应流写入临时文件，返回复用的已下载字节数。"""
        size = chunk_size or self.chunk_size
        with self._open_dlink(info.dlink, offset=offset) as response:
            if response.status_code >= 400:
                raise BdmError(
                    ApiCode.UPSTREAM_ERROR,
                    f"下载地址不可用（HTTP {response.status_code}），请重试",
                )
            resumed = offset > 0 and response.status_code == 206
            if offset > 0 and not resumed:
                # Range 不可用：明确提示并从头重新下载（需求 7.4）
                logger.warning("服务器不支持断点续传，已重新下载：%s", info.path or info.fsid)
            with open(part, "ab" if resumed else "wb") as handle:
                for chunk in response.iter_bytes(size):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    if progress is not None:
                        progress(len(chunk))
            return offset if resumed else 0

    def _open_dlink(self, dlink: str, *, offset: int) -> AbstractContextManager[httpx.Response]:
        """构造下载请求（附带 Token；断点续传时附带 Range 头）。"""
        return self._dlink.stream(
            "GET", self._with_token(dlink), headers=self._range_headers(offset, None)
        )

    def open_stream(
        self,
        info: DownloadInfo,
        *,
        offset: int = 0,
        length: int | None = None,
    ) -> AbstractContextManager[httpx.Response]:
        """打开下载地址的流式响应，供需要自行转发响应体的调用方使用。

        本地网关的 ``GetObject`` 通过本方法按 ``Range`` 边读边转发，避免整文件
        驻留内存。

        :param info: 已解析的下载元信息。
        :param offset: 起始字节偏移；大于 0 时携带 ``Range`` 头。
        :param length: 需要读取的字节数；为 ``None`` 时读取到结尾。
        """
        return self._dlink.stream(
            "GET",
            self._with_token(info.dlink),
            headers=self._range_headers(offset, length),
        )

    def _range_headers(self, offset: int, length: int | None) -> dict[str, str]:
        """构造下载请求头（含按需附加的 ``Range``）。"""
        headers = {"User-Agent": DLINK_USER_AGENT}
        if length is not None:
            headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        elif offset > 0:
            headers["Range"] = f"bytes={offset}-"
        return headers

    def _with_token(self, dlink: str) -> str:
        """为下载地址附加 Access Token（下载地址本身可能已带授权参数）。"""
        separator = "&" if "?" in dlink else "?"
        return f"{dlink}{separator}access_token={quote(self.access_token)}"

    def _verify(self, part: Path, info: DownloadInfo) -> bool:
        """校验临时文件大小与 MD5（需求 7.4：校验失败不得标记成功）。

        :return: 是否完成了 MD5 校验；百度返回的 ``md5`` 不是合法 MD5 时无法校验，
            此时仅校验大小并返回 ``False``。
        :raises BdmError: 大小不符或 MD5 不符时抛出，临时文件保留以便重试。
        """
        actual = part.stat().st_size
        if actual != info.size:
            raise BdmError(
                ApiCode.INTERNAL_ERROR,
                f"下载文件大小校验失败（期望 {info.size} 字节，实际 {actual} 字节）",
            )
        if not _MD5_PATTERN.fullmatch(info.md5):
            # 百度对部分文件（如秒传文件）返回的不是标准 MD5，接口未提供可用校验值，
            # 此时按需求 7.4「接口支持时」的口径跳过 MD5 校验，避免误判下载失败
            logger.warning("百度未提供合法 MD5，跳过校验：%s", info.path or info.fsid)
            return False
        digest = self._file_md5(part)
        if digest != info.md5:
            raise BdmError(ApiCode.INTERNAL_ERROR, "下载文件 MD5 校验失败，已保留临时文件")
        return True

    def _file_md5(self, part: Path) -> str:
        """流式计算本地文件的 MD5。"""
        hasher = hashlib.md5()
        with open(part, "rb") as handle:
            while True:
                block = handle.read(self.chunk_size)
                if not block:
                    break
                hasher.update(block)
        return hasher.hexdigest()

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_dlink:
            self._dlink.close()
        if self._owns_http:
            self._http.close()


def part_path(target: str | Path) -> Path:
    """返回目标文件对应的下载临时文件路径（需求 7.5）。"""
    path = Path(target)
    return path.with_name(f"{path.name}{PART_SUFFIX}")
