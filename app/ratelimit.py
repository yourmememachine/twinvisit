"""Small in-memory rate limiter (standard library only).

Sliding-window counters keyed by (scope, key). Limits can be tuned
with environment variables: TWINVISIT_RL_<SCOPE>_MAX overrides the
per-scope maximum. Counters live in the single server process, which
matches the supported one-worker deployment (see README).
"""
import os
import time
from collections import defaultdict, deque

_hits: dict = defaultdict(deque)


def _max_for(scope: str, default: int) -> int:
    raw = os.environ.get(f"TWINVISIT_RL_{scope.upper()}_MAX")
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


def limit_for(scope: str, default: int) -> int:
    """The effective maximum for a scope (env override or default)."""
    return _max_for(scope, default)


def _prune(bucket, window_seconds: float, now: float) -> None:
    cutoff = now - window_seconds
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()


def hits(scope: str, key: str, window_seconds: float) -> int:
    """How many hits a (scope, key) bucket holds in the window,
    WITHOUT recording a new one. Lets a caller check a counter that
    only some outcomes should feed (e.g. failed sign-ins only).

    A read must not create state: the login route peeks at the
    failure counter for every attempt, keyed by the submitted
    email, so a read that materialised a bucket would grow this
    dict by one entry per distinct address anyone ever typed —
    forever. Unknown keys read as zero and stay unknown, and a
    bucket that prunes to empty is dropped for the same reason."""
    bucket = _hits.get((scope, key))
    if bucket is None:
        return 0
    _prune(bucket, window_seconds, time.monotonic())
    if not bucket:
        _hits.pop((scope, key), None)
        return 0
    return len(bucket)


def note(scope: str, key: str) -> None:
    """Record one hit in a (scope, key) bucket."""
    _hits[(scope, key)].append(time.monotonic())


def allow(scope: str, key: str, default_max: int, window_seconds: float) -> bool:
    limit = _max_for(scope, default_max)
    now = time.monotonic()
    bucket = _hits.get((scope, key))
    if bucket is None:
        bucket = _hits[(scope, key)]
    _prune(bucket, window_seconds, now)
    if len(bucket) >= limit:
        if not bucket:
            # Refused by a zero limit with nothing recorded: do
            # not leave the empty bucket behind either.
            _hits.pop((scope, key), None)
        return False
    bucket.append(now)
    return True


def reset() -> None:
    _hits.clear()


def clear(scope: str, key: str) -> None:
    """Forget one (scope, key) bucket entirely. Used when the
    event the bucket guards against has been resolved by a
    stronger proof (e.g. a completed email step-up clears the
    sign-in failure count that triggered it)."""
    _hits.pop((scope, key), None)
