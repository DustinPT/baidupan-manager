"""FastAPI 应用工厂（需求 3、9、11.1）。

负责装配中间件、路由、异常处理器与生命周期钩子。Web 服务只处理控制面请求，
不代理任何网盘文件数据流。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bdm_core.config import Settings, get_settings
from bdm_core.crypto import CredentialCipher
from bdm_core.errors import ApiCode, BdmError
from bdm_core.logging import configure_logging
from bdm_web import db as db_module
from bdm_web.bootstrap import bootstrap
from bdm_web.keys import resolve_encryption_key, resolve_secret_key
from bdm_web.middleware import (
    HttpsEnforcementMiddleware,
    RequestIDMiddleware,
    SecurityHeadersMiddleware,
)
from bdm_web.ratelimit import SlidingWindowLimiter
from bdm_web.responses import fail, fail_from_error
from bdm_web.routers import register_routers
from bdm_web.services.baidu_app import build_pan_client
from bdm_web.services.scheduler import create_token_scheduler
from bdm_web.templating import STATIC_DIR
from bdm_web.version import __version__
from bdm_web.websecurity import SessionManager

logger = logging.getLogger(__name__)


class CacheControlledStaticFiles(StaticFiles):
    """为静态资源设置显式缓存策略。

    带版本参数的资源可长期缓存；不带版本参数的资源要求每次重新校验，
    避免浏览器长期持有旧的 app.css / app.js。
    """

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code not in {200, 304}:
            return response
        query_string = scope.get("query_string", b"").decode("utf-8")
        params = parse_qs(query_string, keep_blank_values=True)
        if params.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, no-cache"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：初始化数据层、建表并启停后台调度。"""
    settings: Settings = app.state.settings
    settings.ensure_data_dir()
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    configure_logging(to_file=str(settings.log_dir / "web.log"))

    db_module.init_engine(settings)
    bootstrap(settings)

    scheduler = getattr(app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.start()
        logger.info("已启动百度 Token 续期调度")

    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown()
        db_module.dispose_engine()


def create_app(settings: Settings | None = None) -> FastAPI:
    """创建并返回 FastAPI 应用实例。"""
    settings = settings or get_settings()
    settings.validate_for_production()
    settings.ensure_data_dir()

    secret_key = resolve_secret_key(settings)
    app = FastAPI(
        title="百度网盘个人管理服务",
        version=__version__,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.secret_key = secret_key
    app.state.cipher = CredentialCipher(resolve_encryption_key(settings))
    app.state.sessions = SessionManager(settings, secret_key)
    app.state.login_limiter = SlidingWindowLimiter(
        settings.login_max_attempts, settings.login_window_seconds
    )
    app.state.apikey_limiter = SlidingWindowLimiter(
        settings.apikey_max_attempts, settings.apikey_window_seconds
    )
    app.state.scheduler = (
        create_token_scheduler(settings, app.state.cipher)
        if settings.token_scheduler_enabled
        else None
    )
    app.state.baidu_client_factory = build_pan_client

    app.add_middleware(SecurityHeadersMiddleware, enable_hsts=settings.is_production)
    app.add_middleware(RequestIDMiddleware)
    if settings.is_production:
        # 生产环境强制全站 HTTPS；置于最外层，明文请求在进入业务前即被重定向。
        app.add_middleware(
            HttpsEnforcementMiddleware,
            trusted_proxy_ips=settings.trusted_proxy_ip_set,
        )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_host_list)

    app.mount(
        "/static",
        CacheControlledStaticFiles(directory=str(STATIC_DIR)),
        name="static",
    )

    register_routers(app)
    _install_exception_handlers(app)
    return app


def _install_exception_handlers(app: FastAPI) -> None:
    """注册统一异常处理器，保证错误响应结构与业务码一致。"""

    @app.exception_handler(BdmError)
    async def _handle_bdm_error(_request: Request, exc: BdmError):
        return fail_from_error(exc)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation(_request: Request, exc: RequestValidationError):
        messages = [
            f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg', '')}"
            for err in exc.errors()
        ]
        return fail(ApiCode.PARAMETER_ERROR, "请求参数不合法", data={"errors": messages})

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http(_request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return fail(ApiCode.NOT_FOUND, "资源不存在", http_status=404)
        if exc.status_code == 405:
            return fail(ApiCode.PARAMETER_ERROR, "请求方法不被允许", http_status=405)
        return fail(ApiCode.INTERNAL_ERROR, str(exc.detail), http_status=exc.status_code)

    @app.exception_handler(Exception)
    async def _handle_unexpected(_request: Request, exc: Exception):
        logger.exception("未处理的服务端异常：%s", exc)
        return fail(ApiCode.INTERNAL_ERROR, "服务器内部错误", http_status=500)
