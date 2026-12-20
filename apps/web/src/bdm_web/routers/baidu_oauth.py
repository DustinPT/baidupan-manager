"""百度 OAuth 授权路由（需求 3.2、13.2）。

同时提供两类入口：

- 页面路由：由「百度账号」页面的表单提交触发，完成后重定向回页面并携带提示。
- JSON API：返回统一响应体，供程序化调用；单个响应绝不包含任何完整凭证。

回调地址由 ``Settings.baidu_redirect_uri`` 决定，即
``/api/v1/admin/baidu-oauth/callback``。
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from bdm_baidu.client import BaiduPanClient
from bdm_baidu.oauth import BaiduOAuthClient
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
from bdm_web.models import AdminUser, BaiduOAuthSession, WebSession
from bdm_web.responses import ok
from bdm_web.services import audit, oauth_session, security_boundary
from bdm_web.services.baidu_app import build_oauth_client, oauth_configured
from bdm_web.services.credentials import get_account, unbind_account
from bdm_web.services.overview import build_overview
from bdm_web.services.token_service import TokenService
from bdm_web.templating import render
from bdm_web.websecurity import CSRF_FIELD

router = APIRouter(tags=["baidu-oauth"], include_in_schema=False)
api = APIRouter(prefix="/api/v1/admin/baidu", tags=["baidu-oauth"])

# 回调完成后重定向的目标页面
ACCOUNT_PAGE = "/account"


# --------------------------------------------------------------------------
# 页面路由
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


def _redirect(*, message: str = "", error: str = "") -> RedirectResponse:
    """重定向回百度账号页面并携带提示信息。"""
    params: dict[str, str] = {}
    if message:
        params["message"] = message
    if error:
        params["error"] = error
    target = ACCOUNT_PAGE if not params else f"{ACCOUNT_PAGE}?{urlencode(params)}"
    return RedirectResponse(target, status_code=303)


def _render_account(
    request: Request, db: DbSession, admin: AdminUser, session: WebSession, error: str
) -> object:
    """在账号页面就地渲染错误信息。"""
    return render(
        request,
        "account.html",
        {
            "current_admin": admin.username,
            "csrf_token": session.csrf_token,
            "active": "account",
            "overview": build_overview(db, has_admin=True),
            "security_boundary": security_boundary.get_state(db),
            "error": error,
        },
    )


def _begin_oauth(
    db: DbSession, admin: AdminUser, settings: Settings, ip: str
) -> BaiduOAuthSession:
    """创建一次性授权会话、写入审计记录并返回该会话。"""
    oauth = oauth_session.create_session(
        db,
        admin=admin,
        redirect_uri=settings.baidu_redirect_uri,
        ttl_seconds=settings.baidu_oauth_session_ttl,
    )
    audit.record(
        db,
        event=AuditEvent.BAIDU_OAUTH_START,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="发起百度目录授权",
        ip=ip,
    )
    db.commit()
    return oauth


@router.get("/baidu/oauth/start", include_in_schema=False)
def start_oauth(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    csrf_token: str = "",
) -> object:
    """发起百度目录授权：创建一次性授权会话并跳转百度授权页。

    采用「GET 链接 + 服务端 303 跳转」而非「表单 POST + 跳转」：Chrome/Safari
    会对表单提交后的跨域重定向继续执行 CSP ``form-action`` 校验，从而拦截跳转到
    百度授权域的行为。CSRF 防护改由一次性 ``csrf_token`` 查询参数承担，与表单
    提交等价，且该参数不会随跨域跳转外泄（``Referrer-Policy`` 为 ``same-origin``）。
    """
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    if not sessions.verify_csrf(session, csrf_token or None):
        return _render_account(request, db, admin, session, "CSRF 校验失败，请刷新页面后重试")

    if not oauth_configured(settings):
        return _render_account(
            request, db, admin, session, "尚未配置百度应用 App Key / Secret Key"
        )

    oauth = _begin_oauth(db, admin, settings, client_ip(request.scope))
    authorize_url = build_oauth_client(settings).build_authorize_url(oauth.state)
    return RedirectResponse(authorize_url, status_code=303)


@router.get("/api/v1/admin/baidu-oauth/callback", include_in_schema=False)
def oauth_callback(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    cipher: CipherDep,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
    errno: str = "",
    errmsg: str = "",
) -> object:
    """处理百度授权回调：校验 state、兑换 code 并保存凭证。

    回调由百度浏览器跳转触发，因此以 ``state`` 作为一次性凭证鉴别来源，
    不依赖管理员 Cookie（跨站跳转时 Cookie 可能缺失）。授权失败时，旧协议
    通过 ``error``/``error_description`` 回传，目录授权新协议通过 ``errno``/``errmsg`` 回传。
    """
    ip = client_ip(request.scope)

    try:
        oauth_row = oauth_session.consume_session(db, state)
    except BdmError as exc:
        audit.record(
            db,
            event=AuditEvent.BAIDU_OAUTH_FAILED,
            actor_type=ActorType.ADMIN,
            result=AuditResult.FAILURE,
            message=f"授权回调校验失败：{exc.message}",
            ip=ip,
        )
        db.commit()
        return _redirect(error=exc.message)

    if error or (errno and errno != "0"):
        detail = error_description or error or errmsg or errno
        message = f"百度授权被拒绝：{detail}"
        oauth_session.mark_failed(db, oauth_row, message)
        audit.record(
            db,
            event=AuditEvent.BAIDU_OAUTH_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=str(oauth_row.admin_id),
            result=AuditResult.FAILURE,
            message=message,
            ip=ip,
        )
        db.commit()
        return _redirect(error="百度授权被拒绝，请重新发起授权")

    if not code:
        message = "百度回调缺少授权码 code"
        oauth_session.mark_failed(db, oauth_row, message)
        audit.record(
            db,
            event=AuditEvent.BAIDU_OAUTH_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=str(oauth_row.admin_id),
            result=AuditResult.FAILURE,
            message=message,
            ip=ip,
        )
        db.commit()
        return _redirect(error="授权失败：未获得授权码，请重新发起授权")

    oauth_client: BaiduOAuthClient = build_oauth_client(settings)
    try:
        bundle = oauth_client.exchange_code(code)
    except BdmError as exc:
        oauth_session.mark_failed(db, oauth_row, exc.message)
        audit.record(
            db,
            event=AuditEvent.BAIDU_OAUTH_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=str(oauth_row.admin_id),
            result=AuditResult.FAILURE,
            error_code=str(int(exc.code)),
            message=f"百度 code 兑换失败：{exc.message}",
            ip=ip,
        )
        db.commit()
        return _redirect(error=f"授权失败：{exc.message}")
    finally:
        oauth_client.close()

    pan_client: BaiduPanClient = request.app.state.baidu_client_factory(bundle.access_token)
    try:
        info = pan_client.user.uinfo()
        outcome = oauth_session.persist_authorization(
            db, cipher, settings, bundle=bundle, info=info
        )
    except BdmError as exc:
        oauth_session.mark_failed(db, oauth_row, exc.message)
        audit.record(
            db,
            event=AuditEvent.BAIDU_OAUTH_FAILED,
            actor_type=ActorType.ADMIN,
            actor_id=str(oauth_row.admin_id),
            result=AuditResult.FAILURE,
            error_code=str(int(exc.code)),
            message=f"授权后同步账号信息失败：{exc.message}",
            ip=ip,
        )
        db.commit()
        return _redirect(error=f"授权失败：{exc.message}")
    finally:
        pan_client.close()

    oauth_session.mark_success(db, oauth_row, outcome.account_id)
    audit.record(
        db,
        event=AuditEvent.BAIDU_OAUTH_SUCCESS,
        actor_type=ActorType.ADMIN,
        actor_id=str(oauth_row.admin_id),
        result=AuditResult.SUCCESS,
        message="百度目录授权成功",
        ip=ip,
        detail={
            "uk": outcome.uk,
            "token_version": outcome.token_version,
            "authorized_path_count": len(outcome.authorized_paths),
        },
    )
    db.commit()
    return _redirect(message=f"百度账号授权成功：{outcome.baidu_name or outcome.uk}")


@router.post("/baidu/rotate", include_in_schema=False)
async def rotate_token(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
    settings: SettingsDep,
    cipher: CipherDep,
) -> object:
    """管理员主动触发一次全局 Token 轮换。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_token = form.get(CSRF_FIELD)
    if not sessions.verify_csrf(session, csrf_token if isinstance(csrf_token, str) else None):
        return _render_account(request, db, admin, session, "CSRF 校验失败，请刷新页面后重试")

    # 结束当前读事务，避免与后台刷新任务争抢 SQLite 写锁
    db.commit()
    outcome = TokenService(settings, cipher).rotate(reason="manual")
    if outcome.ok:
        return _redirect(
            message=(
                f"{outcome.message}。注意：这不会让百度侧旧 Access Token 立即失效。"
                "旧 Token 会在到期、百度网盘解除授权或重新授权一次后失效。"
                "若为泄露处置，请前往百度网盘「设置 -> 帐号管理 -> 授权管理」"
                "解除当前应用授权，再回到本系统重新授权。"
            )
        )
    return _redirect(error=f"Token 轮换失败：{outcome.message}")


