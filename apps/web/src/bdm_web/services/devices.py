"""CLI 设备与 API Key 管理服务（需求 3.4、4.2、4.3）。

设计要点：

- 每台设备对应一个"当前有效"的 API Key；创建或轮换时生成新的高强度随机
  Key，服务端只保存哈希与末尾摘要，明文仅在生成时返回一次。
- 认证时优先按哈希命中定位设备，并用常量时间比较二次校验，避免时序侧信道。
- 设备一旦进入撤销流程或已撤销，其 API Key 立即失效，且不再允许获取 Token。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session as OrmSession

from bdm_core.errors import ApiCode, BdmError
from bdm_core.security import generate_api_key, generate_token, hash_api_key, verify_api_key
from bdm_core.timeutil import seconds_from_now, utcnow
from bdm_web.enums import ApiKeyStatus, DeviceStatus
from bdm_web.models import CliApiKey, CliDevice
from bdm_web.pagination import DEFAULT_PAGE_SIZE, Page, paginate

# 设备唯一 ID 前缀，便于识别
DEVICE_UID_PREFIX = "dev_"
# 一天对应的秒数
_SECONDS_PER_DAY = 86400


@dataclass(slots=True)
class IssuedKey:
    """一次 API Key 生成结果。明文仅在生成时可得。"""

    plain: str
    digest: str
    expires_at: datetime | None = None


@dataclass(slots=True)
class DeviceAuth:
    """一次 CLI 设备认证结果。"""

    device: CliDevice
    api_key: CliApiKey


def generate_device_uid() -> str:
    """生成设备唯一 ID。"""
    return DEVICE_UID_PREFIX + generate_token(16)


def list_devices(db: OrmSession) -> list[CliDevice]:
    """返回全部设备，按创建时间倒序。"""
    return list(db.scalars(select(CliDevice).order_by(CliDevice.created_at.desc())))


def list_devices_page(
    db: OrmSession, *, page: int = 1, page_size: int = DEFAULT_PAGE_SIZE
) -> tuple[list[CliDevice], Page]:
    """分页返回设备列表，按创建时间倒序。"""
    stmt = select(CliDevice).order_by(CliDevice.created_at.desc(), CliDevice.id.desc())
    return paginate(db, stmt, page=page, page_size=page_size)


def get_device(db: OrmSession, device_id: int) -> CliDevice | None:
    """按主键获取设备。"""
    return db.get(CliDevice, device_id)


def current_api_key(db: OrmSession, device_id: int) -> CliApiKey | None:
    """返回设备当前有效的 API Key（若存在）。"""
    return db.scalar(
        select(CliApiKey)
        .where(
            CliApiKey.device_id == device_id,
            CliApiKey.status == ApiKeyStatus.ACTIVE.value,
        )
        .order_by(CliApiKey.id.desc())
    )


def list_api_keys(db: OrmSession, device_id: int) -> list[CliApiKey]:
    """返回设备的历史 API Key 记录（含已轮换与已撤销）。"""
    return list(
        db.scalars(
            select(CliApiKey)
            .where(CliApiKey.device_id == device_id)
            .order_by(CliApiKey.id.desc())
        )
    )


def _issue_key(
    db: OrmSession, device_id: int, *, expires_in_days: int | None
) -> IssuedKey:
    """生成并落地一个新的 API Key（不废弃旧 Key）。"""
    plain, key_hash, digest = generate_api_key()
    expires_at = (
        seconds_from_now(expires_in_days * _SECONDS_PER_DAY)
        if expires_in_days
        else None
    )
    key = CliApiKey(
        device_id=device_id,
        key_hash=key_hash,
        key_digest=digest,
        status=ApiKeyStatus.ACTIVE.value,
        expires_at=expires_at,
    )
    db.add(key)
    db.flush()
    return IssuedKey(plain=plain, digest=digest, expires_at=expires_at)


def create_device(
    db: OrmSession,
    *,
    name: str,
    note: str = "",
    expires_in_days: int | None = None,
) -> tuple[CliDevice, IssuedKey]:
    """创建设备并签发首个 API Key。"""
    device = CliDevice(
        device_uid=generate_device_uid(),
        name=name.strip(),
        note=note.strip(),
    )
    db.add(device)
    db.flush()
    return device, _issue_key(db, device.id, expires_in_days=expires_in_days)


def rename_device(db: OrmSession, device: CliDevice, *, name: str, note: str) -> None:
    """修改设备名称与备注。"""
    device.name = name.strip()
    device.note = note.strip()
    device.updated_at = utcnow()
    db.flush()


def rotate_api_key(
    db: OrmSession, device: CliDevice, *, expires_in_days: int | None = None
) -> IssuedKey:
    """轮换设备 API Key：废弃当前有效 Key 并签发新 Key。

    :raises BdmError: 设备已撤销时拒绝轮换。
    """
    if device.status == DeviceStatus.REVOKED.value:
        raise BdmError(ApiCode.CONFLICT, "已撤销的设备不能轮换 API Key")

    now = utcnow()
    db.execute(
        update(CliApiKey)
        .where(
            CliApiKey.device_id == device.id,
            CliApiKey.status == ApiKeyStatus.ACTIVE.value,
        )
        .values(status=ApiKeyStatus.ROTATED.value, rotated_at=now)
    )
    db.flush()
    return _issue_key(db, device.id, expires_in_days=expires_in_days)


def revoke_device_keys(db: OrmSession, device_id: int) -> int:
    """立即失效设备的全部有效 API Key，返回受影响行数。"""
    now = utcnow()
    result = db.execute(
        update(CliApiKey)
        .where(
            CliApiKey.device_id == device_id,
            CliApiKey.status == ApiKeyStatus.ACTIVE.value,
        )
        .values(status=ApiKeyStatus.REVOKED.value, revoked_at=now)
    )
    db.flush()
    return int(getattr(result, "rowcount", 0) or 0)


def begin_revoke(db: OrmSession, device: CliDevice) -> None:
    """将设备标记为撤销中并立即失效其 API Key（需求 3.4.3 步骤 1、2）。"""
    device.status = DeviceStatus.REVOKING.value
    device.updated_at = utcnow()
    revoke_device_keys(db, device.id)


def finish_revoke(db: OrmSession, device: CliDevice) -> None:
    """完成设备撤销：标记为已撤销（需求 3.4.3 步骤 8）。"""
    device.status = DeviceStatus.REVOKED.value
    device.updated_at = utcnow()
    db.flush()


def begin_revoke_all(db: OrmSession) -> list[int]:
    """一键撤销：将所有未撤销设备置为撤销中并失效其 API Key。"""
    now = utcnow()
    device_ids = list(
        db.scalars(
            select(CliDevice.id).where(CliDevice.status != DeviceStatus.REVOKED.value)
        )
    )
    if not device_ids:
        return []
    db.execute(
        update(CliDevice)
        .where(CliDevice.id.in_(device_ids))
        .values(status=DeviceStatus.REVOKING.value, updated_at=now)
    )
    db.execute(
        update(CliApiKey)
        .where(
            CliApiKey.device_id.in_(device_ids),
            CliApiKey.status == ApiKeyStatus.ACTIVE.value,
        )
        .values(status=ApiKeyStatus.REVOKED.value, revoked_at=now)
    )
    db.flush()
    return device_ids


def finish_revoke_all(db: OrmSession, device_ids: list[int]) -> None:
    """一键撤销收尾：将所有撤销中设备标记为已撤销。"""
    if not device_ids:
        return
    db.execute(
        update(CliDevice)
        .where(CliDevice.id.in_(device_ids))
        .values(status=DeviceStatus.REVOKED.value, updated_at=utcnow())
    )
    db.flush()


def authenticate_api_key(db: OrmSession, plain: str) -> DeviceAuth:
    """校验 API Key 并返回设备上下文。

    :raises BdmError: Key 缺失、无效、过期、已失效或设备不可用时抛出。
    """
    if not plain:
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "缺少 API Key")

    key = db.scalar(select(CliApiKey).where(CliApiKey.key_hash == hash_api_key(plain)))
    # 二次常量时间比较，避免哈希命中判断带来的时序差异
    if key is None or not verify_api_key(plain, key.key_hash):
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "API Key 无效")
    if key.status != ApiKeyStatus.ACTIVE.value:
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "API Key 已失效")
    if key.expires_at is not None and key.expires_at <= utcnow():
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "API Key 已过期")

    device = db.get(CliDevice, key.device_id)
    if device is None:
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "设备不存在")
    if device.status != DeviceStatus.ACTIVE.value:
        raise BdmError(ApiCode.DEVICE_UNAUTHORIZED, "设备已被撤销或停用")
    return DeviceAuth(device=device, api_key=key)


def touch_device(db: OrmSession, auth: DeviceAuth, *, ip: str = "") -> None:
    """记录设备与 API Key 的最近访问时间与来源 IP（需求 4.3.2）。"""
    now = utcnow()
    auth.api_key.last_used_at = now
    auth.api_key.last_used_ip = ip
    auth.device.last_seen_at = now
    auth.device.last_seen_ip = ip
    db.flush()


def update_device_env(
    db: OrmSession,
    device: CliDevice,
    *,
    client_version: str = "",
    os_name: str = "",
    os_arch: str = "",
) -> None:
    """更新 CLI 上报的客户端环境信息（需求 3.4.1）。"""
    if client_version:
        device.client_version = client_version
    if os_name:
        device.os_name = os_name
    if os_arch:
        device.os_arch = os_arch
    device.updated_at = utcnow()
    db.flush()
