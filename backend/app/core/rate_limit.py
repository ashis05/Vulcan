"""Small in-memory sliding-window limiter (the API runs as a single worker)."""

import time
from collections import deque


class RateLimiter:
    def __init__(self, max_calls: int, window_seconds: float) -> None:
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self._calls: dict[str, deque[float]] = {}
        self._last_sweep = 0.0

    def allow(self, key: str, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        self._sweep(current, cutoff)
        calls = self._calls.setdefault(key, deque())
        while calls and calls[0] <= cutoff:
            calls.popleft()
        if len(calls) >= self.max_calls:
            return False
        calls.append(current)
        return True

    def _sweep(self, current: float, cutoff: float) -> None:
        if current - self._last_sweep < self.window_seconds:
            return
        self._last_sweep = current
        self._calls = {key: calls for key, calls in self._calls.items() if calls[-1] > cutoff}
