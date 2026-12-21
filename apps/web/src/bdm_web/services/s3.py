"""S3 网关控制面服务（S3 兼容网关设计 8.3）。

控制面统一管理 S3 Bucket 与访问凭据：

- Bucket 固定映射到 ``/apps/<百度网盘 App Name>/oss/buckets/<bucket name>``，
  因此只需保存 Bucket 名与启用状态。
- S3 凭据保存 Access Key 与加密后的 Secret Key；SigV4 需要原始 Secret Key，
  故此处保存密文而非哈希，明文仅在创建时返回一次。
- 本地网关按请求实时调用 :mod:`bdm_web.routers.cli_s3` 获取这些数据，
  因此本模块不做任何本地缓存。
"""

from __future__ import annotations

import re
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import utcnow
from bdm_web.enums import S3CredentialStatus
from bdm_web.models import S3Bucket, S3Credential
from bdm_web.pagination import DEFAULT_PAGE_SIZE, Page, paginate

# Bucket 名规则：小写字母、数字、连字符与点，3–63 字符，首尾为字母或数字。
# 该名称会作为百度目录名使用，因此额外禁止以点开头/结尾，避免生成隐藏目录。
_BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
# Access Key 前缀，便于识别
ACCESS_KEY_PREFIX = "BDM"


def bucket_root_path(app_name: str, bucket_name: str) -> str:
    """返回 Bucket 对应的百度根目录。

    :param app_name: 百度网盘 App Name（由 ``BDM_BAIDU_APP_NAME`` 配置，必填）。
    :param bucket_name: Bucket 名。
    """
    return f"/apps/{app_name.strip('/')}/oss/buckets/{bucket_name}"


def validate_bucket_name(name: str) -> str:
    """校验并规范化 Bucket 名。

    :raises BdmError: 名称不符合 S3 规则时抛出。
    """
    value = (name or "").strip()
    if not _BUCKET_PATTERN.match(value):
        raise BdmError(
            ApiCode.PARAMETER_ERROR,
            "Bucket 名需为 3–63 位小写字母、数字、连字符或点，且首尾为字母或数字",
        )
    return value


def validate_credential_name(name: str) -> str:
    """校验并规范化 S3 凭据名称。"""
    value = (name or "").strip()
    if not value:
        raise BdmError(ApiCode.PARAMETER_ERROR, "凭据名称不能为空")
    if len(value) > 128:
        raise BdmError(ApiCode.PARAMETER_ERROR, "凭据名称长度不能超过 128 个字符")
    return value


# --------------------------------------------------------------------------
# Bucket
# --------------------------------------------------------------------------
def list_buckets(db: OrmSession, *, only_enabled: bool = False) -> list[S3Bucket]:
    """返回全部 Bucket（按名称排序），可选只返回已启用项。"""
    query = select(S3Bucket).order_by(S3Bucket.name)
    if only_enabled:
        query = query.where(S3Bucket.enabled.is_(True))
    return list(db.scalars(query))


def list_buckets_page(
    db: OrmSession,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    only_enabled: bool = False,
) -> tuple[list[S3Bucket], Page]:
    """分页返回 Bucket 列表（按名称排序），可选只返回已启用项。"""
    stmt = select(S3Bucket).order_by(S3Bucket.name)
    if only_enabled:
        stmt = stmt.where(S3Bucket.enabled.is_(True))
    return paginate(db, stmt, page=page, page_size=page_size)


def get_bucket(db: OrmSession, name: str) -> S3Bucket | None:
    """按名称获取 Bucket。"""
    return db.scalar(select(S3Bucket).where(S3Bucket.name == name))


def get_bucket_by_id(db: OrmSession, bucket_id: int) -> S3Bucket | None:
    """按主键获取 Bucket。"""
    return db.get(S3Bucket, bucket_id)


def create_bucket(db: OrmSession, *, name: str, note: str = "") -> S3Bucket:
    """创建 Bucket。

    :raises BdmError: 名称非法或已存在时抛出。
    """
    value = validate_bucket_name(name)
    if get_bucket(db, value) is not None:
        raise BdmError(ApiCode.CONFLICT, f"Bucket 已存在：{value}")
    bucket = S3Bucket(name=value, note=note.strip(), enabled=True)
    db.add(bucket)
    db.flush()
    return bucket


