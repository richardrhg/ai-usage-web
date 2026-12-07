from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable

from .config import Settings


class SlidingWindowLimiter:
    """記憶體內的滑動視窗計數器：同一個 key 在 window_seconds 內最多 max_events 次。

    只在單一行程內有效。本服務以單一 uvicorn worker 執行（背景輪詢也在同一行程），
    所以不需要外部儲存；若日後改成多 worker，要換成共用儲存。
    max_events <= 0 代表停用（永遠放行）。
    """

    def __init__(
        self,
        max_events: int,
        window_seconds: int,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self.max_keys = max(1, max_keys)
        self._clock = clock
        self._events: OrderedDict[str, deque[float]] = OrderedDict()

    def retry_after(self, key: str) -> int:
        """回傳 0 表示現在可以繼續；否則是還要等的秒數。"""
        if self.max_events <= 0:
            return 0
        queue = self._events.get(key)
        if queue is None:
            return 0
        now = self._clock()
        cutoff = now - self.window_seconds
        while queue and queue[0] <= cutoff:
            queue.popleft()
        if not queue:
            del self._events[key]
            return 0
        if len(queue) < self.max_events:
            return 0
        return max(1, math.ceil(queue[0] + self.window_seconds - now))

    def hit(self, key: str) -> None:
        if self.max_events <= 0:
            return
        now = self._clock()
        queue = self._events.get(key)
        if queue is None:
            if len(self._events) >= self.max_keys:
                self._evict(now)
            queue = self._events[key] = deque()
        else:
            self._events.move_to_end(key)
        queue.append(now)
        while len(queue) > self.max_events:
            queue.popleft()

    def reset(self, key: str) -> None:
        self._events.pop(key, None)

    def _evict(self, now: float) -> None:
        # 先清掉整個視窗都過期的 key；還是滿的話丟掉最久沒動的，確保記憶體有上限。
        cutoff = now - self.window_seconds
        for stale in [k for k, q in self._events.items() if not q or q[-1] <= cutoff]:
            del self._events[stale]
        while len(self._events) >= self.max_keys:
            self._events.popitem(last=False)


# 同一個來源 IP 可能是 NAT 或反向代理後面的好幾個人，所以 IP 的門檻放得比單一帳號寬。
LOGIN_PER_IP_MULTIPLIER = 3


@dataclass
class AuthRateLimiter:
    login_by_username: SlidingWindowLimiter
    login_by_ip: SlidingWindowLimiter
    register_by_ip: SlidingWindowLimiter

    @classmethod
    def from_settings(cls, settings: Settings) -> "AuthRateLimiter":
        return cls(
            login_by_username=SlidingWindowLimiter(
                settings.login_max_failures, settings.login_failure_window_seconds
            ),
            login_by_ip=SlidingWindowLimiter(
                settings.login_max_failures * LOGIN_PER_IP_MULTIPLIER,
                settings.login_failure_window_seconds,
            ),
            register_by_ip=SlidingWindowLimiter(
                settings.register_max_attempts, settings.register_window_seconds
            ),
        )
