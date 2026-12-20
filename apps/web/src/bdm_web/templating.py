"""Jinja2 模板环境。

集中注册模板目录与通用过滤器/全局变量，供各页面路由复用。
"""

from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from hashlib import md5
from pathlib import Path
from typing import Any

from fastapi.templating import Jinja2Templates

from bdm_web.responses import NO_STORE_HEADERS
from bdm_web.version import __version__

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _format_datetime(value: datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """格式化 UTC 时间为可读字符串，空值显示为 '-'。"""
    if value is None:
        return "-"
    return value.strftime(fmt)


def _format_size(num_bytes: int | None) -> str:
    """将字节数格式化为人类可读大小。"""
    if num_bytes is None:
        return "-"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def _format_duration(seconds: int | None) -> str:
    """将剩余秒数格式化为「x天x小时x分」形式。"""
    if seconds is None:
        return "-"
    if seconds <= 0:
        return "已过期"
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if minutes or not parts:
        parts.append(f"{minutes} 分")
    return " ".join(parts)


templates.env.filters["dt"] = _format_datetime
templates.env.filters["size"] = _format_size
templates.env.filters["remaining"] = _format_duration
templates.env.globals["app_version"] = __version__
templates.env.globals["app_name"] = "百度网盘管理控制台"


@lru_cache(maxsize=64)
def _static_fingerprint(path_str: str, mtime_ns: int, size: int) -> str:
    """根据文件内容生成稳定指纹，用于静态资源 URL 版本化。"""
    path = Path(path_str)
    digest = md5(path.read_bytes(), usedforsecurity=False).hexdigest()
    return digest[:12]


def static_asset(relative_path: str) -> str:
    """返回带版本参数的静态资源 URL，避免浏览器误用旧缓存。"""
    normalized = relative_path.lstrip("/")
    asset_path = STATIC_DIR / normalized
    stat = asset_path.stat()
    version = _static_fingerprint(str(asset_path), stat.st_mtime_ns, stat.st_size)
    return f"/static/{normalized}?v={version}"


templates.env.globals["static_asset"] = static_asset


def render(
    request: Any,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    no_store: bool = True,
    **extra: Any,
) -> Any:
    """渲染模板的便捷入口。

    同时支持传入上下文字典或关键字参数。
    """
    merged: dict[str, Any] = dict(context or {})
    merged.update(extra)
    response = templates.TemplateResponse(request, template_name, merged)
    if no_store:
        for name, value in NO_STORE_HEADERS.items():
            response.headers.setdefault(name, value)
    return response
