# SPDX-License-Identifier: Apache-2.0
"""Frequency overshoot and wakeup source attribution."""

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.freqdemand import freq_demand, freq_metrics
from device_bench.rawdir import RawContractError
from device_bench.wake import (
    IDLE_EXIT, WAKEUP_COLUMNS, group_name, read_wakeup_sources, wake_sources,
)

MS = 1_000_000
CLUSTER = {"id": 0, "cpus": [0, 1], "freqs_khz": [300_000, 600_000, 1_200_000, 2_400_000]}


class FreqDemandTests(unittest.TestCase):
    def test_short_burst_at_high_frequency_overshoots(self):
        notes = []
        freqs = [(0, 0, 2_400_000), (16 * MS, 0, 600_000)]
        busy = [(1 * MS, 2 * MS, 0), (16 * MS, 16 * MS, 1)]
        rows, analyzed = freq_demand(busy, freqs, [CLUSTER], 0, 32 * MS, 16 * MS, notes)
        self.assertEqual(notes, [])
        self.assertEqual(analyzed, [0])
        # Window 0: 2 ms at 2.4 GHz over 16 ms = 300 MHz, / 0.8 = 375 MHz -> 600 MHz.
        # Window 1: 16 ms at 600 MHz = 600 MHz, / 0.8 = 750 MHz -> 1.2 GHz.
        self.assertEqual(rows, [(0, 600_000, 1_200_000, 16 * MS),
                                (0, 2_400_000, 600_000, 2 * MS)])
        values = freq_metrics(rows, 32 * MS, analyzed)
        self.assertAlmostEqual(values["freq_over_c0_pct"], 100 * 2 / 18)
        self.assertAlmostEqual(values["freq_excess_c0_mhz"], 1800 * 2 / 18)
        self.assertAlmostEqual(values["cluster_c0_active_pct"], 100 * 18 / 32)

    def test_busiest_cpu_drives_demand_and_overlap_counts_once(self):
        freqs = [(0, 1, 1_200_000)]
        busy = [(0, 8 * MS, 0), (0, 16 * MS, 1)]
        rows, _ = freq_demand(busy, freqs, [CLUSTER], 0, 16 * MS, 16 * MS, [])
        # CPU 1 fully busy at 1.2 GHz needs 1.5 GHz -> 2.4 GHz OPP; active 16 ms, not 24.
        self.assertEqual(rows, [(0, 1_200_000, 2_400_000, 16 * MS)])
        self.assertEqual(freq_metrics(rows, 16 * MS, [0])["freq_over_c0_pct"], 0)

    def test_time_before_first_frequency_is_skipped(self):
        notes = []
        rows, _ = freq_demand([(0, 4 * MS, 0)], [(2 * MS, 0, 300_000)],
                              [CLUSTER], 0, 16 * MS, 16 * MS, notes)
        self.assertEqual(rows, [(0, 300_000, 300_000, 2 * MS)])
        self.assertTrue(any("no frequency before" in note for note in notes))

    def test_idle_cluster_reports_zero_activity(self):
        rows, analyzed = freq_demand([], [(0, 0, 300_000)], [CLUSTER], 0, MS, MS, [])
        self.assertEqual(rows, [])
        self.assertEqual(freq_metrics(rows, MS, analyzed), {"cluster_c0_active_pct": 0})

    def test_missing_opps_leave_a_note(self):
        notes = []
        rows, analyzed = freq_demand([], [], [{"id": 3, "cpus": [7]}], 0, MS, MS, notes)
        self.assertEqual((rows, analyzed), ([], []))
        self.assertIn("cluster 3", notes[0])


class GroupTests(unittest.TestCase):
    def test_groups(self):
        cases = [
            ({"tid": 0}, "irq"),
            ({"tid": 87, "thread": "kworker/u16:3", "pid": 87, "process": None, "ppid": 2},
             "kthread:kworker/u*:*"),
            ({"tid": 2, "thread": "kthreadd", "pid": 2}, "kthread:kthreadd"),
            ({"tid": 900, "thread": "Binder:900_2", "pid": 800,
              "process": "com.tencent.mm:push", "ppid": 1}, "app:com.tencent.mm"),
            ({"tid": 500, "thread": "surfaceflinger", "pid": 500,
              "process": "/system/bin/surfaceflinger", "ppid": 1}, "proc:surfaceflinger"),
            ({"tid": 600, "thread": "system_server", "pid": 600,
              "process": "system_server", "ppid": 1}, "proc:system_server"),
            ({"tid": 700, "thread": "irq/245-touch", "pid": 700, "process": None},
             "thread:irq/*-touch"),
        ]
        for row, expected in cases:
            self.assertEqual(group_name(row), expected, row)
        self.assertEqual(group_name(None), "unknown")


