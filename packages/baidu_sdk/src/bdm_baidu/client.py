"""百度网盘客户端聚合入口。

将用户信息、文件管理、上传、下载等子接口聚合在同一个客户端下，
由 Web 服务与 CLI 共同复用。

示例::

    with BaiduPanClient(access_token) as client:
        info = client.user.uinfo()
"""

from __future__ import annotations

from bdm_baidu.download import BaiduDownloadApi
from bdm_baidu.files import BaiduFileApi
from bdm_baidu.http import PAN_HOST, BaiduHttp
from bdm_baidu.upload import BaiduUploadApi
from bdm_baidu.user import BaiduUserApi

# 百度部分接口返回 gzip 压缩内容，需要显式声明支持
DEFAULT_HEADERS = {
    "User-Agent": "pan.baidu.com",
    "Accept": "application/json",
}


class BaiduPanClient:
    """百度网盘 API 客户端。

    :param access_token: 百度 Access Token。
    :param http: 可选的底层 HTTP 客户端，便于测试注入或连接复用。
    :param timeout: 请求超时（秒）。
    """

    def __init__(
        self,
        access_token: str,
        *,
        http: BaiduHttp | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.access_token = access_token
        self.http = http or BaiduHttp(
            base_url=PAN_HOST, timeout=timeout, headers=DEFAULT_HEADERS
        )
        self.user = BaiduUserApi(access_token, http=self.http)
        self.files = BaiduFileApi(access_token, http=self.http)
        self.upload = BaiduUploadApi(access_token, http=self.http)
        self.download = BaiduDownloadApi(access_token, http=self.http)

    def close(self) -> None:
        """释放底层连接。"""
        self.upload.close()
        self.download.close()
        self.http.close()

    def __enter__(self) -> BaiduPanClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
