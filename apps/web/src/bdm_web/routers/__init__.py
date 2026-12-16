"""路由注册入口。

各功能模块在独立文件中定义 ``router``（页面）与 ``api``（JSON 接口），
由此处统一挂载到应用。
"""

from __future__ import annotations

from fastapi import FastAPI

from bdm_web.routers import (
    auth,
    baidu_oauth,
    cli,
    cli_s3,
    devices,
    health,
    pages,
    s3_admin,
)


def register_routers(app: FastAPI) -> None:
    """将所有路由挂载到应用。"""
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(auth.api)
    app.include_router(baidu_oauth.router)
    app.include_router(baidu_oauth.api)
    app.include_router(devices.router)
    app.include_router(devices.api)
    app.include_router(cli.api)
    app.include_router(cli_s3.api)
    app.include_router(s3_admin.router)
    app.include_router(s3_admin.api)
    app.include_router(pages.router)
