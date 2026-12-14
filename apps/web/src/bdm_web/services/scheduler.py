"""百度 Token 续期后台调度（需求 3.3.3）。

使用 APScheduler 的 ``BackgroundScheduler`` 周期性触发 :class:`TokenService`，
单个刷新任务以 ``max_instances=1`` 串行执行；真正的并发互斥仍由数据库刷新锁
保证（多进程/多实例部署时同样有效）。
"""

from __future__ import annotations

from apscheduler.schedulers.background import BackgroundScheduler

from bdm_core.config import Settings
from bdm_core.crypto import CredentialCipher
from bdm_web.services.token_service import TokenService

# 定时任务 ID
TOKEN_REFRESH_JOB_ID = "bdm-baidu-token-refresh"
# 任务允许的最大延迟（秒），避免因瞬时繁忙而跳过
MISFIRE_GRACE_SECONDS = 300


def create_token_scheduler(
    settings: Settings, cipher: CredentialCipher
) -> BackgroundScheduler:
    """构造针对百度 Token 续期的后台调度器（尚未启动）。"""
    scheduler = BackgroundScheduler(timezone="UTC")
    service = TokenService(settings, cipher)
    scheduler.add_job(
        service.refresh_if_due,
        trigger="interval",
        seconds=max(5, settings.token_scheduler_interval),
        id=TOKEN_REFRESH_JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
    )
    return scheduler
