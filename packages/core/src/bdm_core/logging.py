"""日志工具：统一格式并对敏感信息自动脱敏。

Web 服务与 CLI 均通过 :func:`get_logger` 获取 logger。所有经由此处输出的日志
都会经过 :class:`RedactingFilter` 处理，将 ``access_token``、``refresh_token``、
``code``、App Secret、``X-API-Key`` 等敏感值替换为掩码，满足需求 11.4 的
「日志脱敏」要求。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from pathlib import Path

MASK = "***REDACTED***"

# 需要脱敏的查询参数名（大小写不敏感）
_SENSITIVE_QUERY_KEYS = (
    "access_token",
    "refresh_token",
    "code",
    "secret_key",
    "client_secret",
    "app_secret",
    "api_key",
    "apikey",
    "state",
    "sign",
)

# 任意上下文中出现都必须脱敏的键名：含义明确，不含 code/state 这类易误伤的通用词
_SENSITIVE_SECRET_KEYS = (
    "access_token",
    "refresh_token",
    "secret_key",
    "client_secret",
    "app_secret",
    "api_key",
    "apikey",
    "sign",
)

_SENSITIVE_HEADERS = ("x-api-key", "authorization", "cookie", "set-cookie")

_KEY_GROUP = "|".join(_SENSITIVE_QUERY_KEYS)
_SECRET_GROUP = "|".join(_SENSITIVE_SECRET_KEYS)
_HEADER_GROUP = "|".join(_SENSITIVE_HEADERS)

# 每条规则为「正则 + 替换模板」，按顺序依次作用于日志文本
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL 查询参数：?access_token=xxx&...
    (re.compile(rf"(?i)([?&](?:{_KEY_GROUP})=)[^&\s\"']+"), rf"\1{MASK}"),
    # 键值对（请求头 / 表单 / 日志正文中的令牌）：
    # access_token=xxx、X-API-Key: xxx、Authorization: Bearer xxx
    (
        re.compile(
            rf"(?i)\b((?:{_SECRET_GROUP}|{_HEADER_GROUP}))\b"
            r"(\s*[:=]\s*)(Bearer\s+)?[\"']?[^\s\"',;&})]+"
        ),
        rf"\1\2\3{MASK}",
    ),
    # JSON / 带引号字段："code": "xxx"（code、state 仅在此类精确上下文中脱敏）
    (
        re.compile(rf"(?i)([\"']?(?:{_KEY_GROUP})[\"']?\s*[:=]\s*[\"'])[^\"']+([\"'])"),
        rf"\1{MASK}\2",
    ),
    # 裸 Bearer 令牌（>=16 位 base64/十六进制串）
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"), f"Bearer {MASK}"),
)


def redact(text: str) -> str:
    """对单条文本执行敏感信息脱敏，返回脱敏后的文本。"""
    if not text:
        return text
    result = text
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_url(url: str) -> str:
    """对 URL 中的敏感查询参数脱敏，保留其余部分便于排障。"""
    return redact(url)


class RedactingFilter(logging.Filter):
    """日志脱敏过滤器，在写入 handler 之前替换日志正文中的敏感值。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 格式化异常不应阻断日志
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_CONFIGURED = False
_FILE_HANDLER: logging.FileHandler | None = None
_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def _build_handler[H: logging.Handler](target: H) -> H:
    """为 handler 设置统一格式并挂载脱敏过滤器。"""
    target.setFormatter(logging.Formatter(_LOG_FORMAT))
    target.addFilter(RedactingFilter())
    return target


def configure_logging(level: int = logging.INFO, *, to_file: str | None = None) -> None:
    """初始化根 logger，挂载脱敏过滤器。

    :param level: 日志级别。
    :param to_file: 可选日志文件路径，传入时同时写入该文件。

    本函数可在任意时刻重复调用：控制台 handler 只创建一次，文件 handler 会在
    首次传入 ``to_file`` 时补齐（SDK 在导入期就可能先行初始化日志）。
    """
    global _CONFIGURED, _FILE_HANDLER
    root = logging.getLogger()
    root.setLevel(level)
    if not _CONFIGURED:
        root.addHandler(_build_handler(logging.StreamHandler()))

        # 降低第三方库噪音
        for noisy in ("httpx", "httpcore", "uvicorn.access"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        _CONFIGURED = True

    if not to_file:
        return
    if _FILE_HANDLER is not None and _FILE_HANDLER.baseFilename == str(Path(to_file).resolve()):
        return
    if _FILE_HANDLER is not None:
        root.removeHandler(_FILE_HANDLER)
        _FILE_HANDLER.close()
    _FILE_HANDLER = _build_handler(logging.FileHandler(to_file, encoding="utf-8"))
    root.addHandler(_FILE_HANDLER)


def get_logger(name: str) -> logging.Logger:
    """获取带脱敏能力的 logger。"""
    configure_logging()
    return logging.getLogger(name)


def redact_mapping_keys(keys: Iterable[str]) -> list[str]:
    """返回需要脱敏的字段名列表（辅助测试使用）。"""
    return list(keys)
