"""应用启动引导。

负责建表与首次管理员初始化。系统不内置默认账号或默认密码：仅当数据库
中不存在管理员，且环境变量提供了初始化凭证时，才创建首个管理员。
"""

from __future__ import annotations

import logging

from bdm_core.config import Settings
from bdm_web import db as db_module
from bdm_web.services import admin_auth

logger = logging.getLogger(__name__)


def bootstrap(settings: Settings) -> None:
    """建表并按需初始化首个管理员。"""
    settings.ensure_data_dir()
    db_module.create_all()

    with db_module.session_scope() as session:
        created = admin_auth.ensure_initial_admin(
            session,
            settings.init_admin_username,
            settings.init_admin_password,
        )
        if created is not None:
            logger.info("已根据环境变量创建初始管理员：%s", created.username)
        elif not admin_auth.has_admin(session):
            logger.warning(
                "尚未创建管理员账户，请访问 /setup 完成初始化；生产环境需额外提供 "
                "BDM_SETUP_TOKEN，或直接配置 BDM_INIT_ADMIN_USERNAME / "
                "BDM_INIT_ADMIN_PASSWORD"
            )
