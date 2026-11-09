"""
feed/ratelimit.py — token-bucket rate limiter.

Dhan enforces one option-chain request per 3 seconds.  A single shared
TokenBucket instance per feed ensures this is respected even if multiple
threads try to call the API concurrently: only one token is available at a
time, and callers block until the bucket refills.
"""
from __future__ import annotations
import threading
import time


class TokenBucket:
    """Thread-safe token bucket: at most `capacity` tokens, refilling at
    `rate` tokens/second.  `wait_and_acquire()` blocks until a token is
    available; `try_acquire()` returns False immediately if the bucket is empty.
    """

    def __init__(self, rate: float, capacity: float = 1.0) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self._rate = rate          # tokens per second
        self._capacity = capacity
        self._tokens = capacity    # start full
        self._last = time.monotonic()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    def _refill(self) -> None:
        now = time.monotonic()
        delta = now - self._last
        self._tokens = min(self._capacity, self._tokens + delta * self._rate)
        self._last = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        """Non-blocking acquire.  Returns True if a token was granted."""
        with self._lock:
            self._refill()
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False

    def wait_and_acquire(self, tokens: float = 1.0, poll_interval: float = 0.05) -> None:
        """Block until a token is available, then consume it."""
        while True:
            with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                # how long until enough tokens refill
                wait = (tokens - self._tokens) / self._rate
            time.sleep(min(wait, poll_interval))

    @property
    def rate(self) -> float:
        return self._rate


# ---------------------------------------------------------------------------
# Shared singleton for the Dhan feed (1 req / 3 s)
# ---------------------------------------------------------------------------
DHAN_LIMITER: TokenBucket = TokenBucket(rate=1.0 / 3.0)
