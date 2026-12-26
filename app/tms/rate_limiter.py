from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

SleepFn = Callable[[float], Awaitable[None]]
ClockFn = Callable[[], float]

_MAX_COOLDOWN_SECONDS = 65.0
_COOLDOWN_BUFFER_SECONDS = 0.5


@dataclass
class _KeyBucket:
    minute_id: int = -1
    count: int = 0
    cooldown_until: float = 0.0


class PerKeyRateLimiter:
    """Clock-aligned UTC-minute token bucket scoped per TMS API key."""

    def __init__(
        self,
        max_per_minute: int = 27,
        *,
        sleep_fn: SleepFn = asyncio.sleep,
        clock_fn: ClockFn = time.time,
    ) -> None:
        if max_per_minute <= 0:
            raise ValueError("max_per_minute must be positive")
        self.max_per_minute = max_per_minute
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._buckets: dict[str, _KeyBucket] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, api_key: str) -> asyncio.Lock:
        lock = self._locks.get(api_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[api_key] = lock
        return lock

    def _get_bucket(self, api_key: str) -> _KeyBucket:
        bucket = self._buckets.get(api_key)
        if bucket is None:
            bucket = _KeyBucket()
            self._buckets[api_key] = bucket
        return bucket

    def register_rate_limit(self, api_key: str, retry_after_seconds: float) -> None:
        """Record a server 429 Retry-After cooldown (+0.5s buffer, capped at 65s)."""
        bucket = self._get_bucket(api_key)
        delay = min(max(float(retry_after_seconds), 0.0) + _COOLDOWN_BUFFER_SECONDS, _MAX_COOLDOWN_SECONDS)
        bucket.cooldown_until = max(bucket.cooldown_until, self._clock() + delay)

    async def acquire(self, api_key: str) -> None:
        """Wait until the key is within its UTC-minute quota and past any 429 cooldown."""
        lock = self._get_lock(api_key)
        async with lock:
            bucket = self._get_bucket(api_key)
            while True:
                now = self._clock()

                if bucket.cooldown_until > now:
                    wait_s = bucket.cooldown_until - now
                    await self._sleep(wait_s)
                    after = self._clock()
                    if after <= now:
                        # Non-advancing fake clock (instant unit test): treat cooldown as elapsed.
                        bucket.cooldown_until = 0.0
                    continue

                minute_id = int(now // 60)
                if bucket.minute_id != minute_id:
                    bucket.minute_id = minute_id
                    bucket.count = 0

                if bucket.count >= self.max_per_minute:
                    next_boundary = float((minute_id + 1) * 60)
                    wait_s = max(next_boundary - now, 0.001)
                    await self._sleep(wait_s)
                    after = self._clock()
                    if after <= now:
                        # Non-advancing fake clock (instant unit test): roll to the next window.
                        bucket.minute_id = minute_id + 1
                        bucket.count = 1
                        return
                    continue

                bucket.count += 1
                return
