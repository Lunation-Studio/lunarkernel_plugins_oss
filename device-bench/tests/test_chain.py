# SPDX-License-Identifier: Apache-2.0
"""Launch-chain marks, raw validation and metrics with hand-written rows."""

from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.chain import (
    belongs, is_key_thread, read_marks, state_group, tapped_packages,
)
from device_bench.metrics import compute_iteration_metrics
from device_bench.rawdir import RawContractError, load_raw
from device_bench.schema import create_db

MS = 1_000_000


class MarksTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)

    def write(self, lines):
        path = self.dir / "marks.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_parse_sort_and_packages(self):
        path = self.write([
            '{"type":"tap","label":"tap:b","x":1,"y":2,"down_ns":30,"up_ns":40}',
            '{"type":"mark","label":"begin","down_ns":10}',
            "",
            '{"type":"tap","label":"tap:a","x":1,"y":2,"down_ns":20,"up_ns":25}',
            '{"type":"swipe","label":"home","down_ns":26,"up_ns":28}',
            '{"type":"tap","label":"tap:b","down_ns":50,"up_ns":55}',
        ])
        marks = read_marks(path)
        self.assertEqual([row[0] for row in marks], [10, 20, 26, 30, 50])
        self.assertEqual(marks[0], (10, None, "mark", "begin"))
        self.assertEqual(tapped_packages(marks), ["a", "b"])

    def test_reject_bad_lines(self):
        for line in (
            "not json",
            '{"type":"poke","label":"x","down_ns":1}',
            '{"type":"tap","label":3,"down_ns":1}',
            '{"type":"tap","label":"x","down_ns":-1}',
            '{"type":"tap","label":"x","down_ns":1.5}',
            '{"type":"tap","label":"x","down_ns":1,"up_ns":"2"}',
            "[]",
        ):
            with self.subTest(line=line), self.assertRaises(RawContractError):
                read_marks(self.write([line]))

    def test_raw_dir_accepts_chain_kind_and_checks_marks_path(self):
        root = self.dir / "raw"
        (root / "raw").mkdir(parents=True)
        (root / "meta.json").write_text(
            json.dumps({"schema_version": 1, "kind": "device-bench-raw"}), encoding="utf-8"
        )
        record = {
            "scenario": "L3a", "kind": "launch_chain", "rep": 1, "start_ns": 0,
            "end_ns": 10, "status": "ok", "marks": "raw/L3a-1.marks.jsonl",
            "package": "com.example.home",
        }
        (root / "iterations.json").write_text(json.dumps([record]), encoding="utf-8")
        with self.assertRaises(RawContractError):
            load_raw(root)
        (root / "raw" / "L3a-1.marks.jsonl").write_text("", encoding="utf-8")
        item = load_raw(root).iterations[0]
        self.assertEqual((item.kind, item.marks), ("launch_chain", "raw/L3a-1.marks.jsonl"))
        record["marks"] = "../escape.jsonl"
        (root / "iterations.json").write_text(json.dumps([record]), encoding="utf-8")
        with self.assertRaises(RawContractError):
            load_raw(root)


class HelperTests(unittest.TestCase):
    def test_belongs_and_key_threads(self):
        owners = {"com.a", "home"}
        self.assertTrue(belongs("com.a", None, owners))
        self.assertTrue(belongs("com.a:push", None, owners))
        self.assertFalse(belongs("com.ab", None, owners))
        self.assertTrue(belongs("renamed", "com.a/Main#0", owners))
        main = {"process": "com.a", "tid": 5, "pid": 5, "thread": "com.a"}
        render = {"process": "com.a", "tid": 6, "pid": 5, "thread": "RenderThread"}
        worker = {"process": "com.a", "tid": 7, "pid": 5, "thread": "pool-1"}
        sf = {"process": "/system/bin/surfaceflinger", "tid": 9, "pid": 9, "thread": "sf"}
        other = {"process": "com.z", "tid": 3, "pid": 3, "thread": "com.z"}
        self.assertEqual(
            [is_key_thread(row, owners) for row in (main, render, worker, sf, other)],
            [True, True, False, True, False],
        )
        self.assertEqual(
            [state_group(s) for s in ("Running", "R", "R+", "D", "S", None)],
            ["running", "runnable", "runnable", "io", "sleep", "sleep"],
        )