@router.post("/baidu/unbind", include_in_schema=False)
async def unbind(
    request: Request,
    db: DbSession,
    sessions: SessionsDep,
) -> object:
    """解除本地百度账号绑定（不撤销百度侧授权）。"""
    resolved = _page_session(request, db, sessions)
    if resolved is None:
        return RedirectResponse("/login", status_code=303)
    admin, session = resolved

    form = await request.form()
    csrf_token = form.get(CSRF_FIELD)
    if not sessions.verify_csrf(session, csrf_token if isinstance(csrf_token, str) else None):
        return _render_account(request, db, admin, session, "CSRF 校验失败，请刷新页面后重试")

    account = get_account(db)
    if account is None:
        return _redirect(error="当前没有已绑定的百度账号")

    unbind_account(db, account)
    audit.record(
        db,
        event=AuditEvent.BAIDU_UNBIND,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="解除本地百度账号绑定",
        ip=client_ip(request.scope),
    )
    db.commit()
    return _redirect(message="已解除本地百度账号绑定，百度侧授权未撤销")


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------
@api.post("/oauth/start", summary="发起百度目录授权")
def api_start_oauth(
    request: Request,
    db: DbSession,
    settings: SettingsDep,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """创建授权会话并返回百度授权链接。"""
    if not oauth_configured(settings):
        raise BdmError(ApiCode.INTERNAL_ERROR, "尚未配置百度应用 App Key / Secret Key")

    oauth = _begin_oauth(db, admin, settings, client_ip(request.scope))
    return ok(
        {
            "authorize_url": build_oauth_client(settings).build_authorize_url(oauth.state),
            "state": oauth.state,
            "expires_at": epoch_seconds(oauth.expires_at),
        }
    )


@api.get("/status", summary="查询百度账号授权状态")
def api_baidu_status(db: DbSession, _admin: CurrentAdmin) -> object:
    """返回百度账号与凭证的脱敏状态。"""
    overview = build_overview(db, has_admin=True)
    boundary = security_boundary.get_state(db)
    return ok(
        {
            "authorized": overview.authorized,
            "baidu_name": overview.baidu_name,
            "uk": overview.uk,
            "credential_status": overview.credential_status,
            "scope": overview.scope,
            "requested_scope": overview.requested_scope,
            "authorized_paths": overview.authorized_paths,
            "token_version": overview.token_version,
            "expires_at": (
                epoch_seconds(overview.expires_at) if overview.expires_at else None
            ),
            "remaining_seconds": overview.remaining_seconds,
            "last_refreshed_at": (
                epoch_seconds(overview.last_refreshed_at)
                if overview.last_refreshed_at
                else None
            ),
            "last_refresh_error": overview.last_refresh_error,
            "rotation_status": overview.rotation_status,
            "security_boundary": {
                "status": boundary.status,
                "confirmed": boundary.confirmed,
                "notice": boundary.notice,
            },
        }
    )


@api.post("/rotate", summary="主动轮换百度 Token")
def api_rotate_token(
    settings: SettingsDep,
    cipher: CipherDep,
    _admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """主动触发一次全局 Token 轮换。"""
    outcome = TokenService(settings, cipher).rotate(reason="manual_api")
    return ok(
        {
            "status": outcome.status,
            "message": outcome.message,
            "token_version": outcome.token_version,
        }
    )


@api.post("/unbind", summary="解除本地百度账号绑定")
def api_unbind(
    db: DbSession,
    admin: CurrentAdmin,
    _csrf: CsrfProtected,
) -> object:
    """解除本地账号绑定。"""
    account = get_account(db)
    if account is None:
        raise BdmError(ApiCode.NOT_FOUND, "当前没有已绑定的百度账号")

    unbind_account(db, account)
    audit.record(
        db,
        event=AuditEvent.BAIDU_UNBIND,
        actor_type=ActorType.ADMIN,
        actor_id=admin.username,
        result=AuditResult.SUCCESS,
        message="解除本地百度账号绑定",
    )
    db.commit()
    return ok({"unbound": True})
