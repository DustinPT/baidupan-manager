"""时间工具。

全系统统一使用 UTC 时间，数据库中以 naive UTC 存储，对外接口按需转换为
Unix 时间戳（秒），避免跨时区歧义。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def utcnow() -> datetime:
    """返回当前 UTC 时间（naive，便于 SQLite 存储与比较）。"""
    return datetime.now(UTC).replace(tzinfo=None)


def epoch_seconds(value: datetime) -> int:
    """将 naive UTC 时间转换为 Unix 时间戳（秒）。"""
    return int(value.replace(tzinfo=UTC).timestamp())


def from_epoch(seconds: int | float) -> datetime:
    """将 Unix 时间戳（秒）转换为 naive UTC 时间。"""
    return datetime.fromtimestamp(float(seconds), tz=UTC).replace(tzinfo=None)


def minutes_from_now(minutes: int) -> datetime:
    """返回当前时间往后若干分钟的 UTC 时间。"""
    return utcnow() + timedelta(minutes=minutes)


def seconds_from_now(seconds: int) -> datetime:
    """返回当前时间往后若干秒的 UTC 时间。"""
    return utcnow() + timedelta(seconds=seconds)
