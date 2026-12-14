"""CLI API Key 认证依赖（需求 4.5）。

CLI 通过 ``X-API-Key`` 请求头携带 API Key。本模块集中处理：

- 强制从请求头读取 Key，禁止通过 URL Query 传递。
- 校验失败时记录审计并限制尝试频率，防止暴力枚举。
- 校验成功后刷新设备与 Key 的最近访问记录。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from bdm_core.errors import ApiCode, BdmError
from bdm_web.deps import DbSession
from bdm_web.enums import ActorType, AuditEvent, AuditResult
from bdm_web.middleware import client_ip
from bdm_web.models import CliDevice
from bdm_web.services import audit, devices

# CLI API Key 请求头
API_KEY_HEADER = "X-API-Key"


def current_cli_device(request: Request, db: DbSession) -> CliDevice:
    """校验 CLI API Key 并返回对应设备。

    :raises BdmError: Key 缺失/无效/过期/失效，或设备被撤销时抛出；
        失败次数超限时抛出 :data:`ApiCode.RATE_LIMITED`。
    """
    plain = request.headers.get(API_KEY_HEADER, "")
    ip = client_ip(request.scope)
    limiter = request.app.state.apikey_limiter

    try:
        auth = devices.authenticate_api_key(db, plain)
    except BdmError as exc:
        allowed = limiter.allow(ip or "unknown")
        audit.record(
            db,
            event=AuditEvent.APIKEY_AUTH_FAILED,
            actor_type=ActorType.DEVICE,
            result=AuditResult.FAILURE,
            message=exc.message,
            error_code=str(int(exc.code)),
            ip=ip,
        )
        db.commit()
        if not allowed:
            raise BdmError(
                ApiCode.RATE_LIMITED, "API Key 校验失败次数过多，请稍后再试"
            ) from exc
        raise

    devices.touch_device(db, auth, ip=ip)
    db.commit()
    return auth.device


CurrentCliDevice = Annotated[CliDevice, Depends(current_cli_device)]
