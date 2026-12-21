"""CLI 设备与 API Key 管理路由（需求 3.4、4.2）。

同时提供两类入口：

- 页面路由：供 Web 管理界面使用，创建/轮换后在同一页面展示一次性明文 Key。
- JSON API：返回统一响应体，供程序化调用；明文 Key 同样只在创建/轮换时返回。
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from bdm_core.config import Settings
from bdm_core.errors import ApiCode, BdmError
from bdm_core.timeutil import epoch_seconds
from bdm_web.deps import (
    CipherDep,
    CsrfProtected,
    CurrentAdmin,
    DbSession,
    SessionsDep,
    SettingsDep,
    resolve_session,
)
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.middleware import client_ip
from bdm_web.models import AdminUser, CliDevice, WebSession
from bdm_web.responses import ok
from bdm_web.schemas import CreateDeviceRequest, RenameDeviceRequest
from bdm_web.services import audit, devices, revocation
from bdm_web.templating import render

router = APIRouter(tags=["devices-pages"], include_in_schema=False)
api = APIRouter(prefix="/api/v1/admin/devices", tags=["devices"])


# --------------------------------------------------------------------------
# 页面辅助
# --------------------------------------------------------------------------
def _page_session(
    request: Request, db: DbSession, sessions: SessionsDep
) -> tuple[AdminUser, WebSession] | None:
    """解析当前登录管理员，未登录返回 None。"""
    session = resolve_session(request, db, sessions)
    if session is None:
        return None
    admin = db.get(AdminUser, session.admin_id)
    if admin is None:
        return None
    return admin, session


def _redirect(
    path: str, *, message: str = "", warning: str = "", error: str = ""
) -> RedirectResponse:
    """携带提示信息重定向（正确 URL 编码中文与空格）。"""
    params: dict[str, str] = {}
    if message:
        params["message"] = message
    if warning:
        params["warning"] = warning
    if error:
        params["error"] = error
    target = path if not params else f"{path}?{urlencode(params)}"
    return RedirectResponse(target, status_code=303)


def _base_context(admin: AdminUser, session: WebSession) -> dict:
    """构造设备页面通用上下文。"""
    return {
        "current_admin": admin.username,
        "csrf_token": session.csrf_token,
        "active": "devices",
    }


def _devices_context(
    db: DbSession,
    settings: Settings,
    admin: AdminUser,
    session: WebSession,
    *,
    page: int = 1,
    new_api_key: str = "",
    message: str = "",
    error: str = "",
) -> dict:
    """构造设备列表页面上下文。"""
    context = _base_context(admin, session)
    device_list, pager = devices.list_devices_page(db, page=page)
    context["devices"] = device_list
    context["pager"] = pager
    context["pager_query"] = {}
    context["server_url"] = settings.public_base_url
    if new_api_key:
        context["new_api_key"] = new_api_key
    if message:
        context["message"] = message
    if error:
        context["error"] = error
    return context


# --------------------------------------------------------------------------
# 页面路由
# --------------------------------------------------------------------------
@router.get("/devices")
def devices_page(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    message: str = "",
    warning: str = "",
    error: str = "",
    page: int = 1,
) -> object:
    """CLI 设备管理页面。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved
    context = _devices_context(
        db, settings, admin, session, page=page, message=message, error=error
    )
    if warning:
        context["warning"] = warning
    return render(request, "devices.html", context)


@router.post("/devices/create")
async def create_device_submit(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
) -> object:
    """创建设备并签发 API Key，页面内一次性展示明文。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(
        session, csrf_value if isinstance(csrf_value, str) else None
    ):
        return render(
            request,
            "devices.html",
            _devices_context(db, settings, admin, session, error="CSRF 校验失败，请刷新页面后重试"),
        )

    name = str(form.get("name", "")).strip()
    note = str(form.get("note", "")).strip()
    raw_days = str(form.get("expires_in_days", "")).strip()
    if not name:
        return render(
            request,
            "devices.html",
            _devices_context(db, settings, admin, session, error="设备名称不能为空"),
        )
    expires_in_days = int(raw_days) if raw_days.isdigit() and int(raw_days) > 0 else None

    device, issued = devices.create_device(
        db, name=name, note=note, expires_in_days=expires_in_days
    )
    audit.record(
        db,
        event=AuditEvent.DEVICE_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建设备 {device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return render(
        request,
        "devices.html",
        _devices_context(
            db,
            settings,
            admin,
            session,
            new_api_key=issued.plain,
            message=f"设备 {device.name} 创建成功，请立即保存 API Key",
        ),
    )


@router.get("/devices/{device_id}")
def device_detail_page(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    device_id: int,
    message: str = "",
    error: str = "",
) -> object:
    """设备详情页面。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    device = devices.get_device(db, device_id)
    if device is None:
        return RedirectResponse("/devices", status_code=303)

    context = _base_context(admin, session)
    context["device"] = device
    context["api_keys"] = devices.list_api_keys(db, device.id)
    if message:
        context["message"] = message
    if error:
        context["error"] = error
    return render(request, "device_detail.html", context)


