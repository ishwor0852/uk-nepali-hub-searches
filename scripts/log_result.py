#!/usr/bin/env python3
"""Adds one line per search to results.csv, from the searches' saved output.

Usage: python scripts/log_result.py events=out/events.txt businesses=out/businesses.txt
Only counts are written, never names. The daily commit also keeps the schedule alive:
GitHub turns off schedules in public repositories after 60 days without activity.
"""
import csv
import os
import re
import sys
from datetime import datetime, timezone

FIELDS = ["date_utc", "search", "result", "received", "inserted", "duplicates", "rejected"]


def main() -> int:
    path = "results.csv"
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(FIELDS)
        for arg in sys.argv[1:]:
            kind, _, src = arg.partition("=")
            text = open(src, encoding="utf-8", errors="replace").read() if os.path.exists(src) else ""
            n = {k: (re.findall(rf'"{k}": (\d+)', text) or [""])[-1] for k in FIELDS[3:]}
            saved = n["received"] != "" and '"ok": true' in text
            row = [datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), kind, "saved" if saved else "failed",
                   *(n[k] if saved else "" for k in FIELDS[3:])]
            w.writerow(row)
            print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
