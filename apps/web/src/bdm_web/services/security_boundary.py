"""设备撤销后旧 Token 失效能力的安全边界说明（需求 3.4.3）。

根据百度官方 FAQ，``access_token`` 的失效场景包括：

1. 超过有效期；
2. 用户在百度网盘解除授权；
3. 用户重新授权一次；
4. 本地误用了旧配置或旧数据库中的脏 Token。

因此，对本系统而言，撤销设备与主动轮换只会阻止后续获取新的 Token，
不会让百度侧已签发的 ``Access Token`` 立即失效。旧 Token 会在到期、
百度侧解除授权或重新授权一次后失效。

结论以 ``system_config`` 形式持久化，供界面文案与运维决策共同引用。
真实环境验证步骤（需具备可用的百度应用与测试设备）：

1. 正常授权后，记录设备当前 Access Token 的到期时间。
2. 在管理端撤销该设备并触发一次全局 Token 轮换。
3. 使用撤销前保存的 Access Token 直接调用百度 ``uinfo`` 接口。
4. 若返回 ``errno == 111``（Token 已失效），则结论为 ``confirmed``；
   若仍可正常访问，则结论为 ``not_supported``。
5. 调用 :func:`set_state` 写入结论，界面文案随之切换。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session as OrmSession

from bdm_core.timeutil import utcnow
from bdm_web.enums import SecurityBoundary
from bdm_web.models import SystemConfig

# 安全边界记录的配置键
BOUNDARY_KEY = "token_invalidation_boundary"

# 默认对外说明文案
DEGRADED_NOTICE = (
    "根据百度官方说明，百度 Access Token 会在到期、用户解除授权或重新授权一次后失效。"
    "系统中的撤销设备与主动轮换会立即阻止设备获取新的 Token，但不会让已签发的百度"
    " Access Token 立即失效。"
    "若怀疑 Token 泄露，请按百度官方建议前往百度网盘「设置 -> 帐号管理 -> 授权管理」"
    "选中当前应用后解除授权，并在本系统重新授权。"
)
# 验证「立即失效」成立时的承诺文案
CONFIRMED_NOTICE = (
    "撤销设备并触发全局 Token 轮换后，该设备此前的 Access Token 会立即失效。"
)
# 验证「不会立即失效」时的承诺文案
NOT_SUPPORTED_NOTICE = (
    "撤销设备或主动轮换后，百度侧旧 Access Token 不会立即失效。"
    "它会在到期、用户解除授权或重新授权一次后失效。"
    "系统仅能阻止该设备获取新的 Token，请勿依赖撤销或主动轮换实现即时吊销。"
    "若怀疑 Token 泄露，请按百度官方建议前往百度网盘「设置 -> 帐号管理 -> 授权管理」"
    "选中当前应用后解除授权，并在本系统重新授权。"
)


@dataclass(slots=True)
class BoundaryState:
    """Token 失效安全边界状态。"""

    status: str
    verified_at: str | None = None
    notes: str = ""
    notice: str = DEGRADED_NOTICE

    @property
    def confirmed(self) -> bool:
        """是否已验证「撤销后旧 Token 立即失效」。"""
        return self.status == SecurityBoundary.CONFIRMED.value

    @property
    def degraded(self) -> bool:
        """是否不具备“撤销后旧 Token 立即失效”的能力。"""
        return not self.confirmed


_NOTICE_BY_STATUS: dict[str, str] = {
    SecurityBoundary.UNVERIFIED.value: DEGRADED_NOTICE,
    SecurityBoundary.CONFIRMED.value: CONFIRMED_NOTICE,
    SecurityBoundary.NOT_SUPPORTED.value: NOT_SUPPORTED_NOTICE,
}


def get_state(db: OrmSession) -> BoundaryState:
    """读取当前安全边界状态；未记录时返回默认的「未验证」。"""
    config = db.get(SystemConfig, BOUNDARY_KEY)
    if config is None or not isinstance(config.value, dict):
        return BoundaryState(status=SecurityBoundary.UNVERIFIED.value)
    value = config.value
    status = str(value.get("status") or SecurityBoundary.UNVERIFIED.value)
    if status not in _NOTICE_BY_STATUS:
        status = SecurityBoundary.UNVERIFIED.value
    return BoundaryState(
        status=status,
        verified_at=value.get("verified_at"),
        notes=str(value.get("notes") or ""),
        notice=_NOTICE_BY_STATUS[status],
    )


def set_state(
    db: OrmSession, *, status: SecurityBoundary, notes: str = ""
) -> BoundaryState:
    """写入安全边界验证结论。"""
    verified_at = utcnow().isoformat(timespec="seconds")
    config = db.get(SystemConfig, BOUNDARY_KEY)
    if config is None:
        config = SystemConfig(key=BOUNDARY_KEY, value={})
        db.add(config)
    if status == SecurityBoundary.UNVERIFIED:
        value = {"status": status.value, "notes": notes}
    else:
        value = {"status": status.value, "verified_at": verified_at, "notes": notes}
    config.value = value
    db.flush()
    return get_state(db)
