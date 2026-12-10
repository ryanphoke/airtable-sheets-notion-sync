"""Client-side rate limiting and retries.

Airtable allows 5 requests/second per base and answers 429 (then a mandatory
30 s back-off) when exceeded. Google Sheets allows 60 write requests/minute per
user per project. Each adapter gets a token bucket sized under its limit, and
every call goes through `with_retries`, which backs off on 429 / 5xx / network
errors and honours Retry-After.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Callable, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_NETWORK_ERRORS = {"ConnectionError", "Timeout", "ReadTimeout", "ConnectTimeout", "ChunkedEncodingError"}


class RetryableHTTPError(Exception):
    def __init__(self, status: int, message: str = "", retry_after: float | None = None):
        super().__init__(f"HTTP {status}: {message}" if message else f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class RateLimiter:
    """Token bucket: `rate` requests per `per` seconds, bursting up to `burst`."""

    def __init__(
        self,
        rate: float,
        per: float = 1.0,
        *,
        burst: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if rate <= 0 or per <= 0:
            raise ValueError("rate and per must be positive")
        self.capacity = float(burst if burst is not None else rate)
        self.fill_rate = rate / per
        self.tokens = self.capacity
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self.waited = 0.0  # total seconds spent throttled, for reporting

    def acquire(self, tokens: float = 1.0) -> None:
        while True:
            now = self._clock()
            self.tokens = min(self.capacity, self.tokens + (now - self._updated) * self.fill_rate)
            self._updated = now
            # Tolerance: after sleeping exactly the computed wait, float rounding can
            # leave 0.9999999 tokens, and an endless series of tiny waits.
            if self.tokens >= tokens - 1e-9:
                self.tokens = max(0.0, self.tokens - tokens)
                return
            wait = (tokens - self.tokens) / self.fill_rate
            self.waited += wait
            self._sleep(wait)


def status_of(exc: BaseException) -> int | None:
    if isinstance(exc, RetryableHTTPError):
        return exc.status
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int):
        return code
    code = getattr(exc, "code", None)  # gspread.APIError
    return code if isinstance(code, int) else None


def is_retryable(exc: BaseException) -> bool:
    if type(exc).__name__ in _NETWORK_ERRORS:
        return True
    return status_of(exc) in RETRYABLE_STATUS


def _retry_after(exc: BaseException) -> float | None:
    if isinstance(exc, RetryableHTTPError) and exc.retry_after is not None:
        return exc.retry_after
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    value = headers.get("Retry-After") if hasattr(headers, "get") else None
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def with_retries(
    fn: Callable[[], T],
    *,
    attempts: int = 6,
    base_delay: float = 1.0,
    max_delay: float = 64.0,
    sleep: Callable[[float], None] = time.sleep,
    retryable: Callable[[BaseException], bool] = is_retryable,
    what: str = "request",
) -> T:
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - classified below
            if attempt == attempts or not retryable(exc):
                raise
            delay = _retry_after(exc)
            if delay is None:
                delay = min(max_delay, base_delay * 2 ** (attempt - 1))
                delay += random.uniform(0, delay * 0.1)  # jitter
            log.warning("%s failed (%s); retry %d/%d in %.1fs", what, exc, attempt, attempts - 1, delay)
            sleep(delay)
    raise AssertionError("unreachable")
