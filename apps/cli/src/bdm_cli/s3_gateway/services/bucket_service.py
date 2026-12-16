"""Bucket 查询（S3 兼容网关设计 7、10.1、10.2）。

Bucket 的权威数据由 ``bdm-web`` 实时提供，网关不做任何本地缓存。本模块只
提供轻量查询封装：既支持在已拿到 ``resources`` 响应时做纯函数过滤，也支持
需要时再向控制面发起一次实时查询。
"""

from __future__ import annotations

from typing import Any

from bdm_cli.s3_gateway.control_plane import ControlPlaneProvider


def enabled_buckets(resources: dict[str, Any]) -> list[dict[str, Any]]:
    """从控制面 ``resources`` 响应中筛选出已启用的 Bucket。"""
    buckets = resources.get("buckets") or []
    return [
        dict(item)
        for item in buckets
        if isinstance(item, dict) and item.get("enabled") and item.get("name")
    ]


def visible_buckets(control: ControlPlaneProvider) -> list[dict[str, Any]]:
    """实时查询并返回已启用的 Bucket 列表。"""
    return enabled_buckets(control.resources())
