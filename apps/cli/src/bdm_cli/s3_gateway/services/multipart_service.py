"""Multipart 服务（S3 兼容网关设计 9.7、12）。

网关对客户端暴露标准 S3 Multipart 语义，但内部并不把 S3 part 机械映射为百度
分片，而是：

- ``UploadPart`` 阶段仅把每个 part 缓冲在本地，暂不向百度提交；
- ``CompleteMultipartUpload`` 阶段把各 part 缓冲拼接为逻辑连续流，先计算完整
  对象的百度分片 MD5 列表，再顺序上传并提交，全程不生成完整合并临时文件。

运行态（会话与分片元数据）完全保存在进程内，分片内容通过缓冲抽象按需溢出到
临时 spool 文件；网关重启后未完成的 Multipart 会话不会恢复。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, cast

from bdm_cli.s3_gateway.deps import GatewayState, MultipartPartState, MultipartUploadState
from bdm_cli.s3_gateway.errors import S3Error
from bdm_cli.s3_gateway.services.object_service import ensure_parent_dir, object_path
from bdm_cli.s3_gateway.storage import AdaptiveBuffer, ConcatStream
from bdm_core.timeutil import utcnow

# 会话状态取值
STATUS_ACTIVE = "active"
STATUS_ABORTED = "aborted"
STATUS_EXPIRED = "expired"


def create(state: GatewayState, *, bucket: str, key: str, root_path: str) -> str:
    """创建 Multipart 上传会话并返回对外 ``upload_id``。"""
    reap(state)
    upload_id = uuid.uuid4().hex
    target = object_path(root_path, key)
    state.uploads[upload_id] = MultipartUploadState(
        upload_id=upload_id,
        bucket_name=bucket,
        object_key=key,
        target_path=target,
        status=STATUS_ACTIVE,
        storage_mode="memory",
        created_at=utcnow(),
        expires_at=utcnow() + timedelta(hours=state.settings.multipart_expire_hours),
    )
    return upload_id


def store_part(
    state: GatewayState,
    *,
    upload_id: str,
    part_number: int,
    buffer: AdaptiveBuffer,
    etag: str,
    sha256_hex: str,
) -> None:
    """保存一个已读取完成的分片缓冲及其元数据。

    :param buffer: 已写入分片内容的缓冲，由网关接管其生命周期。
    :raises S3Error: 会话不存在或已失效时抛出 ``NoSuchUpload``。
    """
    upload = _require_active(state, upload_id)
    upload.parts[part_number] = MultipartPartState(
        etag=etag,
        size=buffer.size,
        storage_mode=buffer.storage_mode,
        sha256_hex=sha256_hex,
    )

    previous = state.parts.get((upload_id, part_number))
    if previous is not None and previous is not buffer:
        previous.close()
    state.parts[(upload_id, part_number)] = buffer


def complete(
    state: GatewayState,
    *,
    upload_id: str,
    parts: Sequence[tuple[int, str]],
) -> dict[str, Any]:
    """完成 Multipart 上传：拼接逻辑流、计算摘要并提交到百度。

    :param parts: 客户端声明的 ``(part_number, etag)`` 列表（顺序即拼接顺序）。
    :raises S3Error: 会话不存在或存在缺失分片时抛出。
    """
    if not parts:
        raise S3Error("InvalidRequest", "至少需要提供一个分片", status_code=400)

    upload = _require_active(state, upload_id)
    target = upload.target_path
    bucket = upload.bucket_name
    object_key = upload.object_key
    rows = upload.parts

    buffers: list[AdaptiveBuffer] = []
    etags: list[str] = []
    for number, _client_etag in parts:
        row = rows.get(number)
        buffer = state.parts.get((upload_id, number))
        if row is None or buffer is None:
            raise S3Error("InvalidPart", f"分片 {number} 不存在或已失效", status_code=400)
        buffers.append(buffer)
        etags.append(row.etag)

    stream = ConcatStream(buffers)
    try:
        ensure_parent_dir(state.baidu, target)
        state.baidu.execute(
            lambda client: client.upload.upload_stream(stream, target, stream.size, rtype=3)
        )
    finally:
        stream.close()
        state.drop_upload(upload_id)

    return {
        "etag": _composite_etag(etags),
        "location": f"/{bucket}/{object_key}",
        "size": sum(buffer.size for buffer in buffers),
    }


def abort(state: GatewayState, *, upload_id: str) -> None:
    """中止 Multipart 上传并清理分片缓冲与会话记录（幂等）。"""
    upload = state.drop_upload(upload_id)
    if upload is not None:
        upload.status = STATUS_ABORTED


def reap(state: GatewayState) -> int:
    """清理已过期的活跃会话，返回清理数量。"""
    now = utcnow()
    expired_ids = [
        upload_id
        for upload_id, upload in state.uploads.items()
        if upload.status == STATUS_ACTIVE
        and upload.expires_at is not None
        and upload.expires_at < now
    ]
    for upload_id in expired_ids:
        upload = state.drop_upload(upload_id)
        if upload is not None:
            upload.status = STATUS_EXPIRED
    return len(expired_ids)


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------
def _require_active(state: GatewayState, upload_id: str) -> MultipartUploadState:
    """读取处于活跃状态的会话。

    :raises S3Error: 会话不存在或已失效时抛出 ``NoSuchUpload``。
    """
    reap(state)
    upload = state.uploads.get(upload_id)
    if upload is None or upload.status != STATUS_ACTIVE:
        raise S3Error("NoSuchUpload", "Multipart 上传会话不存在或已失效", status_code=404)
    return cast(MultipartUploadState, upload)


def _composite_etag(etags: Sequence[str]) -> str:
    """按 S3 规则计算 Multipart 完成后的复合 ETag。"""
    digest = hashlib.md5()
    for etag in etags:
        try:
            digest.update(bytes.fromhex(etag))
        except ValueError:
            digest.update(etag.encode("utf-8"))
    return f"{digest.hexdigest()}-{len(etags)}"
