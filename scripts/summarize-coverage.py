#!/usr/bin/env python3
"""Summarize the checked-in synthetic recorder timings offline."""

import csv
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median

RESULTS = Path(__file__).resolve().parents[1] / "bench/results/2026-11-07-coverage.csv"
FIELDS = [
    "workload",
    "seed",
    "hits",
    "edges",
    "runs",
    "sample",
    "dense_ns_per_run",
    "sparse_ns_per_run",
]


def read_timings(source):
    timings = defaultdict(list)
    seen = set()
    with source.open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        if next(rows, None) != FIELDS:
            raise ValueError("unexpected coverage CSV header")
        for row in rows:
            try:
                workload, seed, hits, edges, runs, sample, dense, adaptive = row
                seed, hits, edges, runs, sample = map(
                    int, (seed, hits, edges, runs, sample)
                )
                dense, adaptive = Decimal(dense), Decimal(adaptive)
            except (InvalidOperation, ValueError) as error:
                raise ValueError(f"line {rows.line_num}: invalid timing row") from error
            key = (workload, seed, sample)
            if (
                not workload.isascii()
                or not workload.isalnum()
                or min(seed, hits, edges, sample) < 0
                or edges > hits
                or runs <= 0
                or not all(value.is_finite() and value > 0 for value in (dense, adaptive))
            ):
                raise ValueError(f"line {rows.line_num}: invalid timing row")
            if key in seen:
                raise ValueError(f"line {rows.line_num}: duplicate workload, seed and sample")
            seen.add(key)
            timings[workload].append((dense, adaptive))
    if not timings:
        raise ValueError("coverage CSV has no timing samples")
    return timings


def main():
    try:
        timings = read_timings(RESULTS)
    except (OSError, UnicodeError, ValueError, csv.Error) as error:
        print(f"Coverage summary failed: {error}", file=sys.stderr)
        return 1

    print(f"Recorded synthetic coverage timings ({RESULTS.name})")
    print(
        f"{'Workload':<10} {'Samples':>7} {'Dense ns/cycle':>15}"
        f" {'Adaptive ns/cycle':>18} {'Dense/adaptive':>15}"
    )
    for workload, samples in sorted(timings.items()):
        baseline, improved = map(median, zip(*samples))
        print(
            f"{workload:<10} {len(samples):>7} {baseline:>15,.2f} {improved:>18,.2f}"
            f" {baseline / improved:>14,.2f}x"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
