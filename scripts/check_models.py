#!/usr/bin/env python3
"""Run in the VOICE venv before deploy: every torch file must load
with weights_only=True. Usage: check_models.py MODELS_DIR CACHE_DIR"""
import sys
from pathlib import Path

import torch


def main(models: str, cache: str) -> int:
    files = [*Path(models).rglob("*.pth"), *Path(cache).glob("*.pth")]
    if not any(f.name == "checkpoint.pth" for f in files):
        print("FAIL: no checkpoint.pth found under", models)
        return 1
    bad = 0
    for path in files:
        try:
            torch.load(path, map_location="cpu", weights_only=True)
            print("ok  ", path)
        except Exception as exc:
            bad += 1
            print("FAIL", path, type(exc).__name__)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
