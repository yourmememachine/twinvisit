"""Small in-memory rate limiter (standard library only).

Sliding-window counters keyed by (scope, key). Limits can be tuned
with environment variables: TWINVISIT_RL_<SCOPE>_MAX overrides the
per-scope maximum. Counters live in the single server process, which
matches the supported one-worker deployment (see README).

One worker is not one thread: the server's threadpool runs many
requests at once, and every public function here mutates the shared
counters — appending a hit, pruning a bucket, sweeping dead ones.
All of that happens under one lock, so a check and the append it
justifies can never interleave with another thread's sweep or
append. The private helpers below assume the lock is already held;
only the public entry points take it.
"""
import os
import threading
import time
from collections import defaultdict, deque

_lock = threading.Lock()

_hits: dict = defaultdict(deque)

# The widest window each scope has ever been read or written
# with. A bucket is provably dead once its newest hit is older
# than that window — no future read of the scope can see it —
# and the sweep below uses exactly that test, so a bucket whose
# scope's window is unknown is kept. That is the note()-only
# trap: a scope fed only by note() WITHOUT window_seconds never
# becomes sweepable and its buckets accumulate for the process's
# life, so note() callers should pass the window their hits()
# reads use.
_scope_windows: dict = {}

# Writes between sweeps: eviction is amortised, a few buckets at
# a time over the process's life, never a scan per call.
_SWEEP_EVERY = 128
_writes_since_sweep = 0

# Cardinality bound: past this many buckets a sweep is forced
# (still growth-amortised, see _count_write) instead of waiting
# for the regular write cadence.
_MAX_BUCKETS = 20000
_size_at_last_sweep = 0


def _remember_window(scope: str, window_seconds: float) -> None:
    if window_seconds > _scope_windows.get(scope, 0):
        _scope_windows[scope] = window_seconds


def _sweep(now: float) -> None:
    global _writes_since_sweep, _size_at_last_sweep
    _writes_since_sweep = 0
    stale = [
        skey
        for skey, bucket in _hits.items()
        if _scope_windows.get(skey[0]) is not None
        and (not bucket or bucket[-1] <= now - _scope_windows[skey[0]])
    ]
    for skey in stale:
        _hits.pop(skey, None)
    _size_at_last_sweep = len(_hits)


def _count_write(now: float) -> None:
    global _writes_since_sweep
    _writes_since_sweep += 1
    if _writes_since_sweep >= _SWEEP_EVERY:
        _sweep(now)
    elif (len(_hits) > _MAX_BUCKETS
            and len(_hits) - _size_at_last_sweep >= _SWEEP_EVERY):
        # Over the cardinality bound: sweep now rather than at
        # the regular cadence. The growth condition keeps a
        # flood of fresh (unsweepable) buckets from turning every
        # write into a full scan — at most one forced sweep per
        # _SWEEP_EVERY net new buckets.
        _sweep(now)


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
    with _lock:
        bucket = _hits.get((scope, key))
        if bucket is None:
            return 0
        _remember_window(scope, window_seconds)
        _prune(bucket, window_seconds, time.monotonic())
        if not bucket:
            _hits.pop((scope, key), None)
            return 0
        return len(bucket)


def note(scope: str, key: str,
         window_seconds: float | None = None) -> None:
    """Record one hit in a (scope, key) bucket.

    Pass window_seconds (the window hits() will read this scope
    with) whenever it is known: remembering it is what makes the
    bucket sweepable once stale. Without it, a note()-only scope
    has no known window and its buckets are kept indefinitely."""
    with _lock:
        if window_seconds is not None:
            _remember_window(scope, window_seconds)
        now = time.monotonic()
        _hits[(scope, key)].append(now)
        _count_write(now)


def allow(scope: str, key: str, default_max: int, window_seconds: float) -> bool:
    with _lock:
        limit = _max_for(scope, default_max)
        now = time.monotonic()
        _remember_window(scope, window_seconds)
        _count_write(now)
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
    global _writes_since_sweep, _size_at_last_sweep
    with _lock:
        _hits.clear()
        _scope_windows.clear()
        _writes_since_sweep = 0
        _size_at_last_sweep = 0


def clear(scope: str, key: str) -> None:
    """Forget one (scope, key) bucket entirely. Used when the
    event the bucket guards against has been resolved by a
    stronger proof (e.g. a completed email step-up clears the
    sign-in failure count that triggered it)."""
    with _lock:
        _hits.pop((scope, key), None)
