"""CLI 设备专用 S3 资源接口（S3 兼容网关设计 8.3.2）。

本地 S3 网关在运行期间实时调用本组接口获取 Bucket、S3 凭据与鉴权上下文，
不在本地缓存任何 S3 配置。所有接口都要求通过 ``X-API-Key`` 认证。

安全约定：

- ``secret_key`` 仅在 ``auth-context`` 接口按需返回，且绝不写入审计日志。
- 其余接口不返回任何明文凭证。
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import epoch_seconds
from bdm_web.cli_deps import CurrentCliDevice
from bdm_web.deps import CipherDep, DbSession, SettingsDep
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.middleware import client_ip
from bdm_web.models import S3Bucket, S3Credential
from bdm_web.responses import ok
from bdm_web.schemas import S3AuthContextRequest
from bdm_web.services import audit, credentials, s3

api = APIRouter(prefix="/api/v1/cli/s3", tags=["cli-s3"])


def _serialize_bucket(bucket: S3Bucket, app_name: str) -> dict:
    """序列化 Bucket（含百度根目录映射）。

    ``created_at`` 以 Unix 秒返回，供本地网关构造 ``ListBuckets`` 的
    ``CreationDate``（S3 要求非空 ISO 8601 时间）。
    """
    return {
        "name": bucket.name,
        "enabled": bucket.enabled,
        "note": bucket.note,
        "root_path": s3.bucket_root_path(app_name, bucket.name),
        "created_at": epoch_seconds(bucket.created_at),
    }


def _serialize_credential_summary(credential: S3Credential) -> dict:
    """序列化 S3 凭据摘要（不含任何 Secret）。"""
    return {
        "access_key": credential.access_key,
        "name": credential.name,
        "status": credential.status,
        "buckets": list(credential.buckets or []),
        "created_at": epoch_seconds(credential.created_at),
        "last_used_at": (
            epoch_seconds(credential.last_used_at) if credential.last_used_at else None
        ),
        "last_used_ip": credential.last_used_ip,
    }


@api.get("/resources", summary="读取 S3 可见资源")
def s3_resources(
    settings: SettingsDep, db: DbSession, _device: CurrentCliDevice
) -> object:
    """返回全部 Bucket 与 S3 凭据摘要。"""
    buckets = [_serialize_bucket(b, settings.baidu_app_name) for b in s3.list_buckets(db)]
    return ok(
        {
            "buckets": buckets,
            "credentials_summary": [
                _serialize_credential_summary(c) for c in s3.list_credentials(db)
            ],
        }
    )


@api.post("/auth-context", summary="按请求获取 S3 鉴权上下文")
def s3_auth_context(
    payload: S3AuthContextRequest,
    request: Request,
    settings: SettingsDep,
    cipher: CipherDep,
    db: DbSession,
    device: CurrentCliDevice,
) -> object:
    """返回指定 ``access_key`` 的 Secret Key、状态与 Bucket 权限。

    :raises BdmError: 凭据不存在/已吊销、Bucket 不存在/停用或越权时抛出。
    """
    ip = client_ip(request.scope)
    account = credentials.get_account(db)
    authorized_paths: list[str] = []
    if account is not None:
        authorized_paths = credentials.list_authorized_paths(db, account.id)
    credential = s3.get_credential_by_access_key(db, payload.access_key)
    if credential is None or not s3.credential_status_ok(credential):
        audit.record(
            db,
            event=AuditEvent.S3_AUTH_CONTEXT,
            actor_type=ActorType.DEVICE,
            actor_id=device.device_uid,
            result=AuditResult.FAILURE,
            message="S3 凭据无效或已吊销",
            error_code=str(int(ApiCode.UNAUTHENTICATED)),
            ip=ip,
            detail={"access_key": payload.access_key[:8], "bucket": payload.bucket},
        )
        db.commit()
        raise BdmError(ApiCode.UNAUTHENTICATED, "S3 凭据无效或已吊销")

    bucket_permissions = list(credential.buckets or [])
    bucket_root_path = ""
    if payload.bucket:
        bucket = s3.get_bucket(db, payload.bucket)
        if bucket is None or not bucket.enabled:
            db.commit()
            raise BdmError(ApiCode.NOT_FOUND, f"Bucket 不存在或已停用：{payload.bucket}")
        if not s3.credential_allows_bucket(credential, payload.bucket):
            db.commit()
            raise BdmError(ApiCode.FORBIDDEN, f"凭据无权访问 Bucket：{payload.bucket}")
        bucket_root_path = s3.bucket_root_path(settings.baidu_app_name, bucket.name)

    secret_key = s3.decrypt_secret_key(cipher, credential)
    s3.mark_credential_used(db, credential, ip=ip)
    audit.record(
        db,
        event=AuditEvent.S3_AUTH_CONTEXT,
        actor_type=ActorType.DEVICE,
        actor_id=device.device_uid,
        result=AuditResult.SUCCESS,
        message="S3 鉴权上下文请求",
        ip=ip,
        detail={
            "access_key": payload.access_key[:8],
            "bucket": payload.bucket,
            "method": payload.method,
        },
    )
    db.commit()
    return ok(
        {
            "secret_key": secret_key,
            "credential_status": credential.status,
            "bucket_permissions": bucket_permissions,
            "bucket_root_path": bucket_root_path,
            "authorized_paths": authorized_paths,
        }
    )