class WakeSourceTests(unittest.TestCase):
    def test_attribution(self):
        idle = [
            (0, 0, 1), (10 * MS, 0, IDLE_EXIT), (11 * MS, 0, 1),
            (20 * MS, 0, IDLE_EXIT), (21 * MS, 0, 1),
            (0, 1, 1), (12 * MS, 1, IDLE_EXIT), (14 * MS, 1, 1),
            (30 * MS, 1, IDLE_EXIT), (31 * MS, 1, 1),
            (40 * MS, 1, IDLE_EXIT), (45 * MS, 1, 1),
            (99 * MS, 1, IDLE_EXIT),  # outside the window
        ]
        irqs = [
            {"ts": 10 * MS + 1000, "dur": 5000, "name": "IRQ (arch_timer)",
             "type": "cpu_irq", "cpu": 0},
            {"ts": 10 * MS + 2000, "dur": 1000, "name": "tick_sched_timer",
             "type": "cpu_hrtimer", "cpu": 0},
            {"ts": 20 * MS + 1000, "dur": 5000, "name": "IRQ (synaptics_tcm)",
             "type": "cpu_irq", "cpu": 0},
            {"ts": 40 * MS + 100, "dur": 500, "name": "IRQ (IPI)", "type": "cpu_irq", "cpu": 1},
        ]
        switches = [(10 * MS + 9000, 0, 5), (12 * MS + 500, 1, 5), (40 * MS + 900, 1, 6)]
        wakings = [(10 * MS + 3000, 5, 0), (12 * MS, 5, 7), (40 * MS, 6, 7),
                   (60 * MS, 6, None)]
        groups = {0: "irq", 5: "app:com.x", 6: "kthread:kworker/*:*", 7: "proc:system_server"}
        notes = []
        sources, tasks = wake_sources(idle, irqs, switches, wakings, groups,
                                      {0: 0, 1: 1}, 0, 90 * MS, notes)
        self.assertEqual(notes, [])
        self.assertEqual(sorted(sources), sorted([
            (0, "timer", "tick_sched_timer", "app:com.x", 1),
            (0, "irq", "synaptics_tcm", "(none)", 1),
            (1, "ipi", "proc:system_server", "app:com.x", 1),
            (1, "unknown", "(none)", "(none)", 1),
            (1, "ipi", "proc:system_server", "kthread:kworker/*:*", 1),
        ]))
        self.assertEqual(sorted(tasks), [
            ("irq", "app:com.x", 1), ("proc:system_server", "app:com.x", 1),
            ("proc:system_server", "kthread:kworker/*:*", 1),
            ("unknown", "kthread:kworker/*:*", 1),
        ])

    def test_missing_irqs_leave_a_note(self):
        notes = []
        wake_sources([], [], [], [], {}, {}, 0, MS, notes)
        self.assertIn("no IRQ events", notes[0])


class WakeupSourceFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "w.csv"

    def write(self, lines):
        self.path.write_text("\n".join([",".join(WAKEUP_COLUMNS), *lines]) + "\n",
                             encoding="utf-8")

    def test_deltas_sum_duplicate_names(self):
        self.write([
            "start,eventpoll,1,1,0,0,10,0", "start,eventpoll,2,2,0,0,20,0",
            "start,alarmtimer,5,5,1,0,100,0",
            "end,eventpoll,4,4,0,0,40,0", "end,eventpoll,3,3,0,0,30,0",
            "end,alarmtimer,5,5,1,0,100,0", "end,battery,2,2,1,0,7,3",
        ])
        self.assertEqual(read_wakeup_sources(self.path), [
            ("battery", 2, 2, 1, 0, 7, 3), ("eventpoll", 4, 4, 0, 0, 40, 0),
        ])

    def test_bad_input_is_rejected(self):
        self.path.write_text("name,active_count\n", encoding="utf-8")
        with self.assertRaises(RawContractError):
            read_wakeup_sources(self.path)
        self.write(["middle,x,1,1,1,1,1,1"])
        with self.assertRaises(RawContractError):
            read_wakeup_sources(self.path)
        self.write(["end,x,-1,1,1,1,1,1"])
        with self.assertRaises(RawContractError):
            read_wakeup_sources(self.path)


