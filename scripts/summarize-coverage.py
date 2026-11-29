#!/usr/bin/env python3
"""Summarize the checked-in synthetic recorder timings offline."""

import argparse
import csv
import hashlib
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, DecimalException, InvalidOperation
from fractions import Fraction
from itertools import chain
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


def measurable_decimal(value):
    if not value.is_finite():
        return False
    parts = value.as_tuple()
    # Bound the integer sizes needed for exact ratio arithmetic.
    return len(parts.digits) <= 128 and abs(parts.exponent) <= 128


@dataclass
class TrialGroup:
    settings: tuple
    samples: dict


def hash_lines(lines, digest):
    for line in lines:
        digest.update(line.encode("utf-8"))
        yield line


def read_timings(source, digest=None):
    timings = defaultdict(dict)
    with source.open(encoding="utf-8", newline="") as stream:
        lines = stream if digest is None else hash_lines(stream, digest)
        # Hash the original first line before removing its optional UTF-8 signature.
        first_line = next(lines, "")
        if first_line.startswith("\ufeff"):
            first_line = first_line[1:]
        rows = csv.reader(chain((first_line,), lines), strict=True)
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
                or not all(measurable_decimal(value) and value > 0 for value in (dense, adaptive))
            ):
                raise ValueError(f"line {rows.line_num}: invalid timing row")
            config = (hits, edges, runs)
            group = timings[workload].get(seed)
            if group is None:
                group = timings[workload][seed] = TrialGroup(config, {})
            if sample in group.samples:
                raise ValueError(f"line {rows.line_num}: duplicate workload, seed and sample")
            if group.settings != config:
                raise ValueError(f"line {rows.line_num}: workload settings changed within a seed")
            group.samples[sample] = (dense, adaptive)
    if not timings:
        raise ValueError("coverage CSV has no timing samples")
    return timings


def print_medians(timings):
    print(
        f"{'Workload':<10} {'Samples':>7} {'Dense ns/cycle':>15}"
        f" {'Adaptive ns/cycle':>18} {'Dense/adaptive':>15}"
    )
    for workload, by_seed in sorted(timings.items()):
        samples = [pair for group in by_seed.values() for pair in group.samples.values()]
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


def validate_grid(timings):
    first_workload = next(iter(timings.values()))
    expected_seeds = set(first_workload)
    sample_count = len(next(iter(first_workload.values())).samples)
    expected_samples = set(range(sample_count))
    for workload, by_seed in sorted(timings.items()):
        if set(by_seed) != expected_seeds:
            raise ValueError(f"{workload}: seed set differs from other workloads")
        for seed, group in sorted(by_seed.items()):
            if set(group.samples) != expected_samples:
                raise ValueError(f"{workload}, seed {seed}: incomplete or unequal sample set")
    return sample_count


def summarize_pairs(timings):
    validate_grid(timings)
    summary = {}

    for workload, by_seed in sorted(timings.items()):
        ratios_by_seed = []
        faster = tied = slower = 0
        for group in by_seed.values():
            ratios = []
            for dense, adaptive in group.samples.values():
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


@dataclass(frozen=True)
class WorkloadChange:
    percent: Fraction
    seeds: dict


def adaptive_median(group):
    # Ordering is exact on finite Decimal inputs. Only the middle values
    # need rational conversion so an even-sized midpoint stays exact.
    values = sorted(adaptive for _, adaptive in group.samples.values())
    middle = len(values) // 2
    upper = Fraction(values[middle])
    if len(values) % 2:
        return upper
    return (Fraction(values[middle - 1]) + upper) / 2


def compare_recordings(baseline, candidate, allow_unequal_samples):
    baseline_count = validate_grid(baseline)
    candidate_count = validate_grid(candidate)
    if baseline_count != candidate_count and not allow_unequal_samples:
        raise ValueError("trial counts differ; use --allow-unequal-samples to compare complete grids")
    if set(baseline) != set(candidate):
        raise ValueError("workload sets differ between recordings")

    percentages = {}
    for workload, old_groups in sorted(baseline.items()):
        new_groups = candidate[workload]
        if set(old_groups) != set(new_groups):
            raise ValueError(f"{workload}: seed sets differ between recordings")
        seed_changes = {}
        for seed, old in sorted(old_groups.items()):
            new = new_groups[seed]
            if old.settings != new.settings:
                raise ValueError(f"{workload}, seed {seed}: trace or run settings differ")
            old_median = adaptive_median(old)
            new_median = adaptive_median(new)
            seed_changes[seed] = (new_median / old_median - 1) * 100
        percentages[workload] = WorkloadChange(median(seed_changes.values()), seed_changes)
    return baseline_count, candidate_count, percentages


def regression_limit(text):
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("expected a nonnegative percentage") from error
    if not measurable_decimal(value) or value < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative percentage with at most 128 digits")
    return value


