#!/usr/bin/env python3
"""Load smoke: concurrent read traffic must not stall the single
worker. Usage: python3 scripts/load_smoke.py https://twinvisit.com
[--workers 20] [--requests 100] [--p95-ms 3000]
Exits non-zero on any 5xx/connection error or p95 over budget.
Read-only endpoints only: no voice synthesis, no writes, no spend."""
import argparse, concurrent.futures, statistics, sys, time, urllib.request

PATHS = ["/health", "/api/build", "/", "/sw.js"]

def one(base, i):
    url = base.rstrip("/") + PATHS[i % len(PATHS)]
    start = time.time()
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                          "AppleWebKit/605.1.15 TwinVisitLoadSmoke"})
        with urllib.request.urlopen(req, timeout=10) as res:
            res.read()
            return res.status, (time.time() - start) * 1000
    except Exception as exc:
        return getattr(exc, "code", 0), (time.time() - start) * 1000

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("--workers", type=int, default=20)
    ap.add_argument("--requests", type=int, default=100)
    ap.add_argument("--p95-ms", type=float, default=3000)
    args = ap.parse_args()
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(lambda i: one(args.base, i), range(args.requests)))
    codes = [c for c, _ in results]
    times = sorted(t for _, t in results)
    p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
    bad = [c for c in codes if c >= 500 or c == 0]
    print(f"load-smoke: {len(results)} req, workers={args.workers}, "
          f"median={statistics.median(times):.0f}ms p95={p95:.0f}ms "
          f"max={times[-1]:.0f}ms errors={len(bad)}")
    if bad or p95 > args.p95_ms:
        print("FAIL load smoke")
        return 1
    print("PASS load smoke")
    return 0

if __name__ == "__main__":
    sys.exit(main())
