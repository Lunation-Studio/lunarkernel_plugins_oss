# SPDX-License-Identifier: Apache-2.0
"""Round-trip real Perfetto fixtures through ingestion."""

from contextlib import closing
from pathlib import Path
import json
import statistics
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.ingest import ingest
from device_bench.rawdir import load_raw
from device_bench.schema import open_db
from device_bench.synth import FRAME_COUNT, PACKAGE, make_raw
from device_bench import trace


class IngestE2ETests(unittest.TestCase):
    def setUp(self):
        try:
            from perfetto.trace_builder.proto_builder import TraceProtoBuilder
            from perfetto.trace_processor import TraceProcessor
            from perfetto.protos.perfetto.trace import perfetto_trace_pb2
        except ImportError:
            self.skipTest("perfetto is unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def verify_run(self, raw, out):
        result = ingest(raw, out)
        self.assertEqual((result.iterations_total, result.iterations_ok, result.stability_total),
                         (12, 12, 0))
        self.assertEqual(result.notes, [], result.notes)
        expected = load_raw(raw).meta["synth"]["expected"]
        grouped = {}
        db = open_db(result.db_path)
        self.addCleanup(db.close)
        for i, scenario, rep in db.execute("SELECT id, scenario, rep FROM iterations"):
            fixture = expected[f"{scenario}.{rep}"]
            values = dict(db.execute(
                "SELECT name, value FROM metrics WHERE iteration_id = ?", (i,)
            ))
            self.assertEqual(set(values), set(fixture["metrics"]))
            for name, value in fixture["metrics"].items():
                self.assertAlmostEqual(values[name], value, places=6,
                                       msg=f"{scenario}.{rep}.{name}")
                grouped.setdefault(f"{scenario}.{name}", []).append(value)
            frames = db.execute(
                "SELECT process, expected_dur_ns FROM frames WHERE iteration_id = ?", (i,)
            ).fetchall()
            self.assertEqual(len(frames), fixture["frames"] * 2)
            self.assertTrue(all(row[1] is not None for row in frames))
            self.assertEqual(sum(row[0] == PACKAGE for row in frames), fixture["frames"])
            launches = db.execute(
                "SELECT source FROM launches WHERE iteration_id = ?", (i,)
            ).fetchall()
            self.assertEqual(len(launches), fixture["launches"])
            self.assertTrue(all(row[0] == "trace" for row in launches))
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM kills WHERE iteration_id = ?", (i,)
            ).fetchone()[0], fixture["kills"])
        exported = json.loads(result.metrics_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported), len(grouped))
        for row in exported:
            self.assertEqual(set(row), {"name", "value", "unit", "better"})
            self.assertAlmostEqual(row["value"], statistics.median(grouped[row["name"]]), places=6)
        return {row["name"]: row["value"] for row in exported}

    def test_synth_ingest_values_and_controlled_differences(self):
        a = make_raw(self.root / "a", "A", seed=7)
        b = make_raw(
            self.root / "b", "B", seed=7, jank_scale=3, power_scale=1.5,
            launch_scale=0.7, kill_shift=2,
        )
        av = self.verify_run(a, self.root / "a-out")
        bv = self.verify_run(b, self.root / "b-out")
        self.assertEqual(av["S4.fps"], FRAME_COUNT / 12)
        self.assertGreater(bv["S4.jank_pct"], av["S4.jank_pct"])
        self.assertAlmostEqual(bv["S0.power_avg_mw"] / av["S0.power_avg_mw"], 1.5, places=4)
        self.assertLess(bv["S1.launch_ms"], av["S1.launch_ms"])
        self.assertGreater(bv["S3.retention_alive_final"], av["S3.retention_alive_final"])
        self.assertEqual(bv["S3.kills"], 0)
        self.assertEqual(bv["S3.retention_first_kill_step"], 7)

    def test_failed_expected_query_preserves_actual_frames(self):
        raw = make_raw(self.root / "raw", "A", seed=1)
        records = json.loads((raw / "iterations.json").read_text(encoding="utf-8"))
        records = [row for row in records if row["scenario"] == "S4"][:1]
        (raw / "iterations.json").write_text(json.dumps(records), encoding="utf-8")
        original = trace.query_rows

        def missing_expected(tp, sql, notes, label):
            if sql == trace.EXPECTED_SQL:
                return original(tp, "SELECT * FROM missing_expected_table", notes, label)
            return original(tp, sql, notes, label)

        with patch.object(trace, "query_rows", side_effect=missing_expected):
            result = ingest(raw, self.root / "out")
        self.assertEqual(len(result.notes), 1)
        self.assertIn("expected frames", result.notes[0])
        with closing(open_db(result.db_path)) as db:
            self.assertEqual(db.execute(
                "SELECT value FROM metrics WHERE name = ?", ("fps",)
            ).fetchone()[0], FRAME_COUNT / 12)

    def test_surface_pairing_does_not_require_the_same_display_token(self):
        raw = make_raw(self.root / "raw", "A", seed=3)
        records = json.loads((raw / "iterations.json").read_text(encoding="utf-8"))
        records = [row for row in records if row["scenario"] == "S4"][:1]
        (raw / "iterations.json").write_text(json.dumps(records), encoding="utf-8")
        original = trace.query_rows

        def changed_display(tp, sql, notes, label):
            rows = original(tp, sql, notes, label)
            if sql == trace.EXPECTED_SQL:
                for row in rows:
                    if row["surface_frame_token"] is not None:
                        row["display_frame_token"] += 1000
            return rows

        with patch.object(trace, "query_rows", side_effect=changed_display):
            result = ingest(raw, self.root / "out")
        self.assertEqual(result.notes, [])
        with closing(open_db(result.db_path)) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM frames WHERE process = ? AND expected_dur_ns IS NOT NULL",
                (PACKAGE,),
            ).fetchone()[0], FRAME_COUNT)

    def test_zstandard_trace_and_samples(self):
        try:
            import zstandard
        except ImportError:
            self.skipTest("zstandard is unavailable")
        raw = make_raw(self.root / "raw", "A", seed=2)
        records = json.loads((raw / "iterations.json").read_text(encoding="utf-8"))
        records = [row for row in records if row["scenario"] == "S1"][:1]
        compressor = zstandard.ZstdCompressor()
        for key in ("samples", "trace"):
            source = raw / records[0][key]
            (raw / (records[0][key] + ".zst")).write_bytes(
                compressor.compress(source.read_bytes())
            )
            records[0][key] += ".zst"
        (raw / "iterations.json").write_text(json.dumps(records), encoding="utf-8")
        result = ingest(raw, self.root / "out")
        self.assertEqual(result.notes, [])
        exported = json.loads(result.metrics_path.read_text(encoding="utf-8"))
        self.assertTrue(any(row["name"] == "S1.launch_ms" for row in exported))


