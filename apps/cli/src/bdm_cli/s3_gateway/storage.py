"""上传缓冲抽象（S3 兼容网关设计 9.5、11.2）。

百度 ``precreate`` 要求先提交完整分片 MD5 列表，而该列表依赖完整对象内容，
因此上传对象必须提供一个「可重复读取」的缓冲。本模块提供：

- :class:`AdaptiveBuffer`：纯内存优先，超过阈值后自动受控溢出到本地 spool 文件。
- :class:`ConcatStream`：把多个可回读缓冲按序拼接成一个逻辑连续流，供
  Multipart 完成阶段多次顺序读取，无需生成完整合并临时文件。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Protocol

# 分块读取的默认块大小（1 MB）
DEFAULT_CHUNK_SIZE = 1024 * 1024


class ReadableStream(Protocol):
    """可顺序读取的二进制流。"""

    def read(self, size: int = ...) -> bytes:
        """读取至多 ``size`` 字节，到达末尾时返回空字节串。"""
        ...


class SeekableStream(ReadableStream, Protocol):
    """可回到开头的二进制流。"""

    def seek(self, offset: int, whence: int = ...) -> int:
        """移动读写位置。"""
        ...


class AdaptiveBuffer:
    """内存优先、超阈值溢出的可回读缓冲。

    :param threshold_bytes: 内存阈值（字节），超过后溢出到 spool 文件。
    :param spool_dir: spool 文件目录，为空时使用系统临时目录。
    """

    def __init__(self, *, threshold_bytes: int, spool_dir: Path | None = None) -> None:
        self._threshold = max(1, int(threshold_bytes))
        # 缓冲需跨方法复用，生命周期由本类 close() 显式管理
        self._file: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=self._threshold,
            mode="w+b",
            dir=str(spool_dir) if spool_dir is not None else None,
        )
        self._size = 0
        self._closed = False

    # ---------- 写入 ----------
    def write(self, data: bytes) -> int:
        """写入数据并累计大小。"""
        if not data:
            return 0
        self._file.write(data)
        self._size += len(data)
        return len(data)

    # ---------- 属性 ----------
    @property
    def size(self) -> int:
        """已缓冲的字节数。"""
        return self._size

    @property
    def storage_mode(self) -> str:
        """当前存储形态：``memory`` 或 ``spool``。"""
        return "memory" if self._size <= self._threshold else "spool"

    @property
    def closed(self) -> bool:
        """缓冲是否已关闭。"""
        return self._closed

    # ---------- 读取 ----------
    def rewind(self) -> None:
        """回到缓冲开头，保证可重复读取。"""
        self._file.seek(0)

    def seek(self, offset: int, whence: int = 0) -> int:
        """移动读取位置，满足可回读流协议。"""
        return self._file.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        """从当前位置读取数据。"""
        return self._file.read(size)

    def iter_chunks(self, size: int = DEFAULT_CHUNK_SIZE) -> Iterator[bytes]:
        """从当前位置起按 ``size`` 分块顺序迭代。"""
        while True:
            chunk = self._file.read(size)
            if not chunk:
                return
            yield chunk

    def iter_blocks(self, block_size: int) -> Iterator[bytes]:
        """回到开头后按百度分片大小顺序迭代。"""
        self.rewind()
        yield from self.iter_chunks(block_size)

    def close(self) -> None:
        """关闭并释放底层缓冲（spool 文件由临时文件机制自动清理）。"""
        if self._closed:
            return
        self._closed = True
        self._file.close()

    def __enter__(self) -> AdaptiveBuffer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class ConcatStream:
    """把多个可回读缓冲按序拼接成的逻辑连续流。

    Multipart 完成阶段需要多次顺序遍历整个对象：第一次计算完整对象的百度
    分片 MD5 列表，第二次逐块上传。本类只保留各 part 的缓冲引用，按需拼接
    读取，不生成完整合并文件。

    :param streams: 按 part 顺序排列的可回读缓冲。
    """

    def __init__(self, streams: Sequence[AdaptiveBuffer]) -> None:
        self._streams = list(streams)

    @property
    def size(self) -> int:
        """逻辑流的总字节数。"""
        return sum(stream.size for stream in self._streams)

    def rewind(self) -> None:
        """将所有子缓冲回到开头。"""
        for stream in self._streams:
            stream.rewind()

    def seek(self, offset: int, whence: int = 0) -> int:
        """仅支持回到开头（``seek(0)``），满足可回读流协议。"""
        if offset != 0 or whence != 0:
            raise NotImplementedError("逻辑流仅支持 seek(0)")
        self.rewind()
        return 0

    def read(self, size: int = -1) -> bytes:
        """从当前位置读取至多 ``size`` 字节，自动跨子缓冲拼接。"""
        if size is None or size < 0:
            return b"".join(self.iter_chunks())
        parts: list[bytes] = []
        remaining = size
        for stream in self._streams:
            if remaining <= 0:
                break
            chunk = stream.read(remaining)
            if chunk:
                parts.append(chunk)
                remaining -= len(chunk)
        return b"".join(parts)

    def iter_chunks(self, size: int = DEFAULT_CHUNK_SIZE) -> Iterator[bytes]:
        """从当前位置起按 ``size`` 顺序拼接迭代。"""
        for stream in self._streams:
            yield from stream.iter_chunks(size)

    def iter_blocks(self, block_size: int) -> Iterator[bytes]:
        """回到开头后按百度分片大小顺序迭代，自动跨子缓冲拼出等长分片。"""
        self.rewind()
        while True:
            block = self.read(block_size)
            if not block:
                return
            yield block

    def close(self) -> None:
        """关闭全部子缓冲。"""
        for stream in self._streams:
            stream.close()
        self._streams.clear()
