"""百度 OAuth 客户端（需求 3.2）。

实现百度网盘「目录授权（原快速授权）」新协议（2026-11-30 版官方文档）：

- 授权页：``https://pan.baidu.com/union/oauth/authorize``，须携带 ``show_dir=1``
  才会展示「指定目录授权 / 全盘授权」选择页。
- Code 兑换：``POST https://pan.baidu.com/xpan/oauth/code2token``（JSON）。
- Token 续期：``POST https://pan.baidu.com/xpan/oauth/refreshtoken``（JSON）。

响应以 ``errno``（0 表示成功）标识结果。App Secret 仅在本模块内使用，绝不返回给 CLI。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from bdm_baidu.errors import BaiduOAuthError
from bdm_baidu.http import PAN_HOST, BaiduHttp, raise_for_errno
from bdm_core.errors import ApiCode, BdmError

# 百度可能返回授权目录的字段名，具体以平台实际协议为准（需求 3.2.6）
AUTHORIZED_PATH_KEYS = ("authorized_paths", "auth_paths", "netdisk_paths", "path_list")


@dataclass(slots=True)
class OAuthAppConfig:
    """百度 OAuth 应用配置。"""

    app_key: str
    secret_key: str
    authorize_url: str
    token_url: str
    refresh_token_url: str
    redirect_uri: str
    # 目录授权标识：非 0 时授权页展示目录选择范围
    show_dir: int = 1


@dataclass(slots=True)
class TokenBundle:
    """百度 Token 兑换/续期结果。"""

    access_token: str
    refresh_token: str
    expires_in: int
    scope: str = ""
    session_key: str = ""
    session_secret: str = ""
    authorized_paths: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def _extract_paths(payload: dict[str, Any]) -> list[str]:
    """从响应中提取授权目录列表。"""
    for key in AUTHORIZED_PATH_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            return [str(item) for item in value if item]
        if isinstance(value, str) and value:
            return [item for item in value.split(",") if item]
    return []


def _to_bundle(payload: dict[str, Any]) -> TokenBundle:
    """将百度响应转换为 :class:`TokenBundle`，缺失必要字段时抛错。"""
    raise_for_errno(payload, context="百度 Token 接口")
    access_token = str(payload.get("access_token") or "")
    expires_in = int(payload.get("expires_in") or 0)
    if not access_token or expires_in <= 0:
        raise BaiduOAuthError(
            str(payload.get("error") or "invalid_grant"),
            "百度返回的 Token 响应缺少必要字段",
        )
    return TokenBundle(
        access_token=access_token,
        refresh_token=str(payload.get("refresh_token") or ""),
        expires_in=expires_in,
        scope=str(payload.get("scope") or ""),
        session_key=str(payload.get("session_key") or ""),
        session_secret=str(payload.get("session_secret") or ""),
        authorized_paths=_extract_paths(payload),
        raw=payload,
    )


class BaiduOAuthClient:
    """百度 OAuth 客户端。"""

    def __init__(self, config: OAuthAppConfig, *, http: BaiduHttp | None = None) -> None:
        self.config = config
        self._http = http or BaiduHttp(base_url=PAN_HOST)
        self._owns_http = http is None

    # ---------- 授权链接 ----------
    def build_authorize_url(self, state: str) -> str:
        """构造百度目录授权链接。

        新协议不再传递 ``scope``/``response_type``/``authorization_type``，
        而是由授权页展示应用已申请的权限；``show_dir`` 用于要求展示目录选择范围。
        """
        params: dict[str, str] = {
            "client_id": self.config.app_key,
            "redirect_uri": self.config.redirect_uri,
            "state": state,
        }
        if self.config.show_dir:
            params["show_dir"] = str(self.config.show_dir)
        return f"{self.config.authorize_url}?{urlencode(params)}"

    # ---------- Code 兑换 ----------
    def exchange_code(self, code: str) -> TokenBundle:
        """使用 Authorization Code 兑换 Token（仅服务端执行）。"""
        payload = self._request_token(
            self.config.token_url,
            {
                "client_id": self.config.app_key,
                "client_secret": self.config.secret_key,
                "code": code,
                "redirect_uri": self.config.redirect_uri,
            },
        )
        return _to_bundle(payload)

    # ---------- Token 续期 ----------
    def refresh_access_token(self, refresh_token: str) -> TokenBundle:
        """使用 Refresh Token 续期并返回新的 Token 集合。

        ``refresh_token`` 为单次有效，百度会返回新的值，调用方必须覆盖保存。
        """
        payload = self._request_token(
            self.config.refresh_token_url,
            {
                "client_id": self.config.app_key,
                "client_secret": self.config.secret_key,
                "refresh_token": refresh_token,
            },
        )
        bundle = _to_bundle(payload)
        # 百度续期响应可能不返回 refresh_token，此时沿用原值（需求 3.3.1）
        if not bundle.refresh_token:
            bundle.refresh_token = refresh_token
        return bundle

    # ---------- 内部 ----------
    def _request_token(self, url: str, payload: dict[str, str]) -> dict[str, Any]:
        """以 JSON 请求体调用百度 Token 接口并解析响应。

        百度 Token 接口失败时同样返回 JSON 体（含 ``errno``），且常伴随 4xx 状态码，
        因此这里不按状态码提前抛错，统一交由 :func:`raise_for_errno` 判定，
        以便向用户呈现文档中定义的错误码含义（如 20030 表示回调地址不匹配）。
        """
        response = self._http.post(url, json=payload)
        try:
            data = response.json()
        except ValueError as exc:
            raise BdmError(
                ApiCode.UPSTREAM_ERROR,
                f"百度 Token 接口返回 HTTP {response.status_code}",
            ) from exc
        if not isinstance(data, dict):
            raise BdmError(ApiCode.UPSTREAM_ERROR, "百度 Token 接口返回内容格式异常")
        return data

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> BaiduOAuthClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
