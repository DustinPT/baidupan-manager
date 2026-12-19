"""S3 外部鉴权：AWS Signature V4（S3 兼容网关设计 8.1、9.3）。

网关只做「按请求验签」：先从 Authorization 头解析出 ``access_key``，再实时向
``bdm-web`` 获取该凭据的 ``secret_key`` 与 Bucket 权限，最后在本地重算
Signature V4 并做常量时间比较。

支持：
- Header 鉴权（``Authorization: AWS4-HMAC-SHA256 Credential=...``）
- ``UNSIGNED-PAYLOAD`` 与直接携带 ``x-amz-content-sha256`` 的常规上传

不支持（首版设计明确排除）：Presigned URL、chunked SigV4 流式负载。
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, quote

from starlette.requests import Request

from bdm_cli.baidu_guard import PathAuthorizer
from bdm_cli.s3_gateway.control_plane import ControlPlaneProvider
from bdm_cli.s3_gateway.errors import S3Error
from bdm_core.errors import BdmError
from bdm_core.security import constant_time_compare

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
# SigV4 要求使用这些仅需保留的未编码字符
URI_SAFE = "-_.~"

# 缺少 Authorization 头
ERR_NO_AUTH = "缺少 Authorization 请求头"
# 需要客户端关闭分块校验和上传
STREAMING_PREFIX = "STREAMING-"


@dataclass(slots=True)
class _Credential:
    """从 Authorization 头解析出的签名信息。"""

    access_key: str
    date: str
    region: str
    service: str
    signed_headers: list[str]
    signature: str


@dataclass(slots=True)
class S3Auth:
    """一次 S3 请求的鉴权结果。

    :param access_key: 请求使用的 S3 Access Key。
    :param bucket: 请求目标 Bucket，空表示 Bucket 级或服务级操作。
    :param root_path: Bucket 对应的百度根目录。
    :param bucket_permissions: 该凭据被允许访问的 Bucket 列表（空表示全部）。
    """

    access_key: str
    bucket: str = ""
    root_path: str = ""
    bucket_permissions: list[str] = field(default_factory=list)
    authorized_paths: list[str] = field(default_factory=list)


def authenticate(
    request: Request,
    *,
    control: ControlPlaneProvider,
    bucket: str = "",
    baidu: Any | None = None,
) -> S3Auth:
    """校验请求签名并返回鉴权上下文。

    :raises S3Error: 缺少签名头、凭据无效、Bucket 不可用或签名不匹配时抛出。
    """
    header = request.headers.get("authorization", "")
    if not header.startswith(ALGORITHM):
        raise S3Error("AccessDenied", ERR_NO_AUTH, status_code=403, resource=request.url.path)

    credential = _parse_authorization(header)

    payload_hash = request.headers.get("x-amz-content-sha256") or UNSIGNED_PAYLOAD
    if payload_hash.startswith(STREAMING_PREFIX):
        raise S3Error(
            "NotImplemented",
            "网关首版不支持分块流式上传负载，请关闭客户端分块校验和后再试",
            status_code=501,
            resource=request.url.path,
        )

    context = control.auth_context(
        access_key=credential.access_key,
        bucket=bucket,
        method=request.method,
        canonical_uri=_canonical_uri(request),
    )
    secret_key = str(context.get("secret_key") or "")
    if not secret_key:
        raise S3Error(
            "InvalidAccessKeyId", "S3 凭据不可用", status_code=403, resource=request.url.path
        )

    expected = _sign(request, credential, secret_key, payload_hash)
    if not constant_time_compare(expected, credential.signature):
        raise S3Error(
            "SignatureDoesNotMatch",
            "请求签名与服务端计算结果不一致",
            status_code=403,
            resource=request.url.path,
        )

    permissions = context.get("bucket_permissions")
    allowed = (
        [str(item) for item in permissions] if isinstance(permissions, list) else []
    )
    authorized_paths = context.get("authorized_paths")
    current_paths = (
        [str(item) for item in authorized_paths]
        if isinstance(authorized_paths, list)
        else []
    )
    if bucket:
        try:
            PathAuthorizer(current_paths).ensure_path(
                str(context.get("bucket_root_path") or ""),
                action="访问 Bucket 根目录",
            )
        except BdmError as exc:
            raise S3Error(
                "AccessDenied",
                exc.message,
                status_code=403,
                resource=request.url.path,
            ) from exc
    if baidu is not None and hasattr(baidu, "set_authorized_paths"):
        baidu.set_authorized_paths(current_paths, persist=False)
    return S3Auth(
        access_key=credential.access_key,
        bucket=bucket,
        root_path=str(context.get("bucket_root_path") or ""),
        bucket_permissions=allowed,
        authorized_paths=current_paths,
    )


# --------------------------------------------------------------------------
# SigV4 计算
# --------------------------------------------------------------------------
def _parse_authorization(header: str) -> _Credential:
    """解析 ``Authorization`` 头。

    :raises S3Error: 头部结构不符合 SigV4 规范时抛出。
    """
    body = header[len(ALGORITHM) :].strip()
    fields: dict[str, str] = {}
    for segment in body.split(","):
        name, _, value = segment.strip().partition("=")
        if name:
            fields[name] = value

    scope = fields.get("Credential", "")
    parts = scope.split("/")
    if len(parts) != 5 or not fields.get("Signature") or not fields.get("SignedHeaders"):
        raise S3Error("AuthorizationHeaderMalformed", "Authorization 头格式不正确", status_code=400)

    return _Credential(
        access_key=parts[0],
        date=parts[1],
        region=parts[2],
        service=parts[3],
        signed_headers=[item for item in fields["SignedHeaders"].split(";") if item],
        signature=fields["Signature"],
    )


def _sign(request: Request, credential: _Credential, secret_key: str, payload_hash: str) -> str:
    """按 SigV4 计算请求签名。"""
    amz_date = request.headers.get("x-amz-date") or request.headers.get("date", "")
    scope = f"{credential.date}/{credential.region}/{credential.service}/aws4_request"
    canonical_request = "\n".join(
        [
            request.method,
            _canonical_uri(request),
            _canonical_query(request),
            _canonical_headers(request, credential.signed_headers),
            ";".join(credential.signed_headers),
            payload_hash,
        ]
    )
    string_to_sign = "\n".join(
        [ALGORITHM, amz_date, scope, hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()]
    )
    signing_key = _signing_key(secret_key, credential.date, credential.region, credential.service)
    return hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def _signing_key(secret_key: str, date: str, region: str, service: str) -> bytes:
    """按 SigV4 派生签名密钥。"""
    key_date = _hmac(f"AWS4{secret_key}".encode(), date)
    key_region = _hmac(key_date, region)
    key_service = _hmac(key_region, service)
    return _hmac(key_service, "aws4_request")


def _hmac(key: bytes, message: str) -> bytes:
    """对消息做 HMAC-SHA256。"""
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _canonical_uri(request: Request) -> str:
    """返回规范化请求路径（使用客户端实际发送的百分号编码形式）。"""
    raw = request.scope.get("raw_path")
    if isinstance(raw, bytes) and raw:
        return raw.decode("latin-1")
    path = request.url.path
    return path or "/"


def _canonical_query(request: Request) -> str:
    """返回规范化查询串：参数按名称与值排序后重新编码。"""
    raw = request.scope.get("query_string")
    query = raw.decode("latin-1") if isinstance(raw, bytes) else ""
    if not query:
        return ""
    pairs = [
        (quote(key, safe=URI_SAFE), quote(value, safe=URI_SAFE))
        for key, value in parse_qsl(query, keep_blank_values=True)
    ]
    pairs.sort()
    return "&".join(f"{key}={value}" for key, value in pairs)


def _canonical_headers(request: Request, signed_headers: list[str]) -> str:
    """按签名头列表构造规范化请求头，末尾保留换行。"""
    lines = [f"{name}:{_trim(request.headers.get(name, ''))}" for name in signed_headers]
    return "\n".join(lines) + "\n"


def _trim(value: str) -> str:
    """折叠连续空白并去除首尾空白（SigV4 规范化要求）。"""
    return " ".join(value.split())
