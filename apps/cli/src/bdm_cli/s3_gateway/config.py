"""网关运行参数（S3 兼容网关设计 5.1.1、15.2）。

网关运行参数完全由 CLI 自己决定：以本模块的默认值为基准，再由 ``bdm-cli s3
serve`` 的命令行参数覆盖。参数不做本地持久化，也不从 ``bdm-web`` 读取。
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _positive_int(value: object, default: int) -> int:
    """将任意输入解析为正整数，非法时回退默认值。"""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


@dataclass(slots=True)
class GatewaySettings:
    """网关运行参数。

    :param host: 监听地址。
    :param port: 监听端口。
    :param access_log: 是否输出访问日志。
    :param memory_threshold_mb: 上传缓冲的内存阈值（MB），超出后溢出到本地 spool。
    :param max_concurrency: 全局最大并发请求数。
    :param multipart_expire_hours: Multipart 会话过期小时数。
    """

    host: str = "127.0.0.1"
    port: int = 19141
    access_log: bool = False
    memory_threshold_mb: int = 64
    max_concurrency: int = 4
    multipart_expire_hours: int = 24

    @property
    def memory_threshold_bytes(self) -> int:
        """内存阈值对应的字节数。"""
        return max(1, self.memory_threshold_mb) * 1024 * 1024

    def merged(self, overrides: Mapping[str, Any]) -> GatewaySettings:
        """返回以 ``overrides`` 中非空值覆盖后的新配置。"""
        values: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "access_log": self.access_log,
            "memory_threshold_mb": self.memory_threshold_mb,
            "max_concurrency": self.max_concurrency,
            "multipart_expire_hours": self.multipart_expire_hours,
        }
        for key, value in overrides.items():
            if key not in values or value is None or value == "":
                continue
            if key in {"memory_threshold_mb", "max_concurrency", "multipart_expire_hours", "port"}:
                values[key] = _positive_int(value, int(values[key]))
            elif key == "access_log":
                values[key] = bool(value)
            else:
                values[key] = str(value)
        return GatewaySettings(**values)


def gateway_dir(config_dir: Path) -> Path:
    """返回网关本地状态目录，并按 ``0700`` 收紧权限后创建。"""
    target = config_dir / "s3"
    target.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):  # pragma: no cover - 非 POSIX 环境
        target.chmod(0o700)
    return target