class IngestFallbackTests(unittest.TestCase):
    def test_am_start_fallback_non_ok_and_stability_total(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw = root / "raw"
            raw.mkdir()
            (raw / "meta.json").write_text(
                json.dumps({"schema_version": 1, "kind": "device-bench-raw"}),
                encoding="utf-8",
            )
            records = [{
                "scenario": "S1", "kind": "launch_cold", "rep": rep,
                "start_ns": 0, "end_ns": 1_000_000_000, "status": status,
                "launches": [{"package": "p'); DROP TABLE runs; --", "total_ms": 321}],
                "stability": {"crash": crashes},
            } for rep, status, crashes in ((1, "ok", 0), (2, "void", 2))]
            (raw / "iterations.json").write_text(json.dumps(records), encoding="utf-8")
            result = ingest(raw, root / "out")
            self.assertEqual(result.iterations_ok, 1)
            self.assertEqual(result.stability_total, 2)
            with closing(open_db(result.db_path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM launches WHERE source = ?", ("am_start",)
                ).fetchone()[0], 2)
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM metrics WHERE iteration_id = ?", (2,)
                ).fetchone()[0], 0)
                self.assertEqual(db.execute(
                    "SELECT value FROM metrics WHERE name = ?", ("launch_ms",)
                ).fetchone()[0], 321)


if __name__ == "__main__":
    unittest.main()