def set_bucket_enabled(db: OrmSession, bucket: S3Bucket, *, enabled: bool) -> None:
    """启用或停用 Bucket。"""
    bucket.enabled = enabled
    bucket.updated_at = utcnow()
    db.flush()


def delete_bucket(db: OrmSession, bucket: S3Bucket) -> None:
    """删除 Bucket 记录（不影响百度目录中的既有对象）。"""
    db.delete(bucket)
    db.flush()


# --------------------------------------------------------------------------
# S3 凭据
# --------------------------------------------------------------------------
def _generate_access_key() -> str:
    """生成 S3 Access Key（大写字母数字，便于识别）。"""
    return f"{ACCESS_KEY_PREFIX}{secrets.token_hex(8).upper()}"


def _generate_secret_key() -> str:
    """生成 S3 Secret Key。"""
    return secrets.token_urlsafe(32)


def generate_credential(
    db: OrmSession,
    cipher: CredentialCipher,
    *,
    name: str,
    buckets: list[str] | None = None,
) -> tuple[S3Credential, str, str]:
    """创建一组 S3 凭据。

    :param buckets: 允许访问的 Bucket 名列表；为空表示可访问全部已启用 Bucket。
    :return: ``(凭据, access_key, 明文 secret_key)``，明文只在创建时返回一次。
    """
    credential_name = validate_credential_name(name)
    access_key = _generate_access_key()
    while db.scalar(select(S3Credential.id).where(S3Credential.access_key == access_key)):
        access_key = _generate_access_key()
    secret_key = _generate_secret_key()
    credential = S3Credential(
        access_key=access_key,
        secret_key_enc=cipher.encrypt(secret_key),
        name=credential_name,
        status=S3CredentialStatus.ACTIVE.value,
        buckets=list(dict.fromkeys(str(b) for b in (buckets or []))),
    )
    db.add(credential)
    db.flush()
    return credential, access_key, secret_key


def list_credentials(db: OrmSession) -> list[S3Credential]:
    """返回全部 S3 凭据（按创建时间倒序）。"""
    return list(db.scalars(select(S3Credential).order_by(S3Credential.id.desc())))


def list_credentials_page(
    db: OrmSession, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> tuple[list[S3Credential], Page]:
    """分页返回 S3 凭据（按创建时间倒序）。"""
    stmt = select(S3Credential).order_by(S3Credential.id.desc())
    return paginate(db, stmt, page=page, page_size=page_size)


def get_credential_by_access_key(db: OrmSession, access_key: str) -> S3Credential | None:
    """按 Access Key 获取凭据。"""
    return db.scalar(select(S3Credential).where(S3Credential.access_key == access_key))


def get_credential(db: OrmSession, credential_id: int) -> S3Credential | None:
    """按主键获取凭据。"""
    return db.get(S3Credential, credential_id)


def decrypt_secret_key(cipher: CredentialCipher, credential: S3Credential) -> str:
    """解密 Secret Key（仅供 SigV4 验签使用，禁止写入日志）。"""
    if not credential.secret_key_enc:
        raise BdmError(ApiCode.CREDENTIAL_ERROR, "S3 凭据缺少 Secret Key")
    return cipher.decrypt(credential.secret_key_enc)


def credential_status_ok(credential: S3Credential) -> bool:
    """判断凭据是否处于可用状态。"""
    return credential.status == S3CredentialStatus.ACTIVE.value


def credential_allows_bucket(credential: S3Credential, bucket_name: str) -> bool:
    """判断凭据是否有权访问指定 Bucket（空列表表示全部允许）。"""
    allowed = credential.buckets or []
    return not allowed or bucket_name in allowed


def mark_credential_used(db: OrmSession, credential: S3Credential, *, ip: str = "") -> None:
    """记录凭据最近使用时间与来源 IP。"""
    credential.last_used_at = utcnow()
    credential.last_used_ip = ip
    db.flush()


def revoke_credential(db: OrmSession, credential: S3Credential) -> None:
    """吊销 S3 凭据，后续请求立即失效。"""
    credential.status = S3CredentialStatus.REVOKED.value
    credential.revoked_at = utcnow()
    credential.updated_at = utcnow()
    db.flush()
