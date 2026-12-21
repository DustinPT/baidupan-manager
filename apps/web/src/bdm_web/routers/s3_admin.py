"""S3 网关管理路由（S3 兼容网关设计 8.3.1）。

同时提供两类入口：

- 页面路由：供 Web 管理界面统一管理 Bucket 与 S3 凭据。
- JSON API：返回统一响应体，供程序化调用。

所有入口都要求管理员已登录；S3 凭据的明文 Secret Key 只在创建成功时返回一次。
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
from bdm_web.models import AdminUser, S3Bucket, S3Credential, WebSession
from bdm_web.responses import ok
from bdm_web.schemas import CreateS3BucketRequest, CreateS3CredentialRequest
from bdm_web.services import audit, s3
from bdm_web.templating import render

router = APIRouter(tags=["s3-pages"], include_in_schema=False)
api = APIRouter(prefix="/api/v1/admin/s3", tags=["s3"])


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


def _redirect(path: str, *, message: str = "", error: str = "") -> RedirectResponse:
    """携带提示信息重定向。"""
    params: dict[str, str] = {}
    if message:
        params["message"] = message
    if error:
        params["error"] = error
    target = path if not params else f"{path}?{urlencode(params)}"
    return RedirectResponse(target, status_code=303)


def _s3_context(
    db: DbSession,
    settings: Settings,
    admin: AdminUser,
    session: WebSession,
    *,
    bucket_page: int = 1,
    cred_page: int = 1,
    new_secret: str = "",
    new_access_key: str = "",
    message: str = "",
    error: str = "",
) -> dict:
    """构造 S3 管理页面上下文。"""
    bucket_list, bucket_pager = s3.list_buckets_page(db, page=bucket_page)
    credential_list, cred_pager = s3.list_credentials_page(db, page=cred_page)
    context: dict = {
        "current_admin": admin.username,
        "csrf_token": session.csrf_token,
        "active": "s3",
        "baidu_app_name": settings.baidu_app_name,
        "buckets": [
            {
                "id": bucket.id,
                "name": bucket.name,
                "enabled": bucket.enabled,
                "note": bucket.note,
                "root_path": s3.bucket_root_path(settings.baidu_app_name, bucket.name),
            }
            for bucket in bucket_list
        ],
        "credentials": [
            {
                "id": credential.id,
                "access_key": credential.access_key,
                "name": credential.name,
                "status": credential.status,
                "buckets": list(credential.buckets or []),
                "last_used_at": credential.last_used_at,
                "last_used_ip": credential.last_used_ip,
            }
            for credential in credential_list
        ],
        "bucket_pager": bucket_pager,
        "cred_pager": cred_pager,
        # 翻页链接保留另一分页控件当前所在页码
        "bucket_page_query": {"cred_page": cred_page} if cred_page > 1 else {},
        "cred_page_query": {"bucket_page": bucket_page} if bucket_page > 1 else {},
    }
    if new_secret:
        context["new_secret"] = new_secret
        context["new_access_key"] = new_access_key
    if message:
        context["message"] = message
    if error:
        context["error"] = error
    return context


# --------------------------------------------------------------------------
# 页面路由
# --------------------------------------------------------------------------
@router.get("/s3")
def s3_page(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    message: str = "",
    error: str = "",
    bucket_page: int = 1,
    cred_page: int = 1,
) -> object:
    """S3 网关管理页面。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved
    context = _s3_context(
        db,
        settings,
        admin,
        session,
        bucket_page=bucket_page,
        cred_page=cred_page,
        message=message,
        error=error,
    )
    return render(request, "s3.html", context)


