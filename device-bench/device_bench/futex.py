# SPDX-License-Identifier: Apache-2.0
"""Futex wakeups: how long a thread woken through a futex waits to run.

A futex wakeup is a runnable transition whose waker was inside a sys_futex
call at that moment; it needs the raw_syscalls events, filtered to
sys_futex. Its queue time is the length of that runnable row. The target
threads are those of the repetition's package and of the packages started in
it. Two numbers judge the futex wake boost gate: the P95 queue time of the
target threads, and, inside trace startups, the share of the started app's
main-thread runnable time that follows a futex wakeup.

The trace does not show which threads WALT treats as MVP, so the P95 covers
MVP and non-MVP threads alike.
"""

from bisect import bisect_right
from collections import defaultdict
import statistics
from typing import Any

from .chain import belongs

FUTEX_METRICS: dict[str, tuple[str, str | None]] = {
    "futex_wakes_per_s": ("1/s", None),
    "futex_queue_p95_ms": ("ms", "lower"),
    "futex_main_share_pct": ("%", "lower"),
}

FUTEX_SQL = """
SELECT tt.utid, s.ts, s.dur
FROM slice s JOIN thread_track tt ON tt.id = s.track_id
WHERE s.name = 'sys_futex' AND s.ts < {end}
  AND (s.dur < 0 OR s.ts + s.dur >= {start})
ORDER BY tt.utid, s.ts
"""
ANY_CALL_SQL = "SELECT 1 AS found FROM slice WHERE name = 'sys_futex' LIMIT 1"
PROCESS_SQL = "SELECT upid, name FROM process WHERE name IS NOT NULL"
RUNNABLE_SQL = """
SELECT r.utid, t.tid, p.pid, p.name AS process, r.ts, r.dur, r.state,
       r.waker_utid
FROM thread_state r
JOIN thread t USING (utid)
JOIN process p USING (upid)
WHERE r.state IN ('R', 'R+') AND r.dur > 0 AND p.upid IN ({upids})
  AND r.ts < {end} AND r.ts + r.dur > {start}
ORDER BY r.utid, r.ts
"""


def _merge(windows: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for left, right in sorted(windows):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return [(left, right) for left, right in merged]


def _overlap(left: int, right: int, windows: list[tuple[int, int]]) -> int:
    return sum(max(0, min(right, b) - max(left, a)) for a, b in windows)


def futex_values(
    calls: list[tuple[int, int, int]], runnable: list[dict],
    startups: list[tuple], start: int, end: int,
) -> dict[str, float]:
    """Metrics from sys_futex calls (utid, ts, dur; dur < 0 = never returned),
    runnable rows of the target threads (RUNNABLE_SQL), and trace startups
    (package, type, ts, dur) inside the repetition."""
    by_thread: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for utid, ts, dur in calls:
        by_thread[utid].append((ts, ts + dur if dur >= 0 else end))
    starts = {utid: [call[0] for call in rows] for utid, rows in by_thread.items()}

    def in_futex(utid: int | None, ts: int) -> bool:
        if utid is None or utid not in by_thread:
            return False
        index = bisect_right(starts[utid], ts) - 1
        return index >= 0 and by_thread[utid][index][1] >= ts

    windows: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for package, _, ts, dur in startups:
        windows[package].append((ts, ts + dur))
    windows = {package: _merge(rows) for package, rows in windows.items()}
    queues = []
    main_all = main_futex = 0
    for row in runnable:
        futex = row["state"] == "R" and in_futex(row["waker_utid"], row["ts"])
        if futex and start <= row["ts"] < end:
            queues.append(row["dur"] / 1e6)
        if row["tid"] != row["pid"] or row["process"] not in windows:
            continue
        inside = _overlap(row["ts"], row["ts"] + row["dur"], windows[row["process"]])
        main_all += inside
        if futex:
            main_futex += inside
    values: dict[str, float] = {"futex_wakes_per_s": len(queues) / ((end - start) / 1e9)}
    if len(queues) == 1:
        values["futex_queue_p95_ms"] = queues[0]
    elif queues:
        values["futex_queue_p95_ms"] = statistics.quantiles(
            queues, n=20, method="inclusive"
        )[-1]
    if main_all:
        values["futex_main_share_pct"] = 100 * main_futex / main_all
    return values


def read_futex(
    tp: Any, start: int, end: int, package: str | None, startups: list[tuple],
    notes: list[str],
) -> dict | None:
    """Run the futex queries on an open trace; None when the trace has no
    sys_futex call or the repetition has no target process."""
    packages = {row[0] for row in startups}
    if package:
        packages.add(package)
    if not packages:
        return None
    bounds = {"start": int(start), "end": int(end)}
    try:
        if not list(tp.query(ANY_CALL_SQL)):
            # Only a real scheduler trace is expected to carry the syscall events.
            if startups and list(tp.query("SELECT 1 AS found FROM sched LIMIT 1")):
                notes.append(
                    "futex: no sys_futex calls in the trace (needs raw_syscalls events)"
                )
            return None
        calls = [(row.utid, row.ts, row.dur)
                 for row in tp.query(FUTEX_SQL.format(**bounds))]
        upids = sorted(row.upid for row in tp.query(PROCESS_SQL)
                       if belongs(row.name, None, packages))
    except Exception as exc:
        notes.append(f"trace futex: {type(exc).__name__}: {exc}")
        return None
    if not upids:
        return None
    try:
        runnable = [vars(row) for row in tp.query(RUNNABLE_SQL.format(
            upids=", ".join(str(int(upid)) for upid in upids), **bounds,
        ))]
    except Exception as exc:
        notes.append(f"trace futex runnable: {type(exc).__name__}: {exc}")
        return None
    return {"values": futex_values(calls, runnable, startups, start, end)}