class ChainMetricTests(unittest.TestCase):
    def setUp(self):
        self.db = create_db(Path(":memory:"))
        self.db.execute("INSERT INTO runs(id, label, stock) VALUES (?, ?, ?)", (1, "t", 0))
        self.iid = self.db.execute(
            "INSERT INTO iterations(run_id, scenario, kind, rep, start_ns, end_ns, status, "
            "package) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "L3a", "launch_chain", 1, 0, 2000 * MS, "ok", "home"),
        ).lastrowid

    def tearDown(self):
        self.db.close()

    def add(self, table, rows):
        marks = ",".join("?" * (len(rows[0]) + 1))
        self.db.executemany(
            f"INSERT INTO {table} VALUES ({marks})", [(self.iid, *row) for row in rows]
        )

    def values(self):
        compute_iteration_metrics(self.db, self.iid, {"display": {"refresh_hz": 100}})
        return dict(self.db.execute(
            "SELECT name, value FROM metrics WHERE iteration_id = ?", (self.iid,)
        ))

    def test_chain_metrics(self):
        self.add("marks", [
            (0, None, "mark", "begin"),
            (100 * MS, 140 * MS, "tap", "tap:com.a"),
            (300 * MS, 420 * MS, "swipe", "home"),
            (500 * MS, 540 * MS, "tap", "tap:com.b"),
            (1900 * MS, None, "mark", "end"),
        ])
        self.add("startups", [
            ("com.a", "cold", 105 * MS, 400 * MS),
            ("com.b", "cold", 505 * MS, 600 * MS),
            ("home", "hot", 310 * MS, 50 * MS),
        ])
        frame_rows = []
        # Launcher frames every 10 ms from 110 ms; three in a row are late.
        for index in range(20):
            ts = (110 + 10 * index) * MS
            jank = "App Deadline Missed" if index in (3, 4, 5) else "None"
            dur = 25 * MS if index in (3, 4, 5) else 8 * MS
            frame_rows.append(("home/L", "home", ts, 10 * MS, ts, dur, jank, None))
        frame_rows.append(("b/L", "com.b", 520 * MS, 10 * MS, 520 * MS, 9 * MS, "None", None))
        frame_rows.append(("x/L", "com.other", 120 * MS, 10 * MS, 120 * MS, 90 * MS,
                           "App Deadline Missed", None))
        self.add("frames", frame_rows)
        self.add("thread_states", [
            ("home", "main", "running", 0, 100 * MS),
            ("home", "RenderThread", "running", 2, 300 * MS),
            ("com.a", "main", "runnable", None, 40 * MS),
            ("com.a", "main", "io", None, 12 * MS),
        ])
        values = self.values()
        self.assertAlmostEqual(values["chain_total_ms"], 1005)
        self.assertAlmostEqual(values["chain_ttid_ms"], 500)
        self.assertEqual(values["chain_cold_launches"], 2)
        self.assertAlmostEqual(values["anim_jank_pct"], 100 * 3 / 21)
        self.assertEqual(values["anim_frames_over_2vsync"], 3)
        self.assertEqual(values["anim_longest_jank_run"], 3)
        # Tap at 100 ms: launcher frame 110 + 8 ends at 118 ms. Tap at 500 ms:
        # the com.b frame 520 + 9 ends at 529 ms. com.other never counts.
        self.assertAlmostEqual(values["tap_to_frame_ms"], (18 + 29) / 2)
        self.assertAlmostEqual(values["ui_runnable_ms"], 40)
        self.assertAlmostEqual(values["ui_io_wait_ms"], 12)
        self.assertAlmostEqual(values["ui_big_running_pct"], 75)
        units = dict(self.db.execute(
            "SELECT name, better FROM metrics WHERE iteration_id = ?", (self.iid,)
        ))
        self.assertEqual(units["chain_total_ms"], "lower")
        self.assertIsNone(units["ui_big_running_pct"])

    def test_missing_inputs_leave_notes(self):
        values = self.values()
        self.assertNotIn("chain_total_ms", values)
        notes = [row[0] for row in self.db.execute("SELECT text FROM notes")]
        self.assertIn("chain: no tap marks", notes)


class ChainIngestTests(unittest.TestCase):
    def setUp(self):
        try:
            from perfetto.trace_builder.proto_builder import TraceProtoBuilder  # noqa: F401
            from perfetto.trace_processor import TraceProcessor  # noqa: F401
        except ImportError:
            self.skipTest("perfetto is unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_ingest_reads_marks_and_trace_startups(self):
        from device_bench.ingest import ingest
        from device_bench.synth import PACKAGE, make_raw

        raw = make_raw(self.root / "raw", "A", seed=4)
        records = json.loads((raw / "iterations.json").read_text(encoding="utf-8"))
        cold = next(r for r in records if r["kind"] == "launch_cold" and r["rep"] == 1)
        tap = cold["start_ns"] + 900 * MS
        (raw / "raw" / "L3a-1.marks.jsonl").write_text(
            json.dumps({"type": "tap", "label": "tap:" + PACKAGE, "x": 1, "y": 1,
                        "down_ns": tap, "up_ns": tap + 40 * MS}) + "\n",
            encoding="utf-8",
        )
        chain = dict(cold, scenario="L3a", kind="launch_chain",
                     marks="raw/L3a-1.marks.jsonl", package=None, launches=[])
        (raw / "iterations.json").write_text(json.dumps([chain]), encoding="utf-8")
        result = ingest(raw, self.root / "out")
        db = sqlite3.connect(result.db_path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM marks").fetchone()[0], 1)
        package, kind, ts, dur = db.execute(
            "SELECT package, type, ts_ns, dur_ns FROM startups"
        ).fetchone()
        self.assertEqual((package, kind), (PACKAGE, "cold"))
        values = dict(db.execute("SELECT name, value FROM metrics"))
        self.assertAlmostEqual(values["chain_total_ms"], (ts + dur - tap) / 1e6)
        self.assertEqual(values["chain_cold_launches"], 1)
        self.assertTrue(any("no thread states" in note for note in result.notes))


if __name__ == "__main__":
    unittest.main()
