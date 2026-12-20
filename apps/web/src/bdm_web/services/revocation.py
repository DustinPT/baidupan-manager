"""设备撤销编排（需求 3.4.3、3.4.4）。

撤销流程严格遵循需求约定：

1. 立即将目标设备标记为撤销中，并即时失效其 API Key。
2. 触发一次全局百度 Token 轮换，用于让服务端后续下发新的 Token 版本。
3. 无论轮换是否成功，设备都保持已撤销状态；轮换失败时记录告警。

关键点：Step 1 的写事务先提交，确保被撤销设备在此后任何请求中都被立即拒绝；
之后再执行可能较慢的 Token 轮换，避免长时间持有数据库写锁。
"""

from __future__ import annotations

from dataclasses import dataclass

from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_web import db as db_module
from bdm_web.enums import ActorType, AuditEvent, AuditResult, DeviceStatus
from bdm_web.services import audit, devices
from bdm_web.services.token_service import TokenService


@dataclass(slots=True)
class RevokeOutcome:
    """一次设备撤销的结果。"""

    ok: bool
    rotation_ok: bool
    message: str


def revoke_device(
    device_id: int,
    *,
    settings: Settings,
    cipher: CredentialCipher,
    actor_id: str,
    ip: str = "",
) -> RevokeOutcome:
    """撤销指定设备并触发全局 Token 轮换。

    :raises BdmError: 设备不存在或已撤销时抛出。
    """
    with db_module.session_scope() as db:
        device = devices.get_device(db, device_id)
        if device is None:
            raise BdmError(ApiCode.NOT_FOUND, "设备不存在")
        if device.status == DeviceStatus.REVOKED.value:
            raise BdmError(ApiCode.CONFLICT, "设备已处于撤销状态")
        devices.begin_revoke(db, device)
        device_uid = device.device_uid
        device_name = device.name

    # API Key 已即时失效；以下轮换只影响后续下发，不会让百度侧旧 Token 立即失效
    rotation = TokenService(settings, cipher).rotate(reason="device_revoke")

    with db_module.session_scope() as db:
        device = devices.get_device(db, device_id)
        if device is not None:
            devices.finish_revoke(db, device)
        audit.record(
            db,
            event=AuditEvent.DEVICE_REVOKE,
            actor_type=ActorType.ADMIN,
            actor_id=actor_id,
            result=AuditResult.SUCCESS,
            message=f"撤销设备 {device_name}",
            ip=ip,
            detail={
                "device_uid": device_uid,
                "rotation_ok": rotation.ok,
                "rotation_status": rotation.status,
            },
        )

    if rotation.ok:
        message = (
            f"设备 {device_name} 已撤销，并已完成百度 Token 轮换。"
            "该设备已无法再获取新 Token，但百度侧旧 Access Token 不会因此立即失效；"
            "若怀疑旧 Access Token 泄露，请按百度官方建议"
            "前往百度网盘「设置 -> 帐号管理 -> 授权管理」解除当前应用授权，再重新授权。"
        )
    else:
        message = (
            f"设备 {device_name} 已撤销，但百度 Token 轮换未完成（{rotation.message}）。"
            "该设备已无法再获取新 Token，请关注告警并稍后重试轮换。"
            "这不会让百度侧旧 Access Token 立即失效。"
            "若怀疑旧 Access Token 泄露，请按百度官方建议前往百度网盘"
            "「设置 -> 帐号管理 -> 授权管理」解除当前应用授权，再重新授权。"
        )
    return RevokeOutcome(ok=True, rotation_ok=rotation.ok, message=message)


def revoke_all_devices(
    *,
    settings: Settings,
    cipher: CredentialCipher,
    actor_id: str,
    ip: str = "",
) -> RevokeOutcome:
    """撤销全部设备并触发一次全局 Token 轮换（需求 3.4.4）。"""
    with db_module.session_scope() as db:
        device_ids = devices.begin_revoke_all(db)

    if not device_ids:
        return RevokeOutcome(ok=True, rotation_ok=True, message="当前没有需要撤销的设备")

    rotation = TokenService(settings, cipher).rotate(reason="revoke_all")

    with db_module.session_scope() as db:
        devices.finish_revoke_all(db, device_ids)
        audit.record(
            db,
            event=AuditEvent.DEVICE_REVOKE_ALL,
            actor_type=ActorType.ADMIN,
            actor_id=actor_id,
            result=AuditResult.SUCCESS,
            message=f"撤销全部设备（共 {len(device_ids)} 台）",
            ip=ip,
            detail={
                "device_count": len(device_ids),
                "rotation_ok": rotation.ok,
                "rotation_status": rotation.status,
            },
        )

    if rotation.ok:
        message = (
            f"已撤销全部 {len(device_ids)} 台设备，并完成百度 Token 轮换。"
            "这些设备已无法再获取新 Token，但百度侧旧 Access Token 不会因此立即失效；"
            "若怀疑旧 Access Token 泄露，请按百度官方建议"
            "前往百度网盘「设置 -> 帐号管理 -> 授权管理」解除当前应用授权，再重新授权。"
        )
    else:
        message = (
            f"已撤销全部 {len(device_ids)} 台设备，但百度 Token 轮换未完成"
            f"（{rotation.message}），请关注告警并稍后重试轮换。"
            "这不会让百度侧旧 Access Token 立即失效。"
            "若怀疑旧 Access Token 泄露，请按百度官方建议前往百度网盘"
            "「设置 -> 帐号管理 -> 授权管理」解除当前应用授权，再重新授权。"
        )
    return RevokeOutcome(ok=True, rotation_ok=rotation.ok, message=message)
