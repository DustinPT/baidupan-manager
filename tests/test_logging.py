"""任务 9.1：日志脱敏与文件输出的单元测试。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from bdm_core import logging as log_module
from bdm_core.logging import MASK, RedactingFilter, configure_logging, redact, redact_url


@pytest.fixture()
def isolated_logging() -> Iterator[None]:
    """隔离根 logger 与模块级 handler 状态，避免测试相互影响。"""
    root = logging.getLogger()
    before = list(root.handlers)
    configured = log_module._CONFIGURED
    file_handler = log_module._FILE_HANDLER
    yield
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    log_module._CONFIGURED = configured
    log_module._FILE_HANDLER = file_handler


def test_redact_masks_all_sensitive_patterns() -> None:
    """URL 参数、请求头、JSON 字段与 Bearer 令牌都应被脱敏。"""
    text = (
        "GET /rest/2.0/xpan/file?access_token=tok-123456&method=list "
        "X-API-Key: bdmk_secret {'refresh_token': 'r-1'} "
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345"
    )

    masked = redact(text)

    for secret in ("tok-123456", "bdmk_secret", "r-1", "abcdefghijklmnopqrstuvwxyz012345"):
        assert secret not in masked
    assert masked.count(MASK) >= 4


def test_redact_url_keeps_non_sensitive_parts() -> None:
    """脱敏仅作用于敏感值，保留可排障的其余信息。"""
    masked = redact_url("https://d.pcs.baidu.com/rest?method=filemetas&access_token=secret-value")

    assert "method=filemetas" in masked
    assert "secret-value" not in masked
    assert MASK in masked


def test_redacting_filter_rewrites_record() -> None:
    """过滤器应在 handler 写出前改写日志正文。"""
    record = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="上传失败 access_token=%s",
        args=("leak-me",),
        exc_info=None,
    )

    assert RedactingFilter().filter(record) is True
    assert "leak-me" not in record.getMessage()
    assert MASK in record.getMessage()


def test_configure_logging_adds_file_handler_after_early_init(
    isolated_logging: None, tmp_path: Path
) -> None:
    """SDK 先行初始化日志后，Web 启动时仍应补齐文件 handler（回归修复）。"""
    log_module._CONFIGURED = False
    log_module._FILE_HANDLER = None

    configure_logging()  # 模拟 SDK 导入期的初始化，无文件输出
    assert log_module._FILE_HANDLER is None

    log_file = tmp_path / "logs" / "web.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    configure_logging(to_file=str(log_file))

    handler = log_module._FILE_HANDLER
    assert isinstance(handler, logging.FileHandler)
    assert handler.baseFilename == str(log_file.resolve())

    logging.getLogger("bdm.test").warning("access_token=%s", "leak-me")
    for item in logging.getLogger().handlers:
        item.flush()

    content = log_file.read_text(encoding="utf-8")
    assert "leak-me" not in content
    assert MASK in content


def test_configure_logging_reuses_single_file_handler(
    isolated_logging: None, tmp_path: Path
) -> None:
    """重复调用不应重复挂载文件 handler，更换路径时应替换旧 handler。"""
    log_module._CONFIGURED = False
    log_module._FILE_HANDLER = None

    first = tmp_path / "a.log"
    second = tmp_path / "b.log"
    configure_logging(to_file=str(first))
    configure_logging(to_file=str(first))
    configure_logging(to_file=str(second))

    root = logging.getLogger()
    ours = [
        handler
        for handler in root.handlers
        if isinstance(handler, logging.FileHandler)
        and Path(handler.baseFilename).name in {"a.log", "b.log"}
    ]
    assert len(ours) == 1
    assert Path(ours[0].baseFilename).name == "b.log"
