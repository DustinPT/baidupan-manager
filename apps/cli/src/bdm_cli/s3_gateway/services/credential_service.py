"""S3 凭据摘要查询（S3 兼容网关设计 8.3.2）。

凭据摘要用于 ``bdm-cli s3 status`` 展示，绝不包含任何明文 Secret。
"""

from __future__ import annotations

from typing import Any

from bdm_cli.s3_gateway.control_plane import ControlPlaneProvider


def credential_summaries(resources: dict[str, Any]) -> list[dict[str, Any]]:
    """从控制面 ``resources`` 响应中取出 S3 凭据摘要。"""
    summary = resources.get("credentials_summary") or []
    return [dict(item) for item in summary if isinstance(item, dict)]


def list_summaries(control: ControlPlaneProvider) -> list[dict[str, Any]]:
    """实时查询并返回 S3 凭据摘要列表。"""
    return credential_summaries(control.resources())
