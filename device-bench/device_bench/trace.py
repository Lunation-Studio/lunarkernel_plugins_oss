# SPDX-License-Identifier: Apache-2.0
"""Read standard Perfetto tables using fixed, trusted SQL."""

from collections import defaultdict
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any

from .chain import is_key_thread, state_group
from . import freqdemand, wake
from .futex import read_futex
from .placement import read_placement
from .rawdir import RawIteration
from .samples import open_binary

# Kinds whose traces get frequency overshoot and wakeup source analysis:
# light load with the screen on (S0) and screen off (S8).
LIGHT_KINDS = {"idle", "standby"}

ACTUAL_SQL = """
SELECT a.id, a.ts, a.dur, a.upid, a.layer_name AS layer,
       p.name AS process, a.surface_frame_token, a.display_frame_token,
       a.jank_type, a.present_type
FROM actual_frame_timeline_slice a
LEFT JOIN process p ON p.upid = a.upid
WHERE a.dur >= 0
ORDER BY a.ts, a.id
"""
EXPECTED_SQL = """
SELECT ts, dur, upid, layer_name AS layer,
       surface_frame_token, display_frame_token
FROM expected_frame_timeline_slice
WHERE dur >= 0
ORDER BY ts, id
"""
STARTUPS_SQL = """
INCLUDE PERFETTO MODULE android.startup.startups;
SELECT ts, dur, package, startup_type AS type
FROM android_startups WHERE dur >= 0
ORDER BY ts, startup_id
"""
LMK_SQL = """
INCLUDE PERFETTO MODULE android.memory.lmk;
SELECT ts, process_name AS process, pid, oom_score_adj AS oom_adj
FROM android_lmk_events
ORDER BY ts, pid
"""
CPUFREQ_SQL = """
SELECT c.ts, LEAD(c.ts) OVER (PARTITION BY c.track_id ORDER BY c.ts, c.id) AS next_ts,
       t.cpu, c.value AS freq_khz
FROM counter c JOIN cpu_counter_track t ON t.id = c.track_id
WHERE t.name = 'cpufreq'
ORDER BY t.cpu, c.ts, c.id
"""
THREAD_STATE_SQL = """
SELECT s.ts, s.dur, s.state, s.cpu, t.tid, t.name AS thread,
       p.pid, p.name AS process
FROM thread_state s
JOIN thread t USING (utid)
LEFT JOIN process p USING (upid)
WHERE s.dur > 0
  AND (t.tid = p.pid OR t.name IN
       ('RenderThread', 'RenderEngine', 'android.anim', 'android.display'))
ORDER BY s.ts
"""


@dataclass
class TraceRows:
    """Rows ready for insertion, without iteration_id."""

    frames: list[tuple] = field(default_factory=list)
    launches: list[tuple] = field(default_factory=list)
    kills: list[tuple] = field(default_factory=list)
    cpufreq_residency: list[tuple] = field(default_factory=list)
    startups: list[tuple] = field(default_factory=list)
    thread_states: list[tuple] = field(default_factory=list)
    freq_demand: list[tuple] = field(default_factory=list)
    wake_sources: list[tuple] = field(default_factory=list)
    task_wakeups: list[tuple] = field(default_factory=list)
    # Which light-load inputs the trace had, kept for the metric step.
    light: dict | None = None
    # Cluster placement and futex wakeup results (placement.py, futex.py).
    placement: dict | None = None
    futex: dict | None = None


def query_rows(
    tp: Any, sql: str, notes: list[str], label: str,
) -> list[dict]:
    """Run one constant query; record unavailable tables or modules."""
    try:
        return [vars(row) for row in tp.query(sql)]
    except Exception as exc:
        notes.append(f"trace {label}: {type(exc).__name__}: {exc}")
        return []


def _frame_key(row: dict) -> tuple:
    surface = row["surface_frame_token"]
    if surface is not None:
        return (row["upid"], row["layer"], "surface", surface)
    return (row["upid"], row["layer"], "display", row["display_frame_token"])


