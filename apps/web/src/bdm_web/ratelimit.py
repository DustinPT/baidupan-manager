"""轻量内存滑动窗口限流器（需求 3.1.1、4.5）。

V1 不依赖 Redis，使用进程内字典实现固定窗口计数即可满足单机部署需求。
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict


class SlidingWindowLimiter:
    """基于固定窗口计数的限流器。

    :param max_attempts: 窗口内允许的最大次数。
    :param window_seconds: 窗口时长（秒）。
    """

    def __init__(self, max_attempts: int, window_seconds: int) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> list[float]:
        threshold = now - self.window_seconds
        kept = [ts for ts in self._hits[key] if ts > threshold]
        self._hits[key] = kept
        return kept

    def allow(self, key: str) -> bool:
        """判断是否允许本次操作，允许则记录一次。"""
        now = time.monotonic()
        with self._lock:
            kept = self._prune(key, now)
            if len(kept) >= self.max_attempts:
                return False
            kept.append(now)
            return True

    def retry_after(self, key: str) -> int:
        """返回建议的重试等待秒数。"""
        now = time.monotonic()
        with self._lock:
            kept = self._prune(key, now)
            if not kept:
                return 0
            oldest = kept[0]
            remaining = self.window_seconds - (now - oldest)
            return max(0, int(remaining) + 1)

    def reset(self, key: str) -> None:
        """清空指定 key 的计数（例如登录成功后）。"""
        with self._lock:
            self._hits.pop(key, None)