@router.post("/s3/buckets/create")
async def create_bucket_submit(
    request: Request, db: DbSession, sessions: SessionsDep, settings: SettingsDep
) -> object:
    """创建 Bucket 表单处理。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(session, csrf_value if isinstance(csrf_value, str) else None):
        return _redirect("/s3", error="CSRF 校验失败，请刷新页面后重试")

    name = str(form.get("name", "")).strip()
    note = str(form.get("note", "")).strip()
    try:
        bucket = s3.create_bucket(db, name=name, note=note)
    except BdmError as exc:
        return _redirect("/s3", error=exc.message)
    audit.record(
        db,
        event=AuditEvent.S3_BUCKET_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建 S3 Bucket：{bucket.name}",
        ip=client_ip(request.scope),
        detail={"bucket": bucket.name},
    )
    db.commit()
    return _redirect("/s3", message=f"Bucket {bucket.name} 创建成功")


@router.post("/s3/buckets/{bucket_id}/toggle")
async def toggle_bucket_submit(
    request: Request, db: DbSession, sessions: SessionsDep, bucket_id: int
) -> object:
    """启用/停用 Bucket 表单处理。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(session, csrf_value if isinstance(csrf_value, str) else None):
        return _redirect("/s3", error="CSRF 校验失败，请刷新页面后重试")

    bucket = s3.get_bucket_by_id(db, bucket_id)
    if bucket is None:
        return _redirect("/s3", error="Bucket 不存在")
    s3.set_bucket_enabled(db, bucket, enabled=not bucket.enabled)
    audit.record(
        db,
        event=AuditEvent.S3_BUCKET_UPDATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"{'启用' if bucket.enabled else '停用'} S3 Bucket：{bucket.name}",
        ip=client_ip(request.scope),
        detail={"bucket": bucket.name, "enabled": bucket.enabled},
    )
    db.commit()
    state = "启用" if bucket.enabled else "停用"
    return _redirect("/s3", message=f"Bucket {bucket.name} 已{state}")


@router.post("/s3/credentials/create")
async def create_credential_submit(
    request: Request, db: DbSession, sessions: SessionsDep, settings: SettingsDep, cipher: CipherDep
) -> object:
    """创建 S3 凭据表单处理，页面内一次性展示明文 Secret Key。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(session, csrf_value if isinstance(csrf_value, str) else None):
        return _redirect("/s3", error="CSRF 校验失败，请刷新页面后重试")

    name = str(form.get("name", "")).strip()
    raw_buckets = str(form.get("buckets", "")).strip()
    buckets = [item.strip() for item in raw_buckets.split(",") if item.strip()]
    try:
        credential, access_key, secret_key = s3.generate_credential(
            db, cipher, name=name, buckets=buckets
        )
    except BdmError as exc:
        return _redirect("/s3", error=exc.message)
    audit.record(
        db,
        event=AuditEvent.S3_CREDENTIAL_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建 S3 凭据：{credential.name or access_key}",
        ip=client_ip(request.scope),
        detail={"access_key": access_key[:8], "buckets": buckets},
    )
    db.commit()
    return render(
        request,
        "s3.html",
        _s3_context(
            db,
            settings,
            admin,
            session,
            new_access_key=access_key,
            new_secret=secret_key,
            message="S3 凭据创建成功，请立即保存 Secret Key（仅显示一次）",
        ),
    )


@router.post("/s3/credentials/{credential_id}/revoke")
async def revoke_credential_submit(
    request: Request, db: DbSession, sessions: SessionsDep, credential_id: int
) -> object:
    """吊销 S3 凭据表单处理。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_value = form.get("csrf_token")
    if not sessions.verify_csrf(session, csrf_value if isinstance(csrf_value, str) else None):
        return _redirect("/s3", error="CSRF 校验失败，请刷新页面后重试")

    credential = s3.get_credential(db, credential_id)
    if credential is None:
        return _redirect("/s3", error="S3 凭据不存在")
    s3.revoke_credential(db, credential)
    audit.record(
        db,
        event=AuditEvent.S3_CREDENTIAL_REVOKE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"吊销 S3 凭据：{credential.name or credential.access_key}",
        ip=client_ip(request.scope),
        detail={"access_key": credential.access_key[:8]},
    )
    db.commit()
    return _redirect("/s3", message="S3 凭据已吊销，后续请求将立即失效")


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------
def _serialize_bucket(bucket: S3Bucket, app_name: str) -> dict:
    """序列化 Bucket。"""
    return {
        "id": bucket.id,
        "name": bucket.name,
        "enabled": bucket.enabled,
        "note": bucket.note,
        "root_path": s3.bucket_root_path(app_name, bucket.name),
        "created_at": epoch_seconds(bucket.created_at),
    }


