"""本地 S3 兼容网关。

网关作为 ``bdm-cli`` 的子能力运行，对 S3 客户端暴露最小可用的 S3 协议，
并在处理请求期间实时调用 ``bdm-web`` 获取 Bucket、S3 凭据与鉴权上下文。
文件数据由本机直连百度网盘，不经过 Web 服务中转。
"""

from __future__ import annotations

from bdm_cli.s3_gateway.app import create_app
from bdm_cli.s3_gateway.config import GatewaySettings

__all__ = ["GatewaySettings", "create_app"]
