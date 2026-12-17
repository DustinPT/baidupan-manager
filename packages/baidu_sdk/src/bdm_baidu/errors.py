"""百度开放平台错误码映射（需求 5.1、4.7）。

将百度返回的 ``errno`` 与 OAuth 错误统一映射为业务错误码，供 Web 与 CLI 复用。
注意：百度错误码 ``-6`` 既可能表示权限不足，也可能与授权范围有关，
调用方应结合实际错误信息判断，不能一律视为 Token 过期。
"""

from __future__ import annotations

from bdm_core.errors import ApiCode, BdmError

# 百度网盘常见 errno 说明与对应业务错误码
ERRNO_MAP: dict[int, tuple[ApiCode, str]] = {
    0: (ApiCode.OK, "成功"),
    -1: (ApiCode.UPSTREAM_ERROR, "百度服务内部错误"),
    2: (ApiCode.UPSTREAM_ERROR, "百度系统错误"),
    -6: (ApiCode.FORBIDDEN, "身份验证失败或权限不足"),
    -7: (ApiCode.FORBIDDEN, "文件或目录名错误或无权访问"),
    -8: (ApiCode.CONFLICT, "文件或目录已存在"),
    -9: (ApiCode.NOT_FOUND, "文件或目录不存在"),
    -10: (ApiCode.FORBIDDEN, "云端容量已满"),
    -11: (ApiCode.NOT_FOUND, "文件或目录不存在"),
    -12: (ApiCode.CONFLICT, "文件或目录已存在"),
    -13: (ApiCode.FORBIDDEN, "超出授权范围"),
    -14: (ApiCode.FORBIDDEN, "批量操作数量超限"),
    111: (ApiCode.UNAUTHENTICATED, "Access Token 已失效"),
    -2: (ApiCode.UNAUTHENTICATED, "Access Token 无效"),
    20012: (ApiCode.RATE_LIMITED, "超过接口频率或次数限制"),
    31066: (ApiCode.PARAMETER_ERROR, "请求参数错误"),
    31064: (ApiCode.PARAMETER_ERROR, "请求参数错误"),
    31023: (ApiCode.PARAMETER_ERROR, "请求参数错误"),
    31034: (ApiCode.RATE_LIMITED, "请求过于频繁"),
    # 目录授权下操作授权范围之外的目录（社区整理，百度官方错误码表未收录）
    102: (ApiCode.FORBIDDEN, "无权限操作该目录"),
    # 官方错误码表：路径不在允许的访问范围内。常见于 method=filemanager
    # （删除/移动/复制/重命名）操作 /apps/{appname} 之外的文件。
    20020: (
        ApiCode.FORBIDDEN,
        "路径不在允许的访问范围内（删除/移动/复制/重命名仅支持 /apps/{appname} 目录下的文件）",
    ),
    # OAuth（目录授权）相关错误码，见官方《快速授权》文档错误码表
    20025: (ApiCode.PARAMETER_ERROR, "缺少 client_id、client_secret、code 或 redirect_uri"),
    20030: (ApiCode.PARAMETER_ERROR, "redirect_uri 与应用配置不匹配"),
    20031: (ApiCode.FORBIDDEN, "scope 无效或应用无该权限"),
    20033: (ApiCode.RATE_LIMITED, "百度系统繁忙，请稍候再试"),
    20034: (ApiCode.CREDENTIAL_ERROR, "授权码无效、已过期或已使用"),
    20036: (ApiCode.CREDENTIAL_ERROR, "授权码无效、已篡改或与应用不匹配"),
    20037: (ApiCode.CREDENTIAL_ERROR, "refresh_token 无效或已损坏"),
    20038: (ApiCode.CREDENTIAL_ERROR, "client_id/client_secret 校验失败"),
    20039: (ApiCode.FORBIDDEN, "Token 与请求的 AppKey 不一致"),
    20040: (ApiCode.UNAUTHENTICATED, "Token 过期或无效"),
}

# 明确表示 Token 失效的百度 errno，CLI 收到后可触发 Token 刷新重试
TOKEN_EXPIRED_ERRNOS = frozenset({-2, 111, 20040})

# 明确表示权限不足的 errno
PERMISSION_ERRNOS = frozenset({-6, -7, -10, -13})


def _unknown_errno(errno: int) -> tuple[ApiCode, str]:
    """未收录的百度 errno 的兜底映射（保留错误码，便于排查）。"""
    return ApiCode.UPSTREAM_ERROR, f"百度接口异常（errno={errno}）"


class BaiduApiError(BdmError):
    """百度开放平台接口返回的业务错误。"""

    def __init__(
        self,
        errno: int,
        message: str,
        *,
        code: ApiCode | None = None,
        request_id: str = "",
        detail: object = None,
    ) -> None:
        mapped_code, mapped_message = ERRNO_MAP.get(errno, _unknown_errno(errno))
        resolved_code = code or mapped_code
        resolved_message = message or mapped_message
        super().__init__(resolved_code, resolved_message, detail=detail)
        self.errno = errno
        self.request_id = request_id
        self.mapped_message = mapped_message

    @property
    def token_expired(self) -> bool:
        """是否属于可触发 Token 刷新重试的失效错误。"""
        return self.errno in TOKEN_EXPIRED_ERRNOS


class BaiduOAuthError(BdmError):
    """百度 OAuth 接口错误。"""

    def __init__(self, error: str, description: str = "") -> None:
        message = description or _OAUTH_MESSAGES.get(error, "百度授权失败")
        code = _OAUTH_CODES.get(error, ApiCode.UPSTREAM_ERROR)
        super().__init__(code, message)
        self.error = error
        self.description = description


_OAUTH_CODES: dict[str, ApiCode] = {
    "invalid_grant": ApiCode.CREDENTIAL_ERROR,
    "invalid_client": ApiCode.CREDENTIAL_ERROR,
    "invalid_request": ApiCode.PARAMETER_ERROR,
    "unauthorized_client": ApiCode.FORBIDDEN,
    "unsupported_grant_type": ApiCode.PARAMETER_ERROR,
    "invalid_scope": ApiCode.FORBIDDEN,
    "authorization_pending": ApiCode.UPSTREAM_ERROR,
}

_OAUTH_MESSAGES: dict[str, str] = {
    "invalid_grant": "授权已失效，请重新授权",
    "invalid_client": "应用凭证无效，请检查 App Key 与 Secret Key",
    "invalid_request": "授权请求参数错误",
    "unauthorized_client": "应用未被授权使用该方式",
    "unsupported_grant_type": "不支持的授权类型",
    "invalid_scope": "请求的授权范围无效",
}
