"""CLI 版本信息。"""

from pathlib import Path

from bdm_core.versioning import resolve_version

__version__ = resolve_version("bdm-cli", Path(__file__).resolve().parents[2] / "pyproject.toml")
