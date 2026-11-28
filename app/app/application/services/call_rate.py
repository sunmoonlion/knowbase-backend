"""每分钟调用数封顶（进程内计数）。工具与页面各用各的一份，分开计。"""

from __future__ import annotations

import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self.expirations: deque[tuple[float, str]] = deque()
        self.calls: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        while self.expirations and now - self.expirations[0][0] > 60:
            _, expired = self.expirations.popleft()
            prior = self.calls[expired]
            prior.popleft()
            if not prior:
                del self.calls[expired]
        if self.per_minute <= 0:
            return False
        q = self.calls[key]
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        self.expirations.append((now, key))
        return True
