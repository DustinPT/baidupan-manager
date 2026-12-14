"""百度用户信息与网盘容量接口（需求 5.2、5.3）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bdm_baidu.http import PAN_HOST, BaiduHttp, parse_json, raise_for_errno


@dataclass(slots=True)
class BaiduUserInfo:
    """百度用户基本信息。"""

    uk: str
    baidu_name: str
    netdisk_name: str = ""
    vip_type: int = 0
    avatar_url: str = ""


@dataclass(slots=True)
class BaiduQuota:
    """网盘容量信息（单位：字节）。"""

    total: int
    used: int
    free: int

    @property
    def used_ratio(self) -> float:
        """已使用容量占比（0~1）。"""
        if self.total <= 0:
            return 0.0
        return min(1.0, self.used / self.total)


class BaiduUserApi:
    """用户信息与容量查询接口。"""

    def __init__(self, access_token: str, *, http: BaiduHttp | None = None) -> None:
        self.access_token = access_token
        self._http = http or BaiduHttp(base_url=PAN_HOST)
        self._owns_http = http is None

    def uinfo(self) -> BaiduUserInfo:
        """查询百度用户基本信息。"""
        response = self._http.get(
            "/rest/2.0/xpan/nas",
            params={"method": "uinfo", "access_token": self.access_token},
        )
        payload = parse_json(response, context="百度用户信息接口")
        raise_for_errno(payload, context="uinfo")
        return BaiduUserInfo(
            uk=str(payload.get("uk") or ""),
            baidu_name=str(payload.get("baidu_name") or ""),
            netdisk_name=str(payload.get("netdisk_name") or ""),
            vip_type=int(payload.get("vip_type") or 0),
            avatar_url=str(payload.get("avatar_url") or ""),
        )

    def quota(self) -> BaiduQuota:
        """查询网盘容量。"""
        response = self._http.get(
            "/api/quota",
            params={
                "access_token": self.access_token,
                "checkfree": 1,
                "checkexpire": 1,
            },
        )
        payload: dict[str, Any] = parse_json(response, context="百度容量接口")
        raise_for_errno(payload, context="quota")
        return BaiduQuota(
            total=int(payload.get("total") or 0),
            used=int(payload.get("used") or 0),
            free=int(payload.get("free") or 0),
        )

    def close(self) -> None:
        """关闭内部 HTTP 客户端。"""
        if self._owns_http:
            self._http.close()