def _serialize_credential(credential: S3Credential) -> dict:
    """序列化 S3 凭据（不含 Secret Key）。"""
    return {
        "id": credential.id,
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


@api.get("/buckets", summary="查询 S3 Bucket 列表")
def api_list_buckets(settings: SettingsDep, db: DbSession, _admin: CurrentAdmin) -> object:
    """返回全部 Bucket。"""
    return ok(
        {"buckets": [_serialize_bucket(b, settings.baidu_app_name) for b in s3.list_buckets(db)]}
    )


@api.post("/buckets", summary="创建 S3 Bucket")
def api_create_bucket(
    payload: CreateS3BucketRequest,
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """创建 Bucket。"""
    bucket = s3.create_bucket(db, name=payload.name, note=payload.note)
    audit.record(
        db,
        event=AuditEvent.S3_BUCKET_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建 S3 Bucket：{bucket.name}",
        ip=client_ip(request.scope),
        detail={"bucket": bucket.name},
    )
    db.commit()
    return ok({"bucket": _serialize_bucket(bucket, settings.baidu_app_name)})


@api.post("/buckets/{bucket_id}/toggle", summary="启用/停用 S3 Bucket")
def api_toggle_bucket(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
    bucket_id: int,
) -> object:
    """切换 Bucket 启用状态。"""
    bucket = s3.get_bucket_by_id(db, bucket_id)
    if bucket is None:
        raise BdmError(ApiCode.NOT_FOUND, "Bucket 不存在")
    s3.set_bucket_enabled(db, bucket, enabled=not bucket.enabled)
    audit.record(
        db,
        event=AuditEvent.S3_BUCKET_UPDATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"{'启用' if bucket.enabled else '停用'} S3 Bucket：{bucket.name}",
        ip=client_ip(request.scope),
        detail={"bucket": bucket.name, "enabled": bucket.enabled},
    )
    db.commit()
    return ok({"bucket": _serialize_bucket(bucket, settings.baidu_app_name)})


@api.get("/credentials", summary="查询 S3 凭据列表")
def api_list_credentials(db: DbSession, _admin: CurrentAdmin) -> object:
    """返回全部 S3 凭据摘要。"""
    return ok({"credentials": [_serialize_credential(c) for c in s3.list_credentials(db)]})


@api.post("/credentials", summary="创建 S3 凭据")
def api_create_credential(
    payload: CreateS3CredentialRequest,
    request: Request,
    cipher: CipherDep,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """创建 S3 凭据并返回一次性明文 Secret Key。"""
    credential, access_key, secret_key = s3.generate_credential(
        db, cipher, name=payload.name, buckets=payload.buckets
    )
    audit.record(
        db,
        event=AuditEvent.S3_CREDENTIAL_CREATE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"创建 S3 凭据：{credential.name or access_key}",
        ip=client_ip(request.scope),
        detail={"access_key": access_key[:8], "buckets": list(payload.buckets)},
    )
    db.commit()
    return ok(
        {
            "credential": _serialize_credential(credential),
            "access_key": access_key,
            "secret_key": secret_key,
        }
    )


@api.post("/credentials/{credential_id}/revoke", summary="吊销 S3 凭据")
def api_revoke_credential(
    request: Request,
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
    credential_id: int,
) -> object:
    """吊销 S3 凭据。"""
    credential = s3.get_credential(db, credential_id)
    if credential is None:
        raise BdmError(ApiCode.NOT_FOUND, "S3 凭据不存在")
    s3.revoke_credential(db, credential)
    audit.record(
        db,
        event=AuditEvent.S3_CREDENTIAL_REVOKE,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message=f"吊销 S3 凭据：{credential.name or credential.access_key}",
        ip=client_ip(request.scope),
        detail={"access_key": credential.access_key[:8]},
    )
    db.commit()
    return ok({"credential": _serialize_credential(credential)})