def _light_trace(start: int) -> bytes:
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
    for pid, name in ((300, "com.example.app"), (400, "system_server")):
        process = packet.process_tree.processes.add()
        process.pid, process.ppid = pid, 1
        process.cmdline.append(name)
        thread = packet.process_tree.threads.add()
        thread.tid, thread.tgid, thread.name = pid, pid, name
    idle0, idle1, app, server = (0, "swapper/0"), (0, "swapper/1"), (300, "app"), (400, "ss")
    for cpu in (0, 1):
        item = event(start, cpu).cpu_frequency
        item.cpu_id, item.state = cpu, 2_400_000
        item = event(start + MS, cpu).cpu_idle
        item.cpu_id, item.state = cpu, 1
    # CPU 0: a timer IRQ ends idle and wakes the app, which runs 2 ms.
    t = start + 10 * MS
    item = event(t, 0).cpu_idle
    item.cpu_id, item.state = 0, IDLE_EXIT
    item = event(t + 1000, 0).irq_handler_entry
    item.irq, item.name = 11, "arch_timer"
    item = event(t + 2000, 0).hrtimer_expire_entry
    item.hrtimer, item.function = 1, 0xFFFFFFC0080A0000
    event(t + 3000, 0).hrtimer_expire_exit.hrtimer = 1
    item = event(t + 4000, 0).sched_waking
    item.pid, item.comm, item.prio, item.target_cpu = 300, "app", 120, 0
    item = event(t + 5000, 0).irq_handler_exit
    item.irq, item.ret = 11, 1
    switch(t + 10_000, 0, idle0, app)
    # The app wakes system_server on CPU 1 (a remote wakeup).
    item = event(t + MS, 0, 300).sched_waking
    item.pid, item.comm, item.prio, item.target_cpu = 400, "ss", 120, 1
    switch(t + 2 * MS + 10_000, 0, app, idle0)
    item = event(t + 2 * MS + 20_000, 0).cpu_idle
    item.cpu_id, item.state = 0, 1
    item = event(t + MS + 500, 1).cpu_idle
    item.cpu_id, item.state = 1, IDLE_EXIT
    switch(t + MS + 800, 1, idle1, server)
    switch(t + 5 * MS, 1, server, idle1)
    item = event(t + 5 * MS + 100, 1).cpu_idle
    item.cpu_id, item.state = 1, 1
    builder.trace.packet.sort(key=lambda packet: packet.timestamp)
    return builder.serialize()


class LightIngestTests(unittest.TestCase):
    def setUp(self):
        try:
            from perfetto.trace_builder.proto_builder import TraceProtoBuilder  # noqa: F401
            from perfetto.trace_processor import TraceProcessor  # noqa: F401
        except ImportError:
            self.skipTest("perfetto is unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_idle_iteration_gets_overshoot_and_wake_tables(self):
        from device_bench.ingest import ingest
        from device_bench.synth import make_raw

        raw = make_raw(self.root / "raw", "A", seed=4)
        meta = json.loads((raw / "meta.json").read_text(encoding="utf-8"))
        meta["clusters"] = [
            {"id": 0, "cpus": [0], "freqs_khz": [300_000, 600_000, 1_200_000, 2_400_000]},
            {"id": 1, "cpus": [1], "freqs_khz": [300_000, 600_000, 1_200_000, 2_400_000]},
        ]
        (raw / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        start = 1_000 * MS
        end = start + 32 * MS
        (raw / "raw" / "S0-9.perfetto-trace").write_bytes(_light_trace(start))
        (raw / "raw" / "S0-9.wakeup.csv").write_text(
            ",".join(WAKEUP_COLUMNS) + "\nstart,alarmtimer,1,1,0,0,5,0\n"
            "end,alarmtimer,3,3,1,0,25,0\n", encoding="utf-8",
        )
        record = {"scenario": "S0", "kind": "idle", "rep": 9, "start_ns": start,
                  "end_ns": end, "status": "ok", "trace": "raw/S0-9.perfetto-trace",
                  "wakeup_sources": "raw/S0-9.wakeup.csv"}
        (raw / "iterations.json").write_text(json.dumps([record]), encoding="utf-8")
        result = ingest(raw, self.root / "out")
        db = sqlite3.connect(result.db_path)
        self.addCleanup(db.close)
        sources = db.execute(
            "SELECT cluster, cause, source, target, count FROM wake_sources ORDER BY cluster"
        ).fetchall()
        self.assertEqual(sources, [
            (0, "timer", "0xffffffc0080a0000", "app:com.example.app", 1),
            (1, "ipi", "app:com.example.app", "proc:system_server", 1),
        ])
        wakeups = dict(((w, e), c) for w, e, c in db.execute(
            "SELECT waker, wakee, count FROM task_wakeups"))
        self.assertEqual(wakeups[("app:com.example.app", "proc:system_server")], 1)
        values = dict(db.execute("SELECT name, value FROM metrics"))
        seconds = 32 * MS / 1e9
        self.assertAlmostEqual(values["idle_exits_per_s"], 2 / seconds)
        self.assertAlmostEqual(values["idle_exits_c1_per_s"], 1 / seconds)
        self.assertAlmostEqual(values["task_wakeups_per_s"], 2 / seconds)
        # 2 ms at 2.4 GHz in a 16 ms window needs 600 MHz: all active time is over.
        self.assertAlmostEqual(values["freq_over_c0_pct"], 100)
        self.assertAlmostEqual(values["freq_excess_c0_mhz"], 1800)
        self.assertEqual(values["ws_activations"], 2)
        self.assertAlmostEqual(values["ws_active_s"], 0.02)
        from device_bench.report import build_report

        text = build_report(self.root / "out").read_text(encoding="utf-8")
        self.assertIn("### Wakeup sources: B S0", text)
        self.assertIn("| timer | 0xffffffc0080a0000 | app:com.example.app | 31.25 |", text)
        self.assertIn("| alarmtimer | 2 | 0.02 |", text)


if __name__ == "__main__":
    unittest.main()
