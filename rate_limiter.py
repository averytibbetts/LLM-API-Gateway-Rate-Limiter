"""
Rate limiter for an LLM API gateway.

server.py calls RateLimiter.check() before every request. Each
(client_id, endpoint) pair gets its own limit, using one of two policies:

    policy_a  sliding window: at most `limit` requests in the last `window_ms`
    policy_b  token bucket: a bucket of `capacity` tokens that refills at
              `refill_rate` tokens per second; every request costs one token

check() and stats() can be called from several threads at the same time, so
all the shared data is protected by one lock.
"""

import sys
import time
import threading
from collections import deque
from typing import Dict, Tuple, TypedDict

Key = Tuple[str, str]
Decision = Tuple[bool, int, int]


class StatsDict(TypedDict):
    strategy: str
    total_allowed: int
    total_rejected: int
    active_keys: int


class RateLimiter:
    def __init__(self, strategy: str = "policy_a"):
        if strategy not in ("policy_a", "policy_b"):
            raise ValueError(f"Unknown strategy: {strategy}")

        self.strategy = strategy
        self._lock = threading.Lock()

        # State for each (client_id, endpoint) pair:
        #   policy_a -> a deque with the times (in ms) of its recent accepted requests
        #   policy_b -> a dict like {"tokens": 2.5, "last_refill": 1234.0}
        self._state: Dict[Key, object] = {}

        self._total_allowed = 0
        self._total_rejected = 0

    def check(
        self,
        client_id: str,
        endpoint: str,
        limit: int,
        window_ms: int,
        capacity: int,
        refill_rate: float,
    ) -> Decision:
        """
        Run the configured policy and return (allowed, remaining, reset_after_ms).

        Policy A uses: limit, window_ms
        Policy B uses: capacity, refill_rate

        remaining:
            Remaining capacity after the current decision.

        reset_after_ms:
            Milliseconds until capacity becomes available again.
        """
        # Only one thread can be inside this block at a time. Without the
        # lock, two threads could both see the last free slot and both take
        # it, or two counter updates could overwrite each other.
        with self._lock:
            if self.strategy == "policy_a":
                result = self.policy_a_limit(client_id, endpoint, limit, window_ms)
            else:
                result = self.policy_b_limit(client_id, endpoint, capacity, refill_rate)

            if result[0]:
                self._total_allowed += 1
            else:
                self._total_rejected += 1

            return result

    def policy_a_limit(
        self,
        client_id: str,
        endpoint: str,
        limit: int,
        window_ms: int,
    ) -> Decision:
        """
        Policy A:
        For each (client_id, endpoint), allow at most `limit` requests during
        the most recent `window_ms` milliseconds.
        """
        now = self._now_ms()
        key = (client_id, endpoint)

        if key not in self._state:
            self._state[key] = deque()
        request_times = self._state[key]  # oldest request first

        # 1. Forget requests that are now older than the window.
        while request_times and now - request_times[0] >= window_ms:
            request_times.popleft()

        # 2. Accept the request if the window still has room. Rejected
        #    requests are not saved, so they don't use up the limit.
        if len(request_times) < limit:
            request_times.append(now)
            allowed = True
            remaining = limit - len(request_times)
        else:
            allowed = False
            remaining = 0

        # 3. A slot frees up when the oldest request leaves the window.
        #    int() drops any fraction of a millisecond.
        reset_after_ms = int(request_times[0] + window_ms - now)

        return allowed, remaining, reset_after_ms

    def policy_b_limit(
        self,
        client_id: str,
        endpoint: str,
        capacity: int,
        refill_rate: float,
    ) -> Decision:
        """
        Policy B:
        For each (client_id, endpoint), maintain a request budget with maximum
        size `capacity`. The budget increases over time at `refill_rate` units
        per second, up to `capacity`. Each accepted request consumes 1 unit.
        """
        now = self._now_ms()
        key = (client_id, endpoint)

        if key not in self._state:
            self._state[key] = {"tokens": capacity, "last_refill": now}  # starts full
        bucket = self._state[key]

        # 1. Add the tokens earned since the last refill. Fractions are kept
        #    (0.6 of a token stays 0.6), but the bucket can't go over capacity.
        seconds_passed = (now - bucket["last_refill"]) / 1000
        new_tokens = bucket["tokens"] + seconds_passed * refill_rate
        bucket["tokens"] = min(capacity, new_tokens)
        bucket["last_refill"] = now

        # 2. If there is at least one whole token, spend it.
        if bucket["tokens"] >= 1:
            bucket["tokens"] -= 1
            remaining = int(bucket["tokens"])  # only whole tokens count
            return True, remaining, 0

        # 3. Rejected, and nothing is spent. Work out how long until the
        #    bucket has one whole token again.
        if refill_rate == 0:
            # The bucket never refills, so return a huge number that means
            # "never" (the README allows any non-negative number here).
            return False, 0, sys.maxsize

        missing = 1 - bucket["tokens"]
        reset_after_ms = int(missing / refill_rate * 1000)
        return False, 0, reset_after_ms

    def stats(self) -> StatsDict:
        """
        Return aggregate limiter statistics.

        active_keys counts tracked (client_id, endpoint) entries for the active
        policy state.
        """
        with self._lock:
            return {
                "strategy": self.strategy,
                "total_allowed": self._total_allowed,
                "total_rejected": self._total_rejected,
                "active_keys": len(self._state),
            }

    def _now_ms(self) -> float:
        # time.monotonic() only ever moves forward. The normal clock
        # (time.time()) can jump when the computer's time is changed,
        # which could wrongly expire a window or refill a bucket.
        return time.monotonic() * 1000
