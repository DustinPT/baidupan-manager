"""版本解析工具。"""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
from pathlib import Path

_VERSION_PATTERN = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)


def resolve_version(distribution_name: str, pyproject_path: Path) -> str:
    """优先读取已安装包元数据，源码态回退到本地 pyproject.toml。"""
    try:
        return dist_version(distribution_name)
    except PackageNotFoundError:
        pass

    try:
        content = pyproject_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "0.0.0"

    match = _VERSION_PATTERN.search(content)
    if match is None:
        return "0.0.0"
    return match.group(1)
