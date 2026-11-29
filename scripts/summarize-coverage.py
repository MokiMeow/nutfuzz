#!/usr/bin/env python3
"""Summarize the checked-in synthetic recorder timings offline."""

import argparse
import csv
import sys
from collections import defaultdict
from dataclasses import dataclass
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
    timings = defaultdict(lambda: defaultdict(dict))
    settings = {}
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
            if (
                not workload.isascii()
                or not workload.isalnum()
                or min(seed, hits, edges, sample) < 0
                or edges > hits
                or runs <= 0
                or not all(value.is_finite() and value > 0 for value in (dense, adaptive))
            ):
                raise ValueError(f"line {rows.line_num}: invalid timing row")
            samples = timings[workload][seed]
            if sample in samples:
                raise ValueError(f"line {rows.line_num}: duplicate workload, seed and sample")
            config = (hits, edges, runs)
            if settings.setdefault((workload, seed), config) != config:
                raise ValueError(f"line {rows.line_num}: workload settings changed within a seed")
            samples[sample] = (dense, adaptive)
    if not timings:
        raise ValueError("coverage CSV has no timing samples")
    return timings


def print_medians(timings):
    print(
        f"{'Workload':<10} {'Samples':>7} {'Dense ns/cycle':>15}"
        f" {'Adaptive ns/cycle':>18} {'Dense/adaptive':>15}"
    )
    for workload, by_seed in sorted(timings.items()):
        samples = [pair for runs in by_seed.values() for pair in runs.values()]
        baseline, improved = map(median, zip(*samples))
        print(
            f"{workload:<10} {len(samples):>7} {baseline:>15,.2f} {improved:>18,.2f}"
            f" {baseline / improved:>14,.2f}x"
        )


@dataclass(frozen=True)
class PairedStats:
    seeds: int
    pairs: int
    faster: int
    tied: int
    slower: int
    median_ratio: Decimal
    seed_mad: Decimal


def summarize_pairs(timings):
    first_workload = next(iter(timings.values()))
    expected_seeds = set(first_workload)
    sample_count = len(next(iter(first_workload.values())))
    expected_samples = set(range(sample_count))
    summary = {}

    for workload, by_seed in sorted(timings.items()):
        if set(by_seed) != expected_seeds:
            raise ValueError(f"{workload}: seed set differs from other workloads")
        ratios_by_seed = []
        faster = tied = slower = 0
        for seed, samples in sorted(by_seed.items()):
            if set(samples) != expected_samples:
                raise ValueError(f"{workload}, seed {seed}: incomplete or unequal sample set")
            ratios = []
            for dense, adaptive in samples.values():
                faster += adaptive < dense
                tied += adaptive == dense
                slower += adaptive > dense
                ratios.append(dense / adaptive)
            ratios_by_seed.append(median(ratios))

        center = median(ratios_by_seed)
        summary[workload] = PairedStats(
            len(by_seed), faster + tied + slower, faster, tied, slower, center,
            median(abs(ratio - center) for ratio in ratios_by_seed),
        )
    return summary


def print_audit(summary):
    print(
        f"{'Workload':<10} {'Seeds':>5} {'Pairs':>5} {'Faster':>6} {'Tied':>5}"
        f" {'Slower':>6} {'Median ratio':>12} {'Seed MAD':>10}"
    )
    for workload, row in summary.items():
        print(
            f"{workload:<10} {row.seeds:>5} {row.pairs:>5} {row.faster:>6} {row.tied:>5}"
            f" {row.slower:>6} {row.median_ratio:>11,.2f}x {row.seed_mad:>10,.2f}"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paired", action="store_true", help="audit paired trials by seed")
    args = parser.parse_args()
    try:
        timings = read_timings(RESULTS)
        summary = summarize_pairs(timings) if args.paired else None
    except (OSError, UnicodeError, ValueError, csv.Error) as error:
        print(f"Coverage summary failed: {error}", file=sys.stderr)
        return 1

    print(f"Recorded synthetic coverage timings ({RESULTS.name})")
    if summary is None:
        print_medians(timings)
    else:
        print_audit(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
