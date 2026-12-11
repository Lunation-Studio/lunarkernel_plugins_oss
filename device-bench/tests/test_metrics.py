# SPDX-License-Identifier: Apache-2.0
"""Check definitions using hand-written database rows."""

from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.metrics import compute_iteration_metrics, scenario_summary
from device_bench.schema import create_db


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.db = create_db(Path(":memory:"))
        self.db.execute("INSERT INTO runs(id, label, stock) VALUES (?, ?, ?)", (1, "test", 0))

    def tearDown(self):
        self.db.close()

    def iteration(self, kind="scroll", seconds=4, package="target", status="ok", rep=1):
        return self.db.execute(
            "INSERT INTO iterations(run_id, scenario, kind, rep, start_ns, end_ns, status, package) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "S4", kind, rep, 0, seconds * 1_000_000_000, status, package),
        ).lastrowid

    def frame(self, iteration, duration_ms, *, expected_ms=10, process="target",
              layer=None, jank=None, ts=0):
        self.db.execute(
            "INSERT INTO frames VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (iteration, layer, process, ts,
             None if expected_ms is None else round(expected_ms * 1e6),
             ts, round(duration_ms * 1e6), jank, None),
        )

    def series(self, iteration, signal, points):
        self.db.executemany(
            "INSERT INTO series VALUES (?, ?, ?, ?)",
            [(iteration, round(seconds * 1e9), signal, value) for seconds, value in points],
        )

    def values(self, iteration, meta=None):
        compute_iteration_metrics(self.db, iteration, meta or {})
        return dict(self.db.execute(
            "SELECT name, value FROM metrics WHERE iteration_id = ?", (iteration,)
        ))

    def test_frame_definitions_and_power_integration(self):
        i = self.iteration()
        for index, (duration, jank) in enumerate(zip(
            [10, 20, 30, 40], [None, "Buffer Stuffing", "", "App Deadline Missed"]
        )):
            self.frame(i, duration, jank=jank, ts=index * 100_000_000)
        self.frame(i, 999, process="other")
        self.frame(i, 999, ts=4_000_000_000)
        self.series(i, "power_mw", [(0, 1000), (1, 3000), (4, 1000)])
        values = self.values(i, {"display": {"refresh_hz": 100}})
        expected = {
            "fps": 1, "jank_pct": 25, "frame_p50_ms": 25, "frame_p90_ms": 37,
            "frame_p95_ms": 38.5, "frame_p99_ms": 39.7,
            "frames_over_2vsync": 2, "frames_over_3vsync": 1,
            "power_avg_mw": 2000, "energy_mj": 8000, "energy_per_frame_mj": 2000,
            "kills": 0, "stability_events": 0,
        }
        self.assertEqual(set(values), set(expected))
        for name, value in expected.items():
            self.assertAlmostEqual(values[name], value, msg=name)
        definitions = {
            name: (unit, better) for name, unit, better in self.db.execute(
                "SELECT name, unit, better FROM metrics WHERE iteration_id = ?", (i,)
            )
        }
        self.assertEqual(definitions["energy_per_frame_mj"], ("mJ", "lower"))
        self.assertEqual(definitions["fps"], ("fps", "higher"))

    def test_single_frame_vsync_fallback_and_layer_match(self):
        i = self.iteration()
        self.frame(i, 25, expected_ms=10, process="renamed", layer="target/Main")
        values = self.values(i, {"display": None})
        for p in (50, 90, 95, 99):
            self.assertEqual(values[f"frame_p{p}_ms"], 25)
        self.assertEqual(values["jank_pct"], 0)
        self.assertEqual(values["frames_over_2vsync"], 1)
        self.assertEqual(values["frames_over_3vsync"], 0)

    def test_missing_vsync_and_no_frames(self):
        i = self.iteration()
        self.frame(i, 10, expected_ms=None)
        self.assertNotIn("frames_over_2vsync", self.values(i))
        self.db.execute("DELETE FROM frames WHERE iteration_id = ?", (i,))
        self.series(i, "power_mw", [(0, 500)])
        values = self.values(i, {"display": {"refresh_hz": 60}})
        self.assertEqual(values["fps"], 0)
        self.assertEqual(values["frames_over_2vsync"], 0)
        self.assertNotIn("jank_pct", values)
        self.assertNotIn("frame_p50_ms", values)
        self.assertNotIn("energy_per_frame_mj", values)
        self.assertEqual(values["power_avg_mw"], 500)
        self.assertEqual(values["energy_mj"], 0)

    def test_automatic_process_selection_excludes_surfaceflinger(self):
        i = self.iteration(package=None)
        for _ in range(5):
            self.frame(i, 10, process="/system/bin/surfaceflinger")
        self.frame(i, 100, process="a")
        self.frame(i, 20, process="b")
        self.frame(i, 40, process="b")
        values = self.values(i)
        self.assertEqual(values["fps"], 0.5)
        self.assertEqual(values["frame_p50_ms"], 30)

    def test_temperature_throttle_cpu_and_stability(self):
        i = self.iteration(kind="idle", seconds=90)
        self.series(i, "temp_skin_c", [(0, 10), (30, 20), (60, 40), (90, 50)])
        self.series(i, "cpu_maxfreq_c0", [(0, 1000), (20, 500), (50, 1000), (90, 1000)])
        self.series(i, "cpu_maxfreq_c1", [(0, 2000), (40, 1000), (70, 2000), (90, 2000)])
        self.db.executemany(
            "INSERT INTO cpufreq_residency VALUES (?, ?, ?, ?)",
            [(i, 0, 1000, 30_000_000_000), (i, 0, 3000, 60_000_000_000)],
        )
        self.db.execute(
            "INSERT INTO meta VALUES (?, ?)",
            (f"iteration.{i}.stability", json.dumps({"anr": 2, "crash": 1, "kernel_warn": 3})),
        )
        values = self.values(i, {
            "clusters": [{"id": 0, "freqs_khz": [500, 1000]},
                         {"id": 1, "freqs_khz": [1000, 2000]}],
        })
        self.assertEqual(values["temp_skin_peak_c"], 50)
        self.assertEqual(values["temp_skin_end_c"], 50)
        # 90 s run: 18 s edge windows hold only the 0 s and 90 s samples.
        self.assertAlmostEqual(values["temp_skin_rise_c_per_min"], (50 - 10) / 1.5)
        self.assertAlmostEqual(values["throttle_pct"], 100 * 50 / 90)
        self.assertAlmostEqual(values["cpu_c0_avg_freq_mhz"], 7 / 3)
        self.assertEqual(values["stability_events"], 6)
        self.assertNotIn("fps", values)
        unit, better = self.db.execute(
            "SELECT unit, better FROM metrics WHERE iteration_id = ? AND name = ?",
            (i, "cpu_c0_avg_freq_mhz"),
        ).fetchone()
        self.assertEqual((unit, better), ("MHz", None))

    def test_launch_retention_and_kills(self):
        for rep, kind in enumerate(("launch_cold", "launch_warm"), 1):
            i = self.iteration(kind=kind, rep=rep)
            self.db.executemany(
                "INSERT INTO launches VALUES (?, ?, ?, ?, ?)",
                [(i, "target", "cold", ms, "trace") for ms in (100, 400, 200)],
            )
            self.assertEqual(self.values(i)["launch_ms"], 200)
        i = self.iteration(kind="retention", rep=3)
        self.db.executemany(
            "INSERT INTO retention VALUES (?, ?, ?, ?)",
            [(i, step, "target", count) for step, count in enumerate((1, 2, 1, 0), 1)],
        )
        self.db.executemany(
            "INSERT INTO kills VALUES (?, ?, ?, ?, ?, ?)",
            [(i, ts, "target", 123, 900, "trace") for ts in (1, 2)],
        )
        values = self.values(i)
        self.assertEqual(values["retention_alive_final"], 0)
        self.assertEqual(values["retention_first_kill_step"], 3)
        self.assertEqual(values["kills"], 2)
        self.db.execute("UPDATE retention SET alive_count = step WHERE iteration_id = ?", (i,))
        self.assertEqual(self.values(i)["retention_first_kill_step"], 5)

    def test_video_has_frames_but_no_per_frame_energy(self):
        i = self.iteration(kind="video")
        self.frame(i, 16)
        self.series(i, "power_mw", [(0, 1000), (4, 1000)])
        values = self.values(i)
        self.assertIn("fps", values)
        self.assertNotIn("energy_per_frame_mj", values)

    def test_non_ok_and_scenario_summary(self):
        for rep, (status, value) in enumerate(
            [("ok", 1), ("ok", 10), ("ok", 3), ("failed", 999), ("void", 999)], 1
        ):
            i = self.iteration(status=status, rep=rep)
            self.db.execute(
                "INSERT INTO metrics VALUES (?, ?, ?, ?, ?)", (i, "fps", value, "fps", "higher")
            )
            if status != "ok":
                self.assertEqual(self.values(i), {})
                self.db.execute(
                    "INSERT INTO metrics VALUES (?, ?, ?, ?, ?)",
                    (i, "fps", 999, "fps", "higher"),
                )
        summary = scenario_summary(self.db)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["values"], [1, 10, 3])
        self.assertEqual(summary[0]["median"], 3)
        self.assertAlmostEqual(summary[0]["p90"], 8.6)
        self.assertEqual(summary[0]["n"], 3)


if __name__ == "__main__":
    unittest.main()
