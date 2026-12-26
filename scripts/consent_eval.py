#!/usr/bin/env python3
"""Measure the consent word check on real recordings before enforcing.

CSV columns: file,phrase,said  (said = yes if the speaker really
read that phrase, no if they said something else). Needs the ASR venv.
"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import consent  # noqa: E402


def interval(errors: int, total: int) -> str:
    """95% Wilson interval."""
    if not total:
        return "no samples"
    p, z = errors / total, 1.96
    d = 1 + z * z / total
    mid = p + z * z / (2 * total)
    half = z * ((p * (1 - p) + z * z / (4 * total)) / total) ** 0.5
    return (f"{errors}/{total} = {p:.1%} (95% CI {max(0, mid - half) / d:.1%}"
            f" to {(mid + half) / d:.1%})")


def main(sheet: str) -> int:
    counts = {"yes": [0, 0], "no": [0, 0]}  # [errors, total]
    base = Path(sheet).parent
    for row in csv.DictReader(open(sheet, encoding="utf-8")):
        said = row["said"].strip().lower()
        status, score = consent.check((base / row["file"]).read_bytes(), row["phrase"])
        if status == "unchecked":
            print("recognizer unavailable on", row["file"])
            return 2
        counts[said][0] += (status == "matched") != (said == "yes")
        counts[said][1] += 1
        print(row["file"], said, status, score)
    for said, label in (("yes", "false rejects"), ("no", "false accepts")):
        errors, total = counts[said]
        print(f"{label}: {interval(errors, total)}")
    errors, total = counts["yes"]
    ready = total >= 100 and errors / total <= 0.02
    print("ready to enforce" if ready else
          "NOT ready: want 100+ honest recordings with at most 2% rejected")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
