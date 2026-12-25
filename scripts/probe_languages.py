#!/usr/bin/env python3
"""Ask a RUNNING server the same thing in every language and time it.

Usage: probe_languages.py http://127.0.0.1:8000 > probe.tsv
Uses Maya's demo routes; the per-address hourly limits still apply.
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import languages  # noqa: E402


def post(base, path, body):
    request = urllib.request.Request(
        base + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "x-demo-token": "language-probe-0000000001"})
    start = time.monotonic()
    with urllib.request.urlopen(request, timeout=60) as reply:
        return json.load(reply), int((time.monotonic() - start) * 1000)


def main(base: str) -> None:
    print("language\tchat_ms\tsource\tlooks_english\tvoice\tanswer")
    for code in (x if isinstance(x, str) else x[0] for x in languages.LANGUAGES):
        chat, ms = post(base, "/api/demo/chat",
                        {"question": "hello", "spoken_language": code})
        voice, _ = post(base, "/api/demo/voice",
                        {"text": chat["answer"][:500], "language": code})
        print(code, ms, chat["source"],
              languages.looks_english(chat["answer"]) and not code.startswith("en"),
              voice.get("status"), chat["answer"][:80], sep="\t", flush=True)


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/"))
