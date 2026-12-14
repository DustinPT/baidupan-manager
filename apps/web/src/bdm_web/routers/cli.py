"""CLI 面向接口（需求 4.5、4.6）。

所有接口都要求通过 ``X-API-Key`` 认证，且设备处于有效状态。响应统一使用
统一响应体并禁止缓存；其中百度 Token 接口只返回 Access Token，绝不返回
Refresh Token，也不记录任何 Token 明文。
"""

from __future__ import annotations

from fastapi import APIRouter

from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import epoch_seconds, utcnow
from bdm_web.cli_deps import CurrentCliDevice
from bdm_web.deps import CipherDep, DbSession, SettingsDep
from bdm_web.enums import ActorType, AuditEvent, AuditResult, CredentialStatus
from bdm_web.responses import ok
from bdm_web.schemas import DeviceReportRequest
from bdm_web.services import audit, credentials, devices
from bdm_web.services.overview import credential_near_expiry
from bdm_web.services.token_service import TokenService

api = APIRouter(prefix="/api/v1/cli", tags=["cli"])


@api.get("/device", summary="查询当前 CLI 设备状态")
def cli_device_status(db: DbSession, device: CurrentCliDevice) -> object:
    """返回当前设备信息与基础授权元数据（不含任何凭证）。"""
    account = credentials.get_account(db)
    authorized = False
    baidu_name = ""
    uk = ""
    token_version = 0
    authorized_paths: list[str] = []
    if account is not None:
        baidu_name = account.baidu_name
        uk = account.uk
        paths = credentials.list_authorized_paths(db, account.id)
        authorized_paths = paths
        credential = credentials.get_credential(db, account.id)
        if credential is not None:
            authorized = bool(credential.access_token_enc)
            token_version = credential.token_version

    return ok(
        {
            "device": {
                "device_uid": device.device_uid,
                "name": device.name,
                "status": device.status,
                "client_version": device.client_version,
                "os_name": device.os_name,
                "os_arch": device.os_arch,
                "last_seen_at": (
                    epoch_seconds(device.last_seen_at) if device.last_seen_at else None
                ),
            },
            "account": {
                "authorized": authorized,
                "baidu_name": baidu_name,
                "uk": uk,
            },
            "authorized_paths": authorized_paths,
            "token_version": token_version,
        }
    )


@api.post("/device/report", summary="上报 CLI 设备环境信息")
def cli_device_report(
    payload: DeviceReportRequest, db: DbSession, device: CurrentCliDevice
) -> object:
    """记录 CLI 上报的客户端版本与操作系统信息。"""
    devices.update_device_env(
        db,
        device,
        client_version=payload.client_version,
        os_name=payload.os_name,
        os_arch=payload.os_arch,
    )
    db.commit()
    return ok({"reported": True})


@api.post("/baidu-token", summary="获取百度 Access Token")
def cli_baidu_token(
    settings: SettingsDep,
    cipher: CipherDep,
    db: DbSession,
    device: CurrentCliDevice,
) -> object:
    """向 CLI 分发当前有效的百度 Access Token。

    仅返回 Access Token 及其过期时间、全局版本号、授权范围与目录，不返回
    Refresh Token。设备被撤销后无法通过认证，因此不会再获得任何 Token。
    """
    account = credentials.get_account(db)
    if account is None:
        raise BdmError(ApiCode.TOKEN_UNAVAILABLE, "尚未绑定百度账号，请联系管理员完成授权")

    credential = credentials.get_credential(db, account.id)
    if credential is None or not credential.access_token_enc:
        raise BdmError(ApiCode.TOKEN_UNAVAILABLE, "当前无可用的百度 Access Token")

    # 进入续期窗口时触发一次刷新；刷新锁保证多个 CLI 同时请求只会刷新一次
    if credential.status == CredentialStatus.ACTIVE.value and credential_near_expiry(
        credential, settings.token_refresh_ahead
    ):
        db.commit()  # 释放读事务，避免与刷新写事务争抢 SQLite 写锁
        TokenService(settings, cipher).refresh_if_due()
        db.expire_all()
        credential = credentials.get_credential(db, account.id)
        if credential is None:
            raise BdmError(ApiCode.TOKEN_UNAVAILABLE, "当前无可用的百度 Access Token")

    if credential.status == CredentialStatus.REFRESH_REQUIRED.value:
        raise BdmError(ApiCode.CREDENTIAL_ERROR, "百度授权已失效，请联系管理员重新授权")
    if (
        credential.status != CredentialStatus.ACTIVE.value
        and credential.expires_at is not None
        and credential.expires_at <= utcnow()
    ):
        raise BdmError(ApiCode.TOKEN_UNAVAILABLE, "百度 Access Token 已过期且续期失败，请稍后重试")

    access_token = credentials.decrypt_access_token(cipher, credential)
    authorized_paths = credentials.list_authorized_paths(db, account.id)

    audit.record(
        db,
        event=AuditEvent.CLI_TOKEN_ISSUED,
        actor_type=ActorType.DEVICE,
        actor_id=device.device_uid,
        result=AuditResult.SUCCESS,
        message="CLI 获取百度 Access Token",
        detail={"token_version": credential.token_version, "device": device.name},
    )
    db.commit()

    return ok(
        {
            "access_token": access_token,
            "expires_at": (
                epoch_seconds(credential.expires_at) if credential.expires_at else None
            ),
            "token_version": credential.token_version,
            # 百度通常不回传 scope，此时回退到请求时的授权范围（需求 4.6）
            "scope": credential.scope or credential.requested_scope,
            "authorized_paths": authorized_paths,
            "account": {"uk": account.uk, "baidu_name": account.baidu_name},
        }
    )
