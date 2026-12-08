"""A token bucket per API key, kept in process memory.

Each key may burst up to its per-minute limit and then gets one request every
``60 / limit`` seconds. With several app processes each one keeps its own buckets, so the
real limit is the configured one times the number of processes; a shared store such as
Redis fixes that and is out of scope here.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass

from partner_api_kit.clock import Clock


@dataclass
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int


class RateLimiter:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, key_id: str, per_minute: int) -> Decision:
        now = self._clock.now().timestamp()
        rate = per_minute / 60.0
        with self._lock:
            tokens, last = self._buckets.get(key_id, (float(per_minute), now))
            tokens = min(float(per_minute), tokens + max(0.0, now - last) * rate)
            if tokens >= 1.0:
                tokens -= 1.0
                self._buckets[key_id] = (tokens, now)
                return Decision(True, per_minute, int(tokens), 0)
            self._buckets[key_id] = (tokens, now)
            wait = math.ceil((1.0 - tokens) / rate)
            return Decision(False, per_minute, 0, max(1, wait))
