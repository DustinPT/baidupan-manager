"""Web 服务启动入口。

用法::

    uv run bdm-web                 # 使用默认配置启动
    uv run python -m bdm_web       # 等价方式
"""

from __future__ import annotations

import uvicorn

from bdm_core.config import get_settings
from bdm_web.app import create_app


def main() -> None:
    """以配置中的主机与端口启动 uvicorn 服务。"""
    settings = get_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="debug" if settings.debug else "info",
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxy_ips,
    )


if __name__ == "__main__":
    main()
