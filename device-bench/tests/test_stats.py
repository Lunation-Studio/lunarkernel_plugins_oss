# SPDX-License-Identifier: Apache-2.0
"""Tests for independent bootstrap comparisons."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import random
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.schema import create_db
from device_bench.stats import bootstrap_diff_ci, compare


class StatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.serial = 0

    def database(
        self, values: list[float], *, name: str = "power_avg_mw",
        unit: str = "mW", better: str | None = "lower",
        statuses: list[str] | None = None,
    ) -> Path:
        self.serial += 1
        path = self.root / f"{self.serial}.sqlite"
        with closing(create_db(path)) as db:
            db.execute("INSERT INTO runs(id, label, stock) VALUES (?, ?, ?)", (1, "test", 0))
            for rep, value in enumerate(values, 1):
                status = statuses[rep - 1] if statuses else "ok"
                db.execute("""
                    INSERT INTO iterations(id, run_id, scenario, kind, rep, start_ns, end_ns, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (rep, 1, "S4", "scroll", rep, 0, 1000000000, status))
                db.execute("""
                    INSERT INTO metrics(iteration_id, name, value, unit, better)
                    VALUES (?, ?, ?, ?, ?)
                """, (rep, name, value, unit, better))
            db.commit()
        return path

    def test_median_difference_and_relative_difference(self) -> None:
        a = self.database([1, 3, 5, 7])
        b = self.database([9, 11, 13, 15])
        result, = compare(a, b)
        self.assertEqual((result.a_median, result.b_median, result.diff), (4, 12, 8))
        self.assertEqual(result.rel_diff, 2)
        self.assertEqual((result.n_a, result.n_b), (4, 4))

    def test_ci_covers_known_location_shift(self) -> None:
        low, high = bootstrap_diff_ci([1, 2, 3, 4, 5], [11, 12, 13, 14, 15])
        self.assertLessEqual(low, 10)
        self.assertGreaterEqual(high, 10)
        self.assertGreater(low, 0)
        self.assertEqual(bootstrap_diff_ci([2] * 3, [7] * 3), (5, 5))

    def test_seed_reproducible_and_global_rng_untouched(self) -> None:
        state = random.getstate()
        args = ([0, 2, 7, 10], [1, 8, 11, 25])
        first = bootstrap_diff_ci(*args, seed=19, iters=701)
        self.assertEqual(first, bootstrap_diff_ci(*args, seed=19, iters=701))
        self.assertEqual(state, random.getstate())

    def test_aa_noise_suppresses_small_change(self) -> None:
        a = self.database([0, 0, 0])
        b = self.database([5, 5, 5])
        aa = self.database([-100, 0, 100])
        ab, = compare(a, b)
        calibration, = compare(a, aa)
        calibrated, = compare(a, b, aa)
        self.assertEqual(ab.verdict, "worse")
        self.assertEqual(calibrated.noise, max(
            abs(calibration.diff - calibration.ci_low),
            abs(calibration.ci_high - calibration.diff),
        ))
        self.assertEqual(calibrated.verdict, "same")
        self.assertGreater(calibrated.noise, abs(calibrated.diff))

    def test_better_direction_and_same(self) -> None:
        for better, av, bv, expected in (
            ("higher", 10, 20, "better"), ("higher", 20, 10, "worse"),
            ("lower", 10, 20, "worse"), ("lower", 20, 10, "better"),
            ("lower", 10, 10, "same"), (None, 10, 20, "n/a"),
        ):
            with self.subTest(better=better, av=av, bv=bv):
                a = self.database([av] * 3, better=better)
                b = self.database([bv] * 3, better=better)
                result, = compare(a, b)
                self.assertEqual(result.verdict, expected)

    def test_small_samples_only_report_numbers(self) -> None:
        for na, nb in ((2, 3), (3, 2), (1, 1)):
            with self.subTest(na=na, nb=nb):
                result, = compare(self.database([10] * na), self.database([20] * nb))
                self.assertEqual(result.verdict, "n/a")
                self.assertEqual(result.diff, 10)

    def test_incomplete_aa_is_not_zero_noise(self) -> None:
        a, b, aa = self.database([10] * 3), self.database([20] * 3), self.database([10] * 2)
        result, = compare(a, b, aa)
        self.assertIsNone(result.noise)
        self.assertEqual(result.verdict, "n/a")

    def test_zero_baseline_has_no_relative_difference(self) -> None:
        result, = compare(self.database([0] * 3), self.database([1] * 3))
        self.assertIsNone(result.rel_diff)
        self.assertEqual(result.verdict, "worse")

    def test_failed_and_void_iterations_are_excluded(self) -> None:
        a = self.database([10, 10, 10, 9999, -9999],
                          statuses=["ok", "ok", "ok", "failed", "void"])
        result, = compare(a, self.database([20] * 3))
        self.assertEqual((result.n_a, result.a_median), (3, 10))

    def test_unmatched_metrics_are_reported_without_verdict(self) -> None:
        results = compare(self.database([1] * 3),
                          self.database([2] * 3, name="launch_ms", unit="ms"))
        self.assertEqual(len(results), 2)
        self.assertTrue(all(row.verdict == "n/a" and row.diff is None for row in results))

    def test_incompatible_units_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            compare(self.database([1] * 3), self.database([2] * 3, unit="W"))

    def test_ci_touching_zero_and_noise_equality_are_not_significant(self) -> None:
        a = self.database([0] * 3)
        touching, = compare(a, self.database([0, 1, 1]))
        self.assertEqual(touching.ci_low, 0)
        self.assertEqual(touching.verdict, "same")
        equal_noise, = compare(a, self.database([100] * 3), self.database([-100, 0, 100]))
        self.assertEqual(abs(equal_noise.diff), equal_noise.noise)
        self.assertEqual(equal_noise.verdict, "same")

    def test_negative_baseline_uses_absolute_denominator(self) -> None:
        result, = compare(self.database([-10] * 3), self.database([-5] * 3))
        self.assertEqual(result.rel_diff, 0.5)

    def test_invalid_bootstrap_input(self) -> None:
        for a, b in (([], [1]), ([1], []), ([float("nan")], [1]), ([1], [float("inf")])):
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                bootstrap_diff_ci(a, b)
        for kwargs in ({"iters": 0}, {"level": 0}, {"level": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                bootstrap_diff_ci([1], [2], **kwargs)


if __name__ == "__main__":
    unittest.main()