@router.post("/devices/{device_id}/rotate")
async def rotate_device_key_submit(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    device_id: int,
) -> object:
    """轮换设备 API Key，页面内一次性展示明文。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(
        session, csrf_value if isinstance(csrf_value, str) else None
    ):
        return render(
            request,
            "devices.html",
            _devices_context(db, settings, admin, session, error="CSRF 校验失败，请刷新页面后重试"),
        )

    device = devices.get_device(db, device_id)
    if device is None:
        return render(
            request,
            "devices.html",
            _devices_context(db, settings, admin, session, error="设备不存在"),
        )
    try:
        issued = devices.rotate_api_key(db, device)
    except BdmError as exc:
        return render(
            request,
            "devices.html",
            _devices_context(db, settings, admin, session, error=exc.message),
        )

    audit.record(
        db,
        event=AuditEvent.DEVICE_KEY_ROTATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"轮换设备 API Key：{device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return render(
        request,
        "devices.html",
        _devices_context(
            db,
            settings,
            admin,
            session,
            new_api_key=issued.plain,
            message=f"设备 {device.name} 的 API Key 已轮换，请立即保存新 Key",
        ),
    )


@router.post("/devices/{device_id}/rename")
async def rename_device_submit(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    device_id: int,
) -> object:
    """修改设备名称与备注。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(
        session, csrf_value if isinstance(csrf_value, str) else None
    ):
        return _redirect(
            f"/devices/{device_id}", error="CSRF 校验失败，请刷新页面后重试"
        )

    device = devices.get_device(db, device_id)
    if device is None:
        return RedirectResponse("/devices", status_code=303)

    name = str(form.get("name", "")).strip()
    note = str(form.get("note", "")).strip()
    if not name:
        return _redirect(f"/devices/{device_id}", error="设备名称不能为空")

    devices.rename_device(db, device, name=name, note=note)
    audit.record(
        db,
        event=AuditEvent.DEVICE_RENAME,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"修改设备信息：{device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return _redirect(f"/devices/{device_id}", message="设备信息已更新")


@router.post("/devices/{device_id}/revoke")
async def revoke_device_submit(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    cipher: CipherDep,
    device_id: int,
) -> object:
    """撤销指定设备并触发全局 Token 轮换。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(
        session, csrf_value if isinstance(csrf_value, str) else None
    ):
        return _redirect("/devices", error="CSRF 校验失败，请刷新页面后重试")

    # 会话解析会写入 last_seen_at；先提交以释放 SQLite 写锁，
    # 避免与撤销流程的独立写事务冲突（database is locked）
    db.commit()

    try:
        outcome = revocation.revoke_device(
            device_id,
            settings=settings,
            cipher=cipher,
            actor_id=admin.username,
            ip=client_ip(request.scope),
        )
    except BdmError as exc:
        return _redirect("/devices", error=exc.message)

    if outcome.rotation_ok:
        return _redirect("/devices", message=outcome.message)
    return _redirect("/devices", warning=outcome.message)


@router.post("/devices/revoke-all")
async def revoke_all_devices_submit(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    cipher: CipherDep,
) -> object:
    """一键撤销全部设备并触发一次全局 Token 轮换。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(
        session, csrf_value if isinstance(csrf_value, str) else None
    ):
        return _redirect("/devices", error="CSRF 校验失败，请刷新页面后重试")

    # 释放会话解析产生的写锁，避免与撤销流程的独立写事务冲突
    db.commit()
    outcome = revocation.revoke_all_devices(
        settings=settings,
        cipher=cipher,
        actor_id=admin.username,
        ip=client_ip(request.scope),
    )
    if outcome.rotation_ok:
        return _redirect("/devices", message=outcome.message)
    return _redirect("/devices", warning=outcome.message)


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------
def _serialize_device(device: CliDevice) -> dict:
    """序列化设备为不含任何凭证的字典。"""
    return {
        "id": device.id,
        "device_uid": device.device_uid,
        "name": device.name,
        "note": device.note,
        "status": device.status,
        "client_version": device.client_version,
        "os_name": device.os_name,
        "os_arch": device.os_arch,
        "last_seen_at": epoch_seconds(device.last_seen_at) if device.last_seen_at else None,
        "last_seen_ip": device.last_seen_ip,
        "created_at": epoch_seconds(device.created_at),
    }


def _serialize_key(key) -> dict:
    """序列化 API Key 记录（仅含摘要，不含明文或哈希）。"""
    return {
        "key_digest": key.key_digest,
        "status": key.status,
        "created_at": epoch_seconds(key.created_at),
        "expires_at": epoch_seconds(key.expires_at) if key.expires_at else None,
        "rotated_at": epoch_seconds(key.rotated_at) if key.rotated_at else None,
        "revoked_at": epoch_seconds(key.revoked_at) if key.revoked_at else None,
        "last_used_at": epoch_seconds(key.last_used_at) if key.last_used_at else None,
        "last_used_ip": key.last_used_ip,
    }


@api.get("", summary="查询设备列表")
def api_list_devices(db: DbSession, _admin: CurrentAdmin) -> object:
    """返回全部设备。"""
    return ok({"devices": [_serialize_device(d) for d in devices.list_devices(db)]})


@api.post("", summary="创建设备")
def api_create_device(
    payload: CreateDeviceRequest,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """创建设备并返回一次性明文 API Key。"""
    device, issued = devices.create_device(
        db,
        name=payload.name,
        note=payload.note,
        expires_in_days=payload.expires_in_days,
    )
    audit.record(
        db,
        event=AuditEvent.DEVICE_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建设备 {device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return ok(
        {
            "device": _serialize_device(device),
            "api_key": issued.plain,
            "api_key_digest": issued.digest,
            "expires_at": epoch_seconds(issued.expires_at) if issued.expires_at else None,
        }
    )


@api.get("/{device_id}", summary="查询设备详情")
def api_device_detail(db: DbSession, _admin: CurrentAdmin, device_id: int) -> object:
    """返回设备详情与历史 API Key 摘要。"""
    device = devices.get_device(db, device_id)
    if device is None:
        raise BdmError(ApiCode.NOT_FOUND, "设备不存在")
    return ok(
        {
            "device": _serialize_device(device),
            "api_keys": [_serialize_key(key) for key in devices.list_api_keys(db, device.id)],
        }
    )


@api.post("/{device_id}/rename", summary="修改设备名称")
def api_rename_device(
    payload: RenameDeviceRequest,
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
    device_id: int,
) -> object:
    """修改设备名称与备注。"""
    device = devices.get_device(db, device_id)
    if device is None:
        raise BdmError(ApiCode.NOT_FOUND, "设备不存在")
    devices.rename_device(db, device, name=payload.name, note=payload.note)
    audit.record(
        db,
        event=AuditEvent.DEVICE_RENAME,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"修改设备信息：{device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return ok({"device": _serialize_device(device)})


@api.post("/{device_id}/rotate", summary="轮换设备 API Key")
def api_rotate_device_key(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
    device_id: int,
) -> object:
    """轮换设备 API Key 并返回新的一次性明文 Key。"""
    device = devices.get_device(db, device_id)
    if device is None:
        raise BdmError(ApiCode.NOT_FOUND, "设备不存在")
    issued = devices.rotate_api_key(db, device)
    audit.record(
        db,
        event=AuditEvent.DEVICE_KEY_ROTATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"轮换设备 API Key：{device.name}",
        ip=client_ip(request.scope),
        detail={"device_uid": device.device_uid},
    )
    db.commit()
    return ok(
        {
            "device_uid": device.device_uid,
            "api_key": issued.plain,
            "api_key_digest": issued.digest,
            "expires_at": epoch_seconds(issued.expires_at) if issued.expires_at else None,
        }
    )


@api.post("/{device_id}/revoke", summary="撤销设备")
def api_revoke_device(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    cipher: CipherDep,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
    device_id: int,
) -> object:
    """撤销设备并触发全局 Token 轮换。"""
    # 释放会话解析产生的写锁，避免与撤销流程的独立写事务冲突
    db.commit()
    outcome = revocation.revoke_device(
        device_id,
        settings=settings,
        cipher=cipher,
        actor_id=admin.username,
        ip=client_ip(request.scope),
    )
    return ok(
        {
            "revoked": True,
            "rotation_ok": outcome.rotation_ok,
            "message": outcome.message,
        }
    )


@api.post("/revoke-all", summary="撤销全部设备")
def api_revoke_all_devices(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    cipher: CipherDep,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """一键撤销全部设备并触发一次全局 Token 轮换。"""
    # 释放会话解析产生的写锁，避免与撤销流程的独立写事务冲突
    db.commit()
    outcome = revocation.revoke_all_devices(
        settings=settings,
        cipher=cipher,
        actor_id=admin.username,
        ip=client_ip(request.scope),
    )
    return ok(
        {
            "revoked": True,
            "rotation_ok": outcome.rotation_ok,
            "message": outcome.message,
        }
    )