def unique_json_object(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError("duplicate manifest field")
        obj[key] = value
    return obj


def read_manifest(path, role, digest):
    with path.open(encoding="utf-8-sig") as stream:
        manifest = json.load(stream, object_pairs_hook=unique_json_object)
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1):
        raise ValueError(f"{role} manifest requires schema_version 1")

    recorded = manifest.get("recording_sha256")
    if not isinstance(recorded, str) or re.fullmatch("[0-9a-f]{64}", recorded) is None:
        raise ValueError(f"{role} manifest requires a lowercase SHA-256 digest")
    if recorded != digest:
        raise ValueError(f"{role} manifest SHA-256 does not match its recording")

    environment = manifest.get("environment")
    if (not isinstance(environment, dict)
            or set(environment) != {"host_profile", "compiler", "benchmark_profile"}
            or any(not isinstance(value, str) or not value.strip() for value in environment.values())):
        raise ValueError(f"{role} manifest requires host_profile, compiler, and benchmark_profile")
    return environment


def display_percent(value):
    return Decimal(value.numerator) / Decimal(value.denominator)


def exact_percent(value):
    return f"{value.numerator}/{value.denominator}"


def run_comparison(args):
    baseline_path, candidate_path = args.compare
    hash_inputs = args.json or args.manifest is not None
    baseline_hash = hashlib.sha256() if hash_inputs else None
    candidate_hash = hashlib.sha256() if hash_inputs else None
    baseline = read_timings(baseline_path, baseline_hash)
    candidate = read_timings(candidate_path, candidate_hash)
    environment = None
    if args.manifest is not None:
        baseline_manifest, candidate_manifest = args.manifest
        environment = read_manifest(baseline_manifest, "baseline", baseline_hash.hexdigest())
        if environment != read_manifest(candidate_manifest, "candidate", candidate_hash.hexdigest()):
            raise ValueError("manifest environments differ between recordings")
    old_count, new_count, changes = compare_recordings(
        baseline, candidate, args.allow_unequal_samples
    )
    limit = args.max_regression_percent
    seed_limit = args.max_seed_regression_percent
    exact_limit = Fraction(limit) if limit is not None else None
    exact_seed_limit = Fraction(seed_limit) if seed_limit is not None else None
    failures = {
        name for name, change in changes.items()
        if exact_limit is not None and change.percent > exact_limit
    }
    failing_seeds = {
        (name, seed) for name, change in changes.items()
        for seed, percent in change.seeds.items()
        if exact_seed_limit is not None and percent > exact_seed_limit
    }
    failed = bool(failures or failing_seeds)
    if args.json:
        print(json.dumps({
            "schema_version": 2,
            "baseline_sha256": baseline_hash.hexdigest(),
            "candidate_sha256": candidate_hash.hexdigest(),
            "baseline_trials_per_seed": old_count,
            "candidate_trials_per_seed": new_count,
            "max_regression_percent": str(limit) if limit is not None else None,
            "max_seed_regression_percent": str(seed_limit) if seed_limit is not None else None,
            "environment": environment,
            "passed": not failed if limit is not None or seed_limit is not None else None,
            "workloads": [
                {
                    "name": name,
                    "time_change_percent": str(display_percent(change.percent)),
                    "time_change_percent_fraction": exact_percent(change.percent),
                    "over_limit": name in failures if limit is not None else None,
                    "seeds": [
                        {
                            "seed": str(seed),
                            "time_change_percent": str(display_percent(percent)),
                            "time_change_percent_fraction": exact_percent(percent),
                            "over_limit": (
                                (name, seed) in failing_seeds if seed_limit is not None else None
                            ),
                        }
                        for seed, percent in change.seeds.items()
                    ],
                }
                for name, change in changes.items()
            ],
        }, indent=2))
    else:
        print(f"Adaptive recorder change ({old_count} baseline and {new_count} candidate trials per seed)")
        print(f"{'Workload':<10} {'Time change':>15}")
        for workload, change in changes.items():
            result = " FAIL" if workload in failures else ""
            print(f"{workload:<10} {display_percent(change.percent):>+14,.2f}%{result}")
            for seed, percent in change.seeds.items():
                if (workload, seed) in failing_seeds:
                    print(f"  seed {seed}: {display_percent(percent):+,.2f}% FAIL")
    return 3 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--paired", action="store_true", help="audit paired trials by seed")
    mode.add_argument("--compare", type=Path, nargs=2, metavar=("BASELINE", "CANDIDATE"),
                      help="compare independent recordings of the same workloads")
    parser.add_argument("--allow-unequal-samples", action="store_true",
                        help="allow different complete trial counts between recordings")
    parser.add_argument("--max-regression-percent", type=regression_limit,
                        help="fail when any workload slows down by more than this percentage")
    parser.add_argument("--max-seed-regression-percent", type=regression_limit,
                        help="fail when any individual seed exceeds this slowdown")
    parser.add_argument("--json", action="store_true",
                        help="write a machine-readable comparison receipt with input hashes")
    parser.add_argument("--manifest", type=Path, nargs=2, metavar=("BASELINE_JSON", "CANDIDATE_JSON"),
                        help="require matching recording digests and benchmark environment labels")
    args = parser.parse_args()
    if args.compare is None and (
        args.allow_unequal_samples or args.max_regression_percent is not None
        or args.max_seed_regression_percent is not None or args.json or args.manifest is not None
    ):
        parser.error("comparison controls require --compare")
    try:
        if args.compare is not None:
            return run_comparison(args)
        timings = read_timings(RESULTS)
        summary = summarize_pairs(timings) if args.paired else None
    except (OSError, UnicodeError, ValueError, csv.Error, DecimalException) as error:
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
