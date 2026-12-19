"""Bucket 级接口（S3 兼容网关设计 10.1、10.2）。

- ``ListBuckets``：实时读取控制面已启用的 Bucket，并按凭据权限过滤。
- ``HeadBucket``：校验 Bucket 存在且当前凭据有权访问。
- ``CreateBucket``：幂等确认 Bucket 可用，兼容上传前会「准备」Bucket 的客户端。

所有接口在进入业务逻辑前都先完成 SigV4 验签与 Bucket 权限校验。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.responses import Response

from bdm_cli.s3_gateway.auth import authenticate
from bdm_cli.s3_gateway.deps import get_state
from bdm_cli.s3_gateway.services import bucket_service
from bdm_cli.s3_gateway.services.xml_response import list_buckets_xml, xml_response

api = APIRouter()


@api.get("/", summary="ListBuckets")
def list_buckets(request: Request) -> Response:
    """列出当前凭据可见的全部已启用 Bucket。"""
    state = get_state(request)
    auth = authenticate(request, control=state.control, baidu=state.baidu)
    buckets = bucket_service.visible_buckets(state.control)
    if auth.bucket_permissions:
        buckets = [item for item in buckets if item.get("name") in auth.bucket_permissions]
    body = list_buckets_xml(buckets, owner_id=auth.access_key, owner_name=auth.access_key)
    return xml_response(body)


@api.head("/{bucket}", summary="HeadBucket")
def head_bucket(request: Request, bucket: str) -> Response:
    """校验 Bucket 存在且当前凭据有权访问。

    ``authenticate`` 在 Bucket 不存在、已停用或越权时直接抛出对应 S3 错误。
    """
    state = get_state(request)
    authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    return Response(status_code=200)


@api.put("/{bucket}", summary="CreateBucket")
def create_bucket(request: Request, bucket: str) -> Response:
    """幂等地确认目标 Bucket 可用。

    网关不创建 Bucket：Bucket 由 ``bdm-web`` 统一管理。部分客户端（如 rclone）
    在上传前会先调用 ``CreateBucket`` 以「准备」目标 Bucket，此处对已存在且当前
    凭据有权访问的 Bucket 幂等返回 ``200``，使这类客户端无需关闭 Bucket 检查即可
    工作。Bucket 不存在或无权限时，``authenticate`` 会抛出对应 S3 错误。
    """
    state = get_state(request)
    authenticate(request, control=state.control, bucket=bucket, baidu=state.baidu)
    return Response(status_code=200)
