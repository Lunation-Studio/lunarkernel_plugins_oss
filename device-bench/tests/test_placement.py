# SPDX-License-Identifier: Apache-2.0
"""Cluster placement and futex wakeup metrics."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.futex import futex_values
from device_bench.placement import (
    big_cluster, big_wakes, classify_wakes, cross_share, migrations,
    same_process_wakeups, thread_info,
)

MS = 1_000_000
CLUSTERS = [
    {"id": 0, "cpus": [0, 1], "freqs_khz": [300_000, 2_000_000]},
    {"id": 1, "cpus": [2, 3], "freqs_khz": [300_000, 3_000_000]},
]
CPU_CLUSTERS = {0: 0, 1: 0, 2: 1, 3: 1}
INFO = thread_info([
    # utid, tid, thread, upid, pid, process, ppid
    dict(utid=1, tid=300, thread="main", upid=1, pid=300, process="com.example.app", ppid=1),
    dict(utid=2, tid=301, thread="worker", upid=1, pid=300, process="com.example.app", ppid=1),
    dict(utid=3, tid=400, thread="ss", upid=2, pid=400, process="system_server", ppid=1),
    dict(utid=4, tid=12, thread="kworker/0:1", upid=3, pid=12, process="kworker/0:1", ppid=2),
    dict(utid=5, tid=500, thread="traced_probes", upid=4, pid=500,
         process="/system/bin/traced_probes", ppid=1),
    dict(utid=6, tid=13, thread="ksoftirqd/0", upid=None, pid=None, process=None, ppid=None),
])


class PlacementTests(unittest.TestCase):
    def test_big_cluster_and_threads(self):
        self.assertEqual(big_cluster(CLUSTERS)["id"], 1)
        self.assertIsNone(big_cluster(CLUSTERS[:1]))
        self.assertEqual([INFO[u]["kthread"] for u in range(1, 7)],
                         [False, False, False, True, False, True])
        self.assertTrue(INFO[5]["collector"])

    def test_cross_share_uses_the_main_cluster_per_bucket(self):
        buckets = [
            (1, 0, 0, 6 * MS), (1, 0, 2, 2 * MS),  # bucket 0: 2 ms off
            (1, 1, 3, 5 * MS),                      # bucket 1: one cluster only
            (2, 0, 1, 10 * MS),
            (3, 0, 2, 50 * MS),                     # kernel thread: left out
        ]
        values, top = cross_share(buckets, INFO, CPU_CLUSTERS)
        self.assertAlmostEqual(values["cross_pct"], 100 * 2 / 23)
        self.assertEqual(values["cross_top5"], 1)  # the app: 2 / 13 = 15.4%
        self.assertEqual([row["process"] for row in top],
                         ["com.example.app", "system_server"])

    def test_process_flags_come_from_the_main_thread(self):
        info = thread_info([
            dict(utid=1, tid=301, thread="sh", upid=1, pid=300, process=None, ppid=1),
            dict(utid=2, tid=300, thread="app", upid=1, pid=300, process=None, ppid=1),
        ])
        values, top = cross_share([(1, 0, 0, MS)], info, CPU_CLUSTERS)
        self.assertEqual(top[0]["process"], "app")
        self.assertEqual(values["cross_top5"], 0)

    def test_migrations_and_same_process_wakeups(self):
        self.assertEqual(migrations(
            [(1, 0, 2, 3), (1, 0, 1, 5), (4, 0, 3, 7)], INFO, CPU_CLUSTERS
        ), 3)
        same, cross = same_process_wakeups(
            [(2, 1, 0, 3, 4), (2, 1, 0, 1, 1), (1, 3, 0, 2, 9), (2, 2, 0, 3, 8)],
            INFO, CPU_CLUSTERS,
        )
        self.assertEqual((same, cross), (5, 4))

    def test_big_wakes_need_an_idle_gap_and_an_idle_cluster(self):
        slices = {
            2: [(10 * MS, 11 * MS, 2), (11 * MS + 40_000, 12 * MS, 2),
                (20 * MS, 21 * MS, 3)],
            3: [(19 * MS, 22 * MS, 1)],
        }
        # CPU 2 first runs at 10 ms with CPU 3 idle. Its 40 us gap is too short.
        # CPU 3 wakes at 19 ms and is busy when CPU 2 runs at 20 ms.
        self.assertEqual(big_wakes(slices, [2, 3], 0, 100 * MS),
                         [(10 * MS, 2), (19 * MS, 1)])
        self.assertEqual(big_wakes(slices, [2, 3], 15 * MS, 100 * MS), [(19 * MS, 1)])

    def test_classify_wakes(self):
        near = {1: [(5 * MS, 1, 0), (10 * MS, 2, 2), (70 * MS, 1, 3)]}
        events = [(10 * MS, 2), (100 * MS, 2), (160 * MS, 2), (1, 4), (2, 5), (3, 6)]
        near[1] += [(101 * MS, 1, 1)]
        classes, lone = classify_wakes(events, near, INFO, {2, 3})
        # The 10 ms wake is lone because the main thread runs only on CPU 0 nearby.
        # The 70 ms CPU 3 slice puts the 100 ms wake on big. The 160 ms wake has no nearby slices.
        self.assertEqual(classes, {"kthread": 2, "collector": 1, "proc_on_big": 1,
                                   "lone": 1, "proc_only_this_thread": 1})
        self.assertEqual(lone, {"com.example.app": 1})


class FutexTests(unittest.TestCase):
    def test_queue_and_main_thread_share(self):
        calls = [(9, 0, 4 * MS), (9, 30 * MS, -1)]
        row = dict(utid=1, tid=300, pid=300, process="com.example.app")
        runnable = [
            dict(row, ts=1 * MS, dur=9 * MS, state="R", waker_utid=9),     # futex
            dict(row, ts=20 * MS, dur=10 * MS, state="R+", waker_utid=None),
            dict(row, ts=40 * MS, dur=2 * MS, state="R", waker_utid=9),    # unfinished call
            dict(row, ts=50 * MS, dur=2 * MS, state="R", waker_utid=8),    # not futex
            dict(row, tid=301, ts=3 * MS, dur=3 * MS, state="R", waker_utid=9),  # worker
        ]
        startups = [("com.example.app", "cold", 5 * MS, 20 * MS)]
        values = futex_values(calls, runnable, startups, 0, 100 * MS)
        self.assertAlmostEqual(values["futex_wakes_per_s"], 30)
        # Queue times 9, 2 and 3 ms: P95 by linear interpolation.
        self.assertAlmostEqual(values["futex_queue_p95_ms"], 8.4)
        # Main thread inside 5..25 ms: futex 5 ms of 10 ms runnable.
        self.assertAlmostEqual(values["futex_main_share_pct"], 50)

    def test_no_wakes(self):
        values = futex_values([], [], [], 0, 10 * MS)
        self.assertEqual(values, {"futex_wakes_per_s": 0})


def _trace(start: int, waking: bool = True) -> bytes:
    from perfetto.trace_builder.proto_builder import TraceProtoBuilder

    builder = TraceProtoBuilder()

    def event(ts, cpu, pid=0):
        packet = builder.add_packet()
        packet.timestamp, packet.timestamp_clock_id = ts, 6
        packet.ftrace_events.cpu = cpu
        item = packet.ftrace_events.event.add()
        item.timestamp, item.pid = ts, pid
        return item

    def switch(ts, cpu, prev, nxt):
        item = event(ts, cpu, prev[0]).sched_switch
        item.prev_pid, item.prev_comm, item.prev_prio = prev[0], prev[1], 120
        item.prev_state = 1 if prev[0] else 0
        item.next_pid, item.next_comm, item.next_prio = nxt[0], nxt[1], 120

    packet = builder.add_packet()
    packet.timestamp, packet.timestamp_clock_id = start, 6
    packet.system_info.utsname.sysname = "Linux"
    packet.system_info.utsname.machine = "aarch64"
    packet = builder.add_packet()
    packet.timestamp, packet.timestamp_clock_id = start, 6
    for pid, name, tids in ((300, "com.example.app", (300, 301)), (400, "system_server", (400,))):
        process = packet.process_tree.processes.add()
        process.pid, process.ppid = pid, 1
        process.cmdline.append(name)
        for tid in tids:
            thread = packet.process_tree.threads.add()
            thread.tid, thread.tgid, thread.name = tid, pid, f"t{tid}"
    main, worker, server = (300, "t300"), (301, "t301"), (400, "t400")
    idle = [(0, f"swapper/{cpu}") for cpu in range(4)]
    switch(start + 1 * MS, 0, idle[0], main)
    # The main thread wakes the worker from inside a futex call; the worker
    # waits 0.5 ms and runs on the big cluster.
    item = event(start + 2 * MS, 0, 300).sys_enter
    item.id = 98
    item.args.extend([0x1000, 129, 1, 0, 0, 0])
    if waking:
        item = event(start + 2 * MS + 50_000, 0, 300).sched_waking
        item.pid, item.comm, item.prio, item.target_cpu = 301, "t301", 120, 2
    item = event(start + 2 * MS + 100_000, 0, 300).sys_exit
    item.id, item.ret = 98, 1
    switch(start + 2 * MS + 550_000, 2, idle[2], worker)
    switch(start + 3 * MS, 0, main, idle[0])
    switch(start + 4 * MS, 2, worker, idle[2])
    switch(start + 5 * MS, 1, idle[1], server)
    switch(start + 6 * MS, 1, server, idle[1])
    builder.trace.packet.sort(key=lambda packet: packet.timestamp)
    return builder.serialize()


class PlacementIngestTests(unittest.TestCase):
    def setUp(self):
        try:
            from perfetto.trace_builder.proto_builder import TraceProtoBuilder  # noqa: F401
            from perfetto.trace_processor import TraceProcessor  # noqa: F401
        except ImportError:
            self.skipTest("perfetto is unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _ingest(self, trace: bytes, start: int):
        from device_bench.ingest import ingest
        from device_bench.synth import make_raw

        raw = make_raw(self.root / "raw", "A", seed=5)
        meta = json.loads((raw / "meta.json").read_text(encoding="utf-8"))
        meta["clusters"] = CLUSTERS
        (raw / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (raw / "raw" / "C1-1.perfetto-trace").write_bytes(trace)
        record = {"scenario": "C1", "kind": "chat", "rep": 1, "start_ns": start,
                  "end_ns": start + 32 * MS, "status": "ok",
                  "trace": "raw/C1-1.perfetto-trace", "package": "com.example.app"}
        (raw / "iterations.json").write_text(json.dumps([record]), encoding="utf-8")
        result = ingest(raw, self.root / "out")
        db = sqlite3.connect(result.db_path)
        self.addCleanup(db.close)
        return db, result.notes

    def test_without_wakers_the_wakeup_metrics_are_left_out(self):
        start = 1_000 * MS
        db, notes = self._ingest(_trace(start, waking=False), start)
        values = dict(db.execute("SELECT name, value FROM metrics"))
        self.assertNotIn("same_proc_wakeups_per_s", values)
        self.assertIn("big_wakes_per_s", values)
        self.assertEqual(values["futex_wakes_per_s"], 0)
        self.assertTrue(any("no wakers" in note for note in notes))

    def test_chat_iteration_gets_placement_and_futex_metrics(self):
        start = 1_000 * MS
        db, _ = self._ingest(_trace(start), start)
        values = dict(db.execute("SELECT name, value FROM metrics"))
        rate = 1 / 0.032
        # App: 2 ms on cluster 0, 1.45 ms on cluster 1; system_server 1 ms.
        self.assertAlmostEqual(values["cross_pct"], 100 * 1.45 / 4.45)
        self.assertEqual(values["cross_top5"], 1)
        self.assertEqual(values["cross_migrations_per_s"], 0)
        self.assertAlmostEqual(values["same_proc_wakeups_per_s"], rate)
        self.assertAlmostEqual(values["same_proc_cross_pct"], 100)
        self.assertAlmostEqual(values["big_wakes_per_s"], rate)
        self.assertAlmostEqual(values["big_lone_wake_pct"], 100)
        self.assertAlmostEqual(values["futex_wakes_per_s"], rate)
        self.assertAlmostEqual(values["futex_queue_p95_ms"], 0.5)
        self.assertEqual(values["fps"], 0)
        stored = json.loads(db.execute(
            "SELECT value FROM meta WHERE key = 'iteration.1.placement'"
        ).fetchone()[0])
        self.assertEqual(stored["big_cluster"], 1)
        self.assertEqual(stored["top_lone"], [["com.example.app", 1]])


if __name__ == "__main__":
    unittest.main()
