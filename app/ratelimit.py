"""Small in-memory rate limiter (standard library only).

Sliding-window counters keyed by (scope, key). Limits can be tuned
with environment variables: CLONEMELIVE_RL_<SCOPE>_MAX overrides the
per-scope maximum. Counters live in the single server process, which
matches the supported one-worker deployment (see README).
"""
import os
import time
from collections import defaultdict, deque

_hits: dict = defaultdict(deque)


def _max_for(scope: str, default: int) -> int:
    raw = os.environ.get(f"CLONEMELIVE_RL_{scope.upper()}_MAX")
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def allow(scope: str, key: str, default_max: int, window_seconds: float) -> bool:
    limit = _max_for(scope, default_max)
    now = time.monotonic()
    bucket = _hits[(scope, key)]
    cutoff = now - window_seconds
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def reset() -> None:
    _hits.clear()