def read_trace(
    path: Path, iteration: RawIteration, meta: dict, notes: list[str],
    *, tp_shell: str | None = None, chain_owners: set[str] | None = None,
) -> TraceRows:
    """Extract events within the repetition using the standard Python API.

    With chain_owners (the launcher and the tapped packages of a launch chain),
    also aggregate the thread states of their key threads.
    """
    result = TraceRows()
    states: list[dict] = []
    light = iteration.kind in LIGHT_KINDS
    busy, idle, irqs, wakings, threads = [], [], [], [], []
    bounds = {"start": int(iteration.start_ns), "end": int(iteration.end_ns)}
    try:
        from perfetto.trace_processor import TraceProcessor, TraceProcessorConfig

        config = TraceProcessorConfig(
            bin_path=tp_shell or os.environ.get("DEVICE_BENCH_TP_SHELL") or None
        )
        with open_binary(path) as stream:
            with TraceProcessor(trace=stream, config=config) as tp:
                actual = query_rows(tp, ACTUAL_SQL, notes, "actual frames")
                expected = query_rows(tp, EXPECTED_SQL, notes, "expected frames")
                launches = query_rows(tp, STARTUPS_SQL, notes, "startups")
                kills = query_rows(tp, LMK_SQL, notes, "lmk")
                frequencies = query_rows(tp, CPUFREQ_SQL, notes, "cpufreq")
                if chain_owners is not None:
                    states = query_rows(tp, THREAD_STATE_SQL, notes, "thread states")
                if light:
                    busy = query_rows(
                        tp, freqdemand.SCHED_SQL.format(**bounds), notes, "sched"
                    )
                    idle = query_rows(tp, wake.IDLE_SQL.format(**bounds), notes, "cpuidle")
                    irqs = query_rows(tp, wake.IRQ_SQL.format(**bounds), notes, "irqs")
                    wakings = query_rows(
                        tp, wake.WAKING_SQL.format(**bounds), notes, "wakings"
                    )
                    threads = query_rows(tp, wake.THREADS_SQL, notes, "threads")
                placement = read_placement(
                    tp, bounds["start"], bounds["end"], meta.get("clusters") or [], notes
                )
                startups = [
                    (row["package"], row["type"], row["ts"], row["dur"])
                    for row in launches
                    if bounds["start"] <= row["ts"] < bounds["end"] and row["package"]
                ]
                futex = read_futex(
                    tp, bounds["start"], bounds["end"], iteration.package, startups, notes
                )
    except Exception as exc:
        notes.append(f"trace open: {type(exc).__name__}: {exc}")
        return result
    result.placement, result.futex = placement, futex
    start, end = iteration.start_ns, iteration.end_ns
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for row in expected:
        by_key[_frame_key(row)].append(row)
    for row in actual:
        if not start <= row["ts"] < end:
            continue
        candidates = by_key.get(_frame_key(row), [])
        exp = min(candidates, key=lambda e: abs(e["ts"] - row["ts"])) if candidates else {}
        result.frames.append((
            row["layer"], row["process"], exp.get("ts"), exp.get("dur"),
            row["ts"], row["dur"], row["jank_type"], row["present_type"],
        ))
    result.launches = [
        (row["package"], row["type"], row["dur"] / 1e6, "trace")
        for row in launches if start <= row["ts"] < end and row["package"]
    ]
    result.startups = startups
    result.kills = [
        (row["ts"], row["process"], row["pid"], row["oom_adj"], "trace")
        for row in kills if start <= row["ts"] < end
    ]
    cpu_clusters = {
        cpu: cluster["id"] for cluster in meta.get("clusters") or []
        for cpu in cluster.get("cpus") or []
    }
    residency: dict[tuple[int, int], int] = defaultdict(int)
    unknown = set()
    for row in frequencies:
        left = max(start, row["ts"])
        right = min(end, row["next_ts"] if row["next_ts"] is not None else end)
        if right <= left:
            continue
        cluster = cpu_clusters.get(row["cpu"])
        if cluster is None:
            unknown.add(row["cpu"])
            continue
        residency[(cluster, int(row["freq_khz"]))] += right - left
    if unknown:
        notes.append(f"cpufreq: CPUs without a cluster mapping: {sorted(unknown)}")
    result.cpufreq_residency = [
        (cluster, freq, duration)
        for (cluster, freq), duration in sorted(residency.items())
    ]
    if light:
        _light(result, meta, iteration, cpu_clusters, frequencies,
               busy, idle, irqs, wakings, threads, notes)
    totals: dict[tuple, int] = defaultdict(int)
    for row in states:
        if not is_key_thread(row, chain_owners or set()):
            continue
        left, right = max(start, row["ts"]), min(end, row["ts"] + row["dur"])
        if right <= left:
            continue
        group = state_group(row["state"])
        cluster = cpu_clusters.get(row["cpu"]) if group == "running" else None
        thread = "main" if row["tid"] == row["pid"] else row["thread"]
        totals[(row["process"], thread, group, cluster)] += right - left
    result.thread_states = [
        (process, thread, group, cluster, duration)
        for (process, thread, group, cluster), duration in sorted(
            totals.items(), key=lambda item: tuple(str(part) for part in item[0])
        )
    ]
    return result


def _light(
    result: TraceRows, meta: dict, iteration: RawIteration,
    cpu_clusters: dict[int, int], frequencies: list[dict], busy: list[dict],
    idle: list[dict], irqs: list[dict], wakings: list[dict], threads: list[dict],
    notes: list[str],
) -> None:
    if not busy and not idle:
        # No scheduler data at all (for example, a synthetic or atrace-only trace).
        return
    start, end = iteration.start_ns, iteration.end_ns
    window = freqdemand.window_ns(meta)
    result.freq_demand, analyzed = freqdemand.freq_demand(
        [(row["ts"], row["dur"], row["cpu"]) for row in busy],
        [(row["ts"], row["cpu"], row["freq_khz"]) for row in frequencies],
        meta.get("clusters") or [], start, end, window, notes,
    )
    groups = {row["utid"]: wake.group_name(row) for row in threads}
    idle_rows = [(row["ts"], row["cpu"], row["value"]) for row in idle]
    if not idle_rows:
        notes.append("wake: no cpuidle samples")
    result.wake_sources, result.task_wakeups = wake.wake_sources(
        idle_rows, irqs,
        [(row["ts"], row["cpu"], row["utid"]) for row in busy],
        [(row["ts"], row["utid"], row["waker_utid"]) for row in wakings],
        groups, cpu_clusters, start, end, notes,
    )
    result.light = {
        "window_ns": window,
        "freq_clusters": analyzed,
        "idle_clusters": sorted({
            cpu_clusters[cpu] for _, cpu, _ in idle_rows if cpu in cpu_clusters
        }),
        "tasks": bool(busy),
    }
