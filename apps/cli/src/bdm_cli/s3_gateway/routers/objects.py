"""对象级接口（S3 兼容网关设计 10.3 – 10.7、12）。

覆盖：

- ``ListObjectsV2``：``GET /{bucket}``
- ``DeleteObjects``：``POST /{bucket}?delete``
- ``HeadObject``：``HEAD /{bucket}/{key}``
- ``GetObject``：``GET /{bucket}/{key}``（支持 ``Range``）
- ``PutObject``：``PUT /{bucket}/{key}``
- ``UploadPart``：``PUT /{bucket}/{key}?partNumber=&uploadId=``（Multipart，见设计 12.3）
- ``DeleteObject``：``DELETE /{bucket}/{key}``
- ``AbortMultipartUpload``：``DELETE /{bucket}/{key}?uploadId=``（见设计 12.5）

``PutObject`` 与 ``UploadPart`` 共用 ``PUT`` 方法、``DeleteObject`` 与
``AbortMultipartUpload`` 共用 ``DELETE`` 方法，因此按查询参数分派到对应服务。
"""

from __future__ import annotations

from email.utils import formatdate

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response, StreamingResponse

from bdm_cli.s3_gateway.auth import authenticate
from bdm_cli.s3_gateway.deps import get_state, read_body_into
from bdm_cli.s3_gateway.errors import S3Error
from bdm_cli.s3_gateway.services import multipart_service, object_service
from bdm_cli.s3_gateway.services.xml_response import (
    delete_objects_xml,
    list_objects_xml,
    parse_delete_request,
    xml_response,
)

api = APIRouter()

# 流式转发下载响应体的分块大小（1 MB）
STREAM_CHUNK_SIZE = 1024 * 1024


@api.get("/{bucket}", summary="ListObjectsV2")
@api.get("/{bucket}/", summary="ListObjectsV2")
def list_objects_v2(request: Request, bucket: str) -> Response:
    """列出 Bucket 下的对象，支持前缀、分隔符与分页。"""
    state = get_state(request)
    auth = authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    query = request.query_params
    prefix = query.get("prefix", "")
    delimiter = query.get("delimiter", "")
    max_keys = _int_param(query.get("max-keys"), object_service.DEFAULT_MAX_KEYS)
    result = object_service.list_objects(
        state,
        root_path=auth.root_path,
        prefix=prefix,
        delimiter=delimiter,
        max_keys=max_keys,
        continuation_token=query.get("continuation-token", ""),
        start_after=query.get("start-after", ""),
    )
    body = list_objects_xml(
        bucket=bucket,
        prefix=prefix,
        delimiter=delimiter,
        max_keys=max_keys,
        contents=result["contents"],
        common_prefixes=result["common_prefixes"],
        is_truncated=result["is_truncated"],
        next_token=result["next_token"],
    )
    return xml_response(body)


@api.post("/{bucket}", summary="DeleteObjects")
@api.post("/{bucket}/", summary="DeleteObjects")
async def delete_objects(request: Request, bucket: str) -> Response:
    """批量删除对象，仅支持 ``?delete`` 语义。"""
    if "delete" not in request.query_params:
        raise S3Error("MethodNotAllowed", "不支持的 Bucket 级 POST 操作", status_code=405)
    state = get_state(request)
    auth = await run_in_threadpool(
        authenticate, request, control=state.control, bucket=bucket, baidu=state.baidu
    )
    body = await request.body()
    keys, quiet = parse_delete_request(body)
    result = await run_in_threadpool(
        object_service.delete_objects,
        state,
        root_path=auth.root_path,
        keys=keys,
    )
    return xml_response(
        delete_objects_xml(
            deleted=result["deleted"],
            errors=result["errors"],
            quiet=quiet,
        )
    )


