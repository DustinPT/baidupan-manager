"""Multipart 上传接口（S3 兼容网关设计 10.8、12）。

``POST /{bucket}/{key}`` 同时承载两个操作，按查询参数区分：

- 带 ``uploads``：``CreateMultipartUpload``，创建上传会话并返回 ``upload_id``；
- 带 ``uploadId``：``CompleteMultipartUpload``，解析请求体中的分片清单后完成上传。

``UploadPart``（``PUT``）与 ``AbortMultipartUpload``（``DELETE``）因与对象写入、
删除共用方法与路径，由 :mod:`bdm_cli.s3_gateway.routers.objects` 按参数分派，
最终仍调用本模块对应的 :mod:`multipart_service`。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from bdm_cli.s3_gateway.auth import authenticate
from bdm_cli.s3_gateway.deps import get_state
from bdm_cli.s3_gateway.services import multipart_service
from bdm_cli.s3_gateway.services.xml_response import (
    complete_multipart_xml,
    initiate_multipart_xml,
    parse_complete_request,
    xml_response,
)

api = APIRouter()


@api.post("/{bucket}/{key:path}", summary="CreateMultipartUpload / CompleteMultipartUpload")
async def multipart(request: Request, bucket: str, key: str) -> Response:
    """创建或完成 Multipart 上传会话。"""
    state = get_state(request)
    auth = await run_in_threadpool(
        authenticate, request, control=state.control, bucket=bucket, baidu=state.baidu
    )
    upload_id = request.query_params.get("uploadId", "")

    if upload_id:
        body = await request.body()
        result = await run_in_threadpool(
            multipart_service.complete,
            state,
            upload_id=upload_id,
            parts=parse_complete_request(body),
        )
        return xml_response(
            complete_multipart_xml(
                bucket, key, etag=result["etag"], location=result["location"]
            )
        )

    new_upload_id = await run_in_threadpool(
        multipart_service.create,
        state,
        bucket=bucket,
        key=key,
        root_path=auth.root_path,
    )
    return xml_response(initiate_multipart_xml(bucket, key, new_upload_id))
