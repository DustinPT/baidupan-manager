"""共享核心模块。

提供 Web 服务与 CLI 复用的配置加载、统一错误码、日志脱敏、密码哈希、
API Key 生成校验与凭证加密能力。该模块不依赖 FastAPI 或 Typer。
"""

from bdm_core.version import __version__

__all__ = ["__version__"]
