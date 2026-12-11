# SPDX-License-Identifier: Apache-2.0
"""Report integration tests using hand-built contract databases."""

from __future__ import annotations

from contextlib import closing
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.schema import create_db
from device_bench.report import build_report


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        if importlib.util.find_spec("matplotlib") is None:
            self.skipTest("matplotlib is unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def database(self, name: str, scale: float) -> Path:
        out = self.root / name
        out.mkdir()
        with closing(create_db(out / "data.sqlite")) as db:
            db.execute("INSERT INTO runs(id, label, stock) VALUES (?, ?, ?)", (1, name, 0))
            db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                       ("raw_meta", json.dumps({"display": {"refresh_hz": 120}})))
            iteration_id = 0
            for scenario, kind in (("S1", "launch_cold"), ("S3", "retention"), ("S4", "scroll")):
                for rep in range(1, 4):
                    iteration_id += 1
                    iid = iteration_id
                    db.execute("""
                        INSERT INTO iterations
                        (id, run_id, scenario, kind, rep, start_ns, end_ns, status, package)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (iid, 1, scenario, kind, rep, 1000000000, 4000000000,
                          "ok", "com.android.settings"))
                    for ts, power, skin in ((1000000000, 200, 30), (2500000000, 250, 31),
                                            (4000000000, 220, 32)):
                        db.executemany("""
                            INSERT INTO series(iteration_id, ts_ns, signal, value) VALUES (?, ?, ?, ?)
                        """, [(iid, ts, "power_mw", power * scale),
                              (iid, ts, "temp_skin_c", skin),
                              (iid, ts, "cpu_maxfreq_c0", 1600000)])
                    db.execute("INSERT INTO metrics VALUES (?, ?, ?, ?, ?)",
                               (iid, "power_avg_mw", 225 * scale + rep, "mW", "lower"))
                    db.executemany("INSERT INTO cpufreq_residency VALUES (?, ?, ?, ?)",
                                   [(iid, 0, 384000, 1000000000),
                                    (iid, 0, 1600000, 2000000000)])
                    if kind == "scroll":
                        for frame, duration in enumerate((8, 16, 25)):
                            db.execute("""
                                INSERT INTO frames VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (iid, "com.android.settings#0", "com.android.settings",
                                  1000000000 + frame * 20000000, 8333333,
                                  1000000000 + frame * 20000000, duration * 1000000,
                                  "None", "On-time Present"))
                        db.executemany("INSERT INTO metrics VALUES (?, ?, ?, ?, ?)", [
                            (iid, "frame_p95_ms", 24 * scale + rep / 10, "ms", "lower"),
                            (iid, "energy_per_frame_mj", 2 * scale + rep / 10, "mJ", "lower"),
                        ])
                    elif kind == "launch_cold":
                        db.execute("INSERT INTO launches VALUES (?, ?, ?, ?, ?)",
                                   (iid, "com.android.settings", "cold", 100 * scale + rep, "trace"))
                    else:
                        db.executemany("INSERT INTO retention VALUES (?, ?, ?, ?)",
                                       [(iid, step, f"app.{step}", min(step, 2)) for step in range(1, 4)])
            db.execute("""
                INSERT INTO iterations
                (id, run_id, scenario, kind, rep, start_ns, end_ns, status, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (99, 1, "S4", "scroll", 4, 1, 2, "void", "too hot | <limit>"))
            db.execute("INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
                       (1, "Optional lmk table unavailable"))
            db.commit()
        return out

    def assert_images(self, out: Path, report: Path) -> None:
        text = report.read_text(encoding="utf-8")
        names = re.findall(r"!\[Figure\]\(([^)]+\.png)\)", text)
        self.assertEqual(set(names), {
            "timeseries-00.png", "timeseries-01.png", "timeseries-02.png",
            "frame-cdf-00.png", "frame-cdf-01.png", "frame-cdf-02.png",
            "launch-boxplot.png", "retention.png", "cpufreq-residency.png", "efficiency.png",
        })
        for name in names:
            path = report.parent / name
            self.assertTrue(path.resolve().is_relative_to((out / "report").resolve()))
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"), name)
            self.assertGreater(len(data), 200, name)

    def test_comparison_report_has_summary_all_pngs_and_notes(self) -> None:
        a, b = self.database("A", 1), self.database("B", 1.2)
        report = build_report(b, compare=a)
        self.assertEqual(report, b / "report" / "report.md")
        text = report.read_text(encoding="utf-8")
        self.assertIn("| Scenario | Metric | Unit | A median | B median | B - A |", text)
        self.assertIn("95% CI", text)
        self.assertIn("power_avg_mw", text)
        self.assertIn("worse", text)
        self.assertIn("Optional lmk table unavailable", text)
        self.assertIn("too hot \\| &lt;limit&gt;", text)
        self.assert_images(b, report)

    def test_single_run_and_aa_report(self) -> None:
        a, b, aa = self.database("A", 1), self.database("B", 1.2), self.database("AA", 1.02)
        report = build_report(b)
        self.assertIn("| Median | P90 | n |", report.read_text(encoding="utf-8"))
        self.assert_images(b, report)
        report = build_report(b, compare=a, aa=aa)
        self.assertIn("A/A calibration", report.read_text(encoding="utf-8"))
        self.assert_images(b, report)

    def test_aa_requires_comparison(self) -> None:
        b = self.database("B", 1)
        with self.assertRaises(ValueError):
            build_report(b, aa=b)


if __name__ == "__main__":
    unittest.main()
