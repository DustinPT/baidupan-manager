"""百度应用与客户端工厂（需求 3.2.1）。

集中从配置构造 OAuth 配置与百度客户端，避免 App Secret 出现在调用方。
"""

from __future__ import annotations

from bdm_baidu.client import BaiduPanClient
from bdm_baidu.http import BaiduHttp
from bdm_baidu.oauth import BaiduOAuthClient, OAuthAppConfig
from bdm_core.config import Settings


def build_oauth_config(settings: Settings) -> OAuthAppConfig:
    """由应用配置构造百度 OAuth 配置。"""
    return OAuthAppConfig(
        app_key=settings.baidu_app_key,
        secret_key=settings.baidu_secret_key,
        authorize_url=settings.baidu_authorize_url,
        token_url=settings.baidu_token_url,
        refresh_token_url=settings.baidu_refresh_token_url,
        redirect_uri=settings.baidu_redirect_uri,
        show_dir=settings.baidu_show_dir,
    )


def build_oauth_client(
    settings: Settings, *, http: BaiduHttp | None = None
) -> BaiduOAuthClient:
    """构造百度 OAuth 客户端。"""
    return BaiduOAuthClient(build_oauth_config(settings), http=http)


def build_pan_client(
    access_token: str, *, http: BaiduHttp | None = None, timeout: float = 30.0
) -> BaiduPanClient:
    """构造百度网盘客户端。"""
    return BaiduPanClient(access_token, http=http, timeout=timeout)


def oauth_configured(settings: Settings) -> bool:
    """是否已完成百度应用配置。"""
    return bool(settings.baidu_app_key and settings.baidu_secret_key)