@api.head("/{bucket}/{key:path}", summary="HeadObject")
def head_object(request: Request, bucket: str, key: str) -> Response:
    """返回对象元信息，响应体为空。"""
    state = get_state(request)
    auth = authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    meta = object_service.head_object(state, root_path=auth.root_path, key=key)
    headers = {
        "Content-Length": str(meta["size"]),
        "Content-Type": meta["content_type"],
        "Accept-Ranges": "bytes",
    }
    if meta["etag"]:
        headers["ETag"] = f'"{meta["etag"]}"'
    if meta["mtime"]:
        headers["Last-Modified"] = formatdate(int(meta["mtime"]), usegmt=True)
    return Response(status_code=200, headers=headers)


@api.get("/{bucket}/{key:path}", summary="GetObject")
def get_object(request: Request, bucket: str, key: str) -> Response:
    """流式返回对象内容，支持 ``Range`` 分段读取。"""
    state = get_state(request)
    auth = authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    info = object_service.get_object_info(state, root_path=auth.root_path, key=key)
    meta = object_service.head_object(state, root_path=auth.root_path, key=key)
    byte_range = object_service.parse_range(request.headers.get("range", ""), info.size)
    if byte_range is None:
        offset, length, status_code = 0, info.size, 200
    else:
        offset, length = byte_range
        status_code = 206

    headers = {
        "Content-Length": str(length),
        "Content-Type": "application/octet-stream",
        "Accept-Ranges": "bytes",
    }
    if info.md5:
        headers["ETag"] = f'"{info.md5}"'
    if meta["mtime"]:
        headers["Last-Modified"] = formatdate(int(meta["mtime"]), usegmt=True)
    if status_code == 206:
        headers["Content-Range"] = f"bytes {offset}-{offset + length - 1}/{info.size}"
    body = object_service.stream_object(
        state, info, offset=offset, length=length, chunk_size=STREAM_CHUNK_SIZE
    )
    return StreamingResponse(body, status_code=status_code, headers=headers)


@api.put("/{bucket}/{key:path}", summary="PutObject / UploadPart")
async def put_object(request: Request, bucket: str, key: str) -> Response:
    """写入对象；携带 ``partNumber`` 与 ``uploadId`` 时按 Multipart 分片处理。"""
    state = get_state(request)
    auth = await run_in_threadpool(
        authenticate, request, control=state.control, bucket=bucket, baidu=state.baidu
    )
    upload_id = request.query_params.get("uploadId", "")
    part_number = request.query_params.get("partNumber", "")

    buffer = object_service.new_buffer(state)
    handed_off = False
    try:
        md5, sha256 = await read_body_into(request, buffer)
        if upload_id and part_number:
            await run_in_threadpool(
                multipart_service.store_part,
                state,
                upload_id=upload_id,
                part_number=int(part_number),
                buffer=buffer,
                etag=md5,
                sha256_hex=sha256,
            )
            handed_off = True
            return Response(status_code=200, headers={"ETag": f'"{md5}"'})
        result = await run_in_threadpool(
            object_service.put_object,
            state,
            root_path=auth.root_path,
            key=key,
            buffer=buffer,
            size=buffer.size,
            etag=md5,
        )
        return Response(status_code=200, headers={"ETag": f'"{result["etag"]}"'})
    finally:
        if not handed_off:
            buffer.close()


@api.delete("/{bucket}/{key:path}", summary="DeleteObject / AbortMultipartUpload")
def delete_object(request: Request, bucket: str, key: str) -> Response:
    """删除对象；携带 ``uploadId`` 时按中止 Multipart 会话处理。"""
    state = get_state(request)
    auth = authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    upload_id = request.query_params.get("uploadId", "")
    if upload_id:
        multipart_service.abort(state, upload_id=upload_id)
        return Response(status_code=204)
    object_service.delete_object(state, root_path=auth.root_path, key=key)
    return Response(status_code=204)


def _int_param(value: str | None, default: int) -> int:
    """解析整型查询参数，非法时回退默认值。"""
    try:
        return int(value) if value is not None else default
    except ValueError:
        return default
