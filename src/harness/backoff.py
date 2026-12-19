"""Shared retry backoff: growing waits with jitter, capped, honouring Retry-After (Sim Hours harness tips)."""

from __future__ import annotations

import random
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any, Callable

DEFAULT_BASE_S = 1.0
DEFAULT_CAP_S = 30.0
RETRY_AFTER_CAP_S = 120.0


def parse_retry_after(value: Any) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into seconds, else None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        secs = float(text)
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def backoff_delay(
    attempt: int,
    *,
    base_s: float = DEFAULT_BASE_S,
    cap_s: float = DEFAULT_CAP_S,
    retry_after_s: float | None = None,
    rng: Callable[[], float] = random.random,
) -> float:
    """Delay before retry number `attempt` (1-based): base*2^(attempt-1) capped, plus up to 25 % jitter.

    A server Retry-After is respected as a floor (bounded by RETRY_AFTER_CAP_S); never returns 0.
    """
    n = max(1, int(attempt))
    core = min(cap_s, base_s * (2 ** (n - 1)))
    delay = core + core * 0.25 * rng()
    if retry_after_s is not None and retry_after_s > 0:
        delay = max(delay, min(float(retry_after_s), RETRY_AFTER_CAP_S))
    return max(0.05, delay)
