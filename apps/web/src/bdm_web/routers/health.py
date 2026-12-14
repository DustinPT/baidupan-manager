"""健康检查与基础运行指标（需求 2.1、12.5）。"""

from __future__ import annotations

from fastapi import APIRouter

from bdm_core.timeutil import epoch_seconds, utcnow
from bdm_web.responses import ok
from bdm_web.version import __version__

router = APIRouter(tags=["system"])


@router.get("/healthz", summary="健康检查")
def healthz() -> object:
    """返回服务存活状态、版本与服务器时间。"""
    return ok(
        {
            "status": "ok",
            "version": __version__,
            "server_time": epoch_seconds(utcnow()),
        }
    )
