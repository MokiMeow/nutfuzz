import hashlib
import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path


SCRIPT = Path(__file__).with_name("summarize-coverage.py")
REPORT = runpy.run_path(str(SCRIPT))
HEADER = ",".join(REPORT["FIELDS"])


class Fixture:
    def __init__(self, *rows):
        self.content = "\n".join((HEADER, *rows))

    def open(self, **options):
        return io.StringIO(self.content, newline=options["newline"])


class CoverageReportTests(unittest.TestCase):
    def test_checked_in_data_has_complete_pairs(self):
        timings = REPORT["read_timings"](REPORT["RESULTS"])
        audit = REPORT["summarize_pairs"](timings)
        self.assertEqual(set(audit), {"dense", "empty", "loop", "medium", "short"})
        self.assertTrue(all(row.pairs == 15 and row.seeds == 3 for row in audit.values()))
        self.assertGreater(audit["dense"].slower, 0)

    def test_pairing_and_seed_weighting(self):
        fixture = Fixture(
            "dense,42,12,11,100,0,2,1",
            "dense,42,12,11,100,1,20,5",
            "dense,42,12,11,100,2,15,30",
            "dense,10,12,9,100,0,1,2",
            "dense,10,12,9,100,1,2,4",
            "dense,10,12,9,100,2,1,1",
        )
        audit = REPORT["summarize_pairs"](REPORT["read_timings"](fixture))
        row = audit["dense"]
        self.assertEqual((row.seeds, row.pairs), (2, 6))
        self.assertEqual((row.faster, row.tied, row.slower), (2, 1, 3))
        self.assertEqual(row.median_ratio, Decimal("1.25"))
        self.assertEqual(row.seed_mad, Decimal("0.75"))

    def test_unequal_sample_sets_fail(self):
        fixture = Fixture(
            "dense,42,12,11,100,0,2,1",
            "dense,42,12,11,100,1,2,1",
            "dense,10,12,11,100,0,2,1",
        )
        timings = REPORT["read_timings"](fixture)
        with self.assertRaisesRegex(ValueError, "incomplete or unequal sample set"):
            REPORT["summarize_pairs"](timings)

    def test_different_seed_sets_fail(self):
        fixture = Fixture(
            "dense,42,12,11,100,0,2,1",
            "loop,10,12,11,100,0,2,1",
        )
        timings = REPORT["read_timings"](fixture)
        with self.assertRaisesRegex(ValueError, "seed set differs"):
            REPORT["summarize_pairs"](timings)

    def test_changed_workload_settings_fail(self):
        fixture = Fixture(
            "dense,42,12,11,100,0,2,1",
            "dense,42,12,11,50,1,2,1",
        )
        with self.assertRaisesRegex(ValueError, "workload settings changed"):
            REPORT["read_timings"](fixture)

    def test_independent_regression_comparison(self):
        read = REPORT["read_timings"]
        compare = REPORT["compare_recordings"]
        baseline = read(Fixture(
            "dense,42,12,11,100,0,100,10",
            "dense,42,12,11,100,1,100,30",
        ))
        candidate = read(Fixture(
            "dense,42,12,11,100,0,100,50",
            "dense,42,12,11,100,1,100,10",
        ))
        old, new, changes = compare(baseline, candidate, False)
        self.assertEqual((old, new, changes["dense"].percent), (2, 2, Decimal(50)))

    def test_unequal_trials_are_opt_in_and_must_be_complete(self):
        read = REPORT["read_timings"]
        compare = REPORT["compare_recordings"]
        first = "dense,42,12,11,100,0,100,10"
        baseline = read(Fixture(first))
        candidate = read(Fixture(first, "dense,42,12,11,100,1,100,20"))
        with self.assertRaisesRegex(ValueError, "trial counts differ"):
            compare(baseline, candidate, False)
        old, new, changes = compare(baseline, candidate, True)
        self.assertEqual((old, new, changes["dense"].percent), (1, 2, Decimal(50)))
        incomplete = read(Fixture(first, "dense,42,12,11,100,2,100,20"))
        with self.assertRaisesRegex(ValueError, "incomplete or unequal sample set"):
            compare(baseline, incomplete, True)

    def test_comparison_requires_compatible_settings(self):
        read = REPORT["read_timings"]
        baseline = read(Fixture("dense,42,12,11,100,0,100,10"))
        candidate = read(Fixture("dense,42,12,11,50,0,100,10"))
        with self.assertRaisesRegex(ValueError, "trace or run settings differ"):
            REPORT["compare_recordings"](baseline, candidate, False)

    def test_threshold_equality_uses_exact_rational_statistics(self):
        read = REPORT["read_timings"]
        baseline = read(Fixture(
            "dense,0,12,11,100,0,100,7",
            "dense,1,12,11,100,0,100,70",
        ))
        candidate = read(Fixture(
            "dense,0,12,11,100,0,100,6",
            "dense,1,12,11,100,0,100,87",
        ))
        _, _, changes = REPORT["compare_recordings"](baseline, candidate, False)
        self.assertEqual(changes["dense"].percent, Fraction(5))
        self.assertEqual(changes["dense"].seeds[0], Fraction(-100, 7))
        self.assertEqual(changes["dense"].seeds[1], Fraction(170, 7))

    def test_extreme_timing_exponent_rejected_before_exact_arithmetic(self):
        fixture = Fixture("dense,0,12,11,100,0,100,1e999999999")
        with self.assertRaisesRegex(ValueError, "invalid timing row"):
            REPORT["read_timings"](fixture)

    def test_bom_and_quoted_csv_header_preserve_the_exact_receipt_hash(self):
        plain = f"{HEADER}\ndense,42,12,11,100,0,100,10\n"
        quoted_header = ",".join(f'"{field}"' for field in REPORT["FIELDS"])
        spreadsheet = f'{quoted_header}\r\n"dense",42,12,11,100,0,100,10\r\n'
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.csv"
            candidate = Path(directory) / "candidate.csv"
            baseline.write_bytes(plain.encode("utf-8"))
            candidate_bytes = spreadsheet.encode("utf-8-sig")
            candidate.write_bytes(candidate_bytes)
            result = subprocess.run([
                sys.executable, str(SCRIPT), "--compare", str(baseline), str(candidate),
                "--json", "--max-regression-percent", "0",
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["candidate_sha256"], hashlib.sha256(candidate_bytes).hexdigest())
            self.assertEqual(receipt["workloads"][0]["time_change_percent_fraction"], "0/1")

    def test_even_trial_midpoint_keeps_precision_beyond_decimal_context(self):
        read = REPORT["read_timings"]
        baseline = read(Fixture(
            "dense,0,12,11,100,0,100,1",
            "dense,0,12,11,100,1,100,1",
        ))
        candidate = read(Fixture(
            "dense,0,12,11,100,0,100,1.00000000000000000000000000003",
            "dense,0,12,11,100,1,100,1.00000000000000000000000000001",
        ))
        _, _, changes = REPORT["compare_recordings"](baseline, candidate, False)
        self.assertEqual(changes["dense"].percent, Fraction(2, 10**27))

    def test_gate_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.csv"
            candidate = Path(directory) / "candidate.csv"
            with baseline.open("w", encoding="utf-8", newline="") as stream:
                stream.write(Fixture("dense,42,12,11,100,0,100,10").content)
            with candidate.open("w", encoding="utf-8", newline="") as stream:
                stream.write(Fixture("dense,42,12,11,100,0,100,11").content)
            command = [sys.executable, str(SCRIPT), "--compare", str(baseline), str(candidate)]
            for limit, status in (("10", 0), ("9", 3)):
                report = subprocess.run(
                    [*command, "--max-regression-percent", limit],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(report.returncode, status, report.stderr)
                self.assertIn("+10.00%", report.stdout)

    def test_json_receipt_binds_exact_bytes_and_preserves_failed_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.csv"
            candidate = Path(directory) / "candidate.csv"
            baseline.write_bytes((HEADER + "\r\ndense,42,12,11,100,0,100,10\r\n").encode())
            candidate.write_bytes((HEADER + "\ndense,42,12,11,100,0,100,10.001\n").encode())
            command = [sys.executable, str(SCRIPT), "--compare", str(baseline), str(candidate),
                       "--json", "--max-regression-percent", "0.0009"]
            report = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(report.returncode, 3, report.stderr)
            receipt = json.loads(report.stdout)
            self.assertEqual(receipt["schema_version"], 2)
            self.assertEqual(receipt["baseline_sha256"], hashlib.sha256(baseline.read_bytes()).hexdigest())
            self.assertEqual(receipt["candidate_sha256"], hashlib.sha256(candidate.read_bytes()).hexdigest())
            self.assertFalse(receipt["passed"])
            self.assertEqual(receipt["max_regression_percent"], "0.0009")
            row, = receipt["workloads"]
            self.assertEqual(Decimal(row["time_change_percent"]), Decimal("0.01"))
            self.assertEqual(row["time_change_percent_fraction"], "1/100")
            self.assertTrue(row["over_limit"])

    def test_seed_gate_detects_regression_hidden_by_workload_median(self):
        with tempfile.TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.csv"
            candidate = Path(directory) / "candidate.csv"
            for path, timings in ((baseline, (10, 10, 10)), (candidate, (9, 9, 30))):
                rows = [f"dense,{seed},12,11,100,0,100,{time}" for seed, time in enumerate(timings)]
                with path.open("w", encoding="utf-8", newline="") as stream:
                    stream.write(Fixture(*rows).content)
            command = [sys.executable, str(SCRIPT), "--compare", str(baseline), str(candidate),
                       "--json", "--max-regression-percent", "0", "--max-seed-regression-percent", "50"]
            report = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(report.returncode, 3, report.stderr)
            receipt = json.loads(report.stdout)
            row, = receipt["workloads"]
            self.assertEqual(Decimal(row["time_change_percent"]), Decimal("-10"))
            self.assertFalse(row["over_limit"])
            self.assertEqual(receipt["max_seed_regression_percent"], "50")
            failures = [result for result in row["seeds"] if result["over_limit"]]
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["seed"], "2")
            self.assertEqual(Decimal(failures[0]["time_change_percent"]), Decimal("200"))

    def test_manifest_comparison_checks_hashes_and_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = Path(directory) / "recording.csv"
            baseline = Path(directory) / "baseline.json"
            candidate = Path(directory) / "candidate.json"
            recording.write_bytes((HEADER + "\ndense,42,12,11,100,0,100,10\n").encode())
            digest = hashlib.sha256(recording.read_bytes()).hexdigest()
            manifest = {
                "schema_version": 1,
                "recording_sha256": digest,
                "environment": {
                    "host_profile": "isolated-synthetic-x86-64",
                    "compiler": "rust-test",
                    "benchmark_profile": "coverage-recorder",
                },
            }
            baseline.write_text(json.dumps(manifest), encoding="utf-8", newline="")
            candidate.write_text(json.dumps(manifest), encoding="utf-8-sig", newline="")
            command = [sys.executable, str(SCRIPT), "--compare", str(recording), str(recording),
                       "--manifest", str(baseline), str(candidate), "--json"]
            matched = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(matched.returncode, 0, matched.stderr)
            self.assertEqual(json.loads(matched.stdout)["environment"], manifest["environment"])

            manifest["environment"]["compiler"] = "different-compiler"
            candidate.write_text(json.dumps(manifest), encoding="utf-8", newline="")
            mismatch = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
            self.assertIn("manifest environments differ", mismatch.stderr)
            self.assertEqual(mismatch.stdout, "")

            manifest["recording_sha256"] = "0" * 64
            candidate.write_text(json.dumps(manifest), encoding="utf-8", newline="")
            stale = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(stale.returncode, 1, stale.stderr)
            self.assertIn("candidate manifest SHA-256 does not match", stale.stderr)

    def test_receipt_keeps_adjacent_64_bit_seeds_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            recording = Path(directory) / "recording.csv"
            fixture = Fixture(
                "dense,9007199254740992,12,11,100,0,100,10",
                "dense,9007199254740993,12,11,100,0,100,10",
                "dense,18446744073709551615,12,11,100,0,100,10",
            )
            recording.write_bytes(fixture.content.encode("utf-8"))
            command = [sys.executable, str(SCRIPT), "--compare", str(recording), str(recording), "--json"]
            report = subprocess.run(command, capture_output=True, text=True, check=True)
            receipt = json.loads(report.stdout)
            self.assertEqual(
                [row["seed"] for row in receipt["workloads"][0]["seeds"]],
                ["9007199254740992", "9007199254740993", "18446744073709551615"],
            )


if __name__ == "__main__":
    unittest.main()
