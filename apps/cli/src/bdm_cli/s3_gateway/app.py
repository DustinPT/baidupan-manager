"""本地 S3 网关应用工厂（S3 兼容网关设计 9.2）。

组装 FastAPI 应用：装载进程级共享状态、注册三组路由、安装统一异常处理器，
并为每个请求生成 ``x-amz-request-id``。Multipart 运行态仅保存在当前进程内，
退出时统一释放缓冲与百度连接。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from starlette.responses import Response

from bdm_cli.s3_gateway.config import GatewaySettings
from bdm_cli.s3_gateway.control_plane import ControlPlaneProvider
from bdm_cli.s3_gateway.deps import BaiduProvider, GatewayState
from bdm_cli.s3_gateway.errors import AMZ_REQUEST_ID_HEADER, register_exception_handlers
from bdm_cli.s3_gateway.routers import buckets, multipart, objects

# 请求 ID 请求头（客户端可自带，便于端到端串联）
REQUEST_ID_HEADER = "x-amz-request-id"


def create_app(
    *,
    settings: GatewaySettings,
    control: ControlPlaneProvider,
    baidu: BaiduProvider,
    spool_dir: Path,
) -> FastAPI:
    """创建并配置 S3 网关应用。

    :param settings: 生效的网关运行参数。
    :param control: 实时控制面客户端。
    :param baidu: 已登录的百度 API 会话。
    :param spool_dir: 上传缓冲溢出使用的本地目录。
    """
    state = GatewayState(
        settings=settings,
        control=control,
        baidu=baidu,
        spool_dir=spool_dir,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            state.close()

    app = FastAPI(
        title="bdm-cli S3 Gateway",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.gateway = state

    @app.middleware("http")
    async def _attach_request_id(request: Request, call_next) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.scope["s3_request_id"] = request_id
        response = await call_next(request)
        response.headers[AMZ_REQUEST_ID_HEADER] = request_id
        return response

    register_exception_handlers(app)
    app.include_router(buckets.api)
    app.include_router(objects.api)
    app.include_router(multipart.api)
    return app
