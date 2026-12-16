"""Retry policy: ``standard`` and ``adaptive`` modes.

Retried: network errors and timeouts, HTTP 429, 500, 502, 503 and 504 (never other 4xx), and
``409 IDEMPOTENCY_KEY_IN_USE`` (Corra DBaaS: ``idempotency_request_in_progress``) with the same
idempotency key. The wait before retry *n* is full-jitter exponential back-off,
``random(0, min(20, 0.5 * 2**n))`` seconds, and never shorter than the ``Retry-After`` (or the
problem's ``retry_after_seconds``) the service sent; a wait longer than 120 s raises the error at
once. A request that may have reached the service is retried only when it is safe to repeat
(``GET``/``HEAD``/``PUT``/``DELETE``, operations the contract marks ``x-corra-idempotent``, and
calls carrying an ``Idempotency-Key``); other changes are retried only when the service cannot
have acted on them (a refused connection, ``429``, ``503``).

``standard`` also keeps a retry quota per client (as botocore does), so that when a service is
down a busy process stops multiplying its own load: each retry spends tokens, each success
returns one.

``adaptive`` adds a client-side rate limiter that slows the client's own request rate when
the service throttles it, and speeds it up again as calls succeed (a simplified CUBIC, as in
botocore's adaptive mode). Use it for many parallel uploads from one process.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Callable, Optional

BASE_DELAY = 0.5
MAX_BACKOFF = 20.0
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
#: Statuses after which the service has not acted on the request.
NOT_PROCESSED_STATUSES = frozenset({429, 503})
THROTTLING_CODES = frozenset({"RATE_LIMITED", "rate_limited", "USAGE_THROTTLED", "SERVICE_BUSY",
                              "SEGMENT_PREVIEW_BUSY", "rate_limited_exceeded"})

#: 409 codes meaning "the first call with this idempotency key is still running".
IN_PROGRESS_CODES = frozenset({"IDEMPOTENCY_KEY_IN_USE", "idempotency_request_in_progress"})

QUOTA_CAPACITY = 500
RETRY_COST = 5
TIMEOUT_RETRY_COST = 10


class RetryQuota:
    """A token bucket of retries per client (thread-safe)."""

    def __init__(self, capacity: int = QUOTA_CAPACITY) -> None:
        self._capacity = capacity
        self._available = capacity
        self._lock = threading.Lock()

    @property
    def available(self) -> int:
        return self._available

    def acquire(self, timeout_error: bool) -> int:
        cost = TIMEOUT_RETRY_COST if timeout_error else RETRY_COST
        with self._lock:
            if self._available < cost:
                return 0
            self._available -= cost
            return cost

    def release(self, amount: int) -> None:
        with self._lock:
            self._available = min(self._capacity, self._available + amount)


class ClientRateLimiter:
    """Adaptive mode's client-side rate limiter (a token bucket whose rate follows CUBIC)."""

    MIN_RATE = 0.5
    BETA = 0.7
    SCALE = 0.4
    SMOOTH = 0.8

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._enabled = False
        self._fill_rate = self.MIN_RATE
        self._capacity = 1.0
        self._tokens = 1.0
        self._last_refill = clock()
        self._last_max_rate = 0.0
        self._last_throttle = clock()
        self._measured_rate = 0.0
        self._measure_bucket = int(clock() * 2)
        self._request_count = 0

    @property
    def rate(self) -> Optional[float]:
        return self._fill_rate if self._enabled else None

    def acquire(self) -> None:
        """Wait for a send token (no wait until the service has throttled this client)."""
        while True:
            with self._lock:
                if not self._enabled:
                    return
                self._refill()
                # A tolerance: after sleeping exactly the computed wait, float rounding can leave
                # 0.999999... tokens, and an ever-smaller wait would never advance a coarse clock.
                if self._tokens >= 1 - 1e-6:
                    self._tokens = max(0.0, self._tokens - 1)
                    return
                wait = max((1 - self._tokens) / self._fill_rate, 0.001)
            self._sleep(wait)

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._last_refill) * self._fill_rate)
        self._last_refill = now

    def _measure(self) -> None:
        now = self._clock()
        bucket = int(now * 2)
        self._request_count += 1
        if bucket > self._measure_bucket:
            current = self._request_count / ((bucket - self._measure_bucket) / 2)
            self._measured_rate = current * self.SMOOTH + self._measured_rate * (1 - self.SMOOTH)
            self._request_count = 0
            self._measure_bucket = bucket

    def update(self, throttled: bool) -> None:
        with self._lock:
            self._measure()
            now = self._clock()
            if throttled:
                rate = self._fill_rate if self._enabled else self._measured_rate or self.MIN_RATE * 2
                self._last_max_rate = rate
                self._last_throttle = now
                new_rate = rate * self.BETA
                self._enabled = True
            else:
                if not self._enabled:
                    return
                k = (self._last_max_rate * (1 - self.BETA) / self.SCALE) ** (1 / 3)
                new_rate = self.SCALE * ((now - self._last_throttle) - k) ** 3 + self._last_max_rate
                new_rate = min(new_rate, 2 * max(self._measured_rate, self.MIN_RATE))
            self._refill()
            self._fill_rate = max(new_rate, self.MIN_RATE)
            self._capacity = max(self._fill_rate, 1.0)
            self._tokens = min(self._tokens, self._capacity)


class RetryPolicy:
    """Decides whether and when to retry. One per client (shared by its threads)."""

    def __init__(self, mode: str = "standard", max_attempts: int = 5, max_retry_after: float = 120.0,
                 *, rng: Optional[random.Random] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.mode = mode
        self.max_attempts = max(1, int(max_attempts))
        self.max_retry_after = max_retry_after
        self.quota = RetryQuota()
        self.rate_limiter = ClientRateLimiter(clock=clock, sleep=sleep) if mode == "adaptive" else None
        self._rng = rng or random.Random()
        self.sleep = sleep

    def backoff(self, attempt: int) -> float:
        """Full-jitter delay before retry number ``attempt`` (1 = the first retry)."""
        return self._rng.uniform(0, min(MAX_BACKOFF, BASE_DELAY * (2 ** attempt)))

    def delay(self, attempt: int, retry_after: Optional[float]) -> Optional[float]:
        """Seconds to wait before retry ``attempt``, or None when the wait asked for is too long."""
        wait = self.backoff(attempt)
        if retry_after is not None:
            if retry_after > self.max_retry_after:
                return None
            wait = max(wait, retry_after)
        return wait

    def before_send(self) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.acquire()

    def after_response(self, throttled: bool) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.update(throttled)


def is_retryable_status(status: int, *, idempotent: bool) -> bool:
    if status not in RETRYABLE_STATUSES:
        return False
    return idempotent or status in NOT_PROCESSED_STATUSES


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Seconds from a ``Retry-After`` header (delta-seconds or an HTTP date)."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
        return max(0.0, seconds)
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime

    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:  # pragma: no cover
        return None
    return max(0.0, when.timestamp() - time.time())
