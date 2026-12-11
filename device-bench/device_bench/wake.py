# SPDX-License-Identifier: Apache-2.0
"""Wakeup sources: what brings CPUs out of idle, who wakes whom, and wakelocks.

Each CPU idle exit is attributed to the first event on that CPU before it
enters idle again. A hard IRQ gives "timer" if it contains an hrtimer callback,
"ipi" if it is a recognized IPI with a task switch, or "irq" otherwise.
A task switch that comes first gives "ipi". Both IPI cases use the last recorded
waker if available. With neither an IRQ nor a task switch, the cause is "unknown".
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
import io
from pathlib import Path
import re

from .rawdir import RawContractError
from .samples import open_binary

WAKE_METRICS: dict[str, tuple[str, str | None]] = {
    "idle_exits_per_s": ("1/s", "lower"),
    "idle_exits_c*_per_s": ("1/s", "lower"),
    "task_wakeups_per_s": ("1/s", "lower"),
    "ws_activations": ("count", "lower"),
    "ws_active_s": ("s", "lower"),
}

# The cpu_idle tracepoint reports PWR_EVENT_EXIT ((u32)-1) on idle exit.
IDLE_EXIT = 4294967295
IPI_NAMES = {"IPI", "ipi"}

IDLE_SQL = """
SELECT c.ts, t.cpu, c.value
FROM counter c JOIN cpu_counter_track t ON t.id = c.track_id
WHERE t.name = 'cpuidle' AND c.ts < {end}
ORDER BY t.cpu, c.ts, c.id
"""
IRQ_SQL = """
SELECT s.ts, s.dur, s.name, t.type, EXTRACT_ARG(t.dimension_arg_set_id, 'cpu') AS cpu
FROM slice s JOIN track t ON t.id = s.track_id
WHERE t.type IN ('cpu_irq', 'cpu_hrtimer') AND s.ts < {end} AND s.ts + s.dur >= {start}
ORDER BY s.ts
"""
WAKING_SQL = """
SELECT ts, utid, waker_utid
FROM thread_state
WHERE state = 'R' AND ts < {end}
ORDER BY utid, ts
"""
THREADS_SQL = """
SELECT t.utid, t.tid, t.name AS thread, p.pid, p.name AS process,
       pp.pid AS ppid
FROM thread t
LEFT JOIN process p USING (upid)
LEFT JOIN process pp ON pp.upid = p.parent_upid
"""

WAKEUP_COLUMNS = (
    "phase", "name", "active_count", "event_count", "wakeup_count",
    "expire_count", "total_time_ms", "prevent_suspend_time_ms",
)
_COUNTERS = WAKEUP_COLUMNS[2:]


def group_name(row: dict | None) -> str:
    """Group a thread as unknown, irq, kthread:<name>, thread:<name>, app:<package>, or proc:<name>."""
    if row is None:
        return "unknown"
    if row.get("tid") == 0:
        return "irq"
    pid, ppid = row.get("pid"), row.get("ppid")
    thread = row.get("thread") or ""
    process = row.get("process") or ""
    if 2 in (row.get("tid"), pid, ppid):
        return "kthread:" + (re.sub(r"\d+", "*", thread) or "?")
    if not process:
        return "thread:" + (re.sub(r"\d+", "*", thread) or "?")
    if not process.startswith("/") and "." in process:
        return "app:" + process.split(":", 1)[0]
    return "proc:" + (process.rsplit("/", 1)[-1].split(" ", 1)[0] or "?")


def _irq_name(name: str) -> str:
    match = re.fullmatch(r"IRQ \((.*)\)", name or "")
    return match.group(1) if match else (name or "?")


def wake_sources(
    idle: list[tuple[int, int, float]], irqs: list[dict],
    switches: list[tuple[int, int, int]], wakings: list[tuple[int, int, int | None]],
    groups: dict[int, str], clusters: dict[int, int], start: int, end: int,
    notes: list[str],
) -> tuple[list[tuple], list[tuple]]:
    """Return wake_sources (cluster, cause, source, target, count) and
    task_wakeups (waker, wakee, count) rows for [start, end).

    idle: (ts, cpu, value) cpuidle samples; irqs: rows of IRQ_SQL; switches:
    (ts, cpu, utid) switch-ins of non-idle tasks; wakings: (ts, utid,
    waker_utid) runnable transitions.
    """
    def group(utid: int | None) -> str:
        return "unknown" if utid is None else groups.get(utid, "unknown")

    hard: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    timers: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    for row in irqs:
        if row["cpu"] is None:
            continue
        target = hard if row["type"] == "cpu_irq" else timers
        target[int(row["cpu"])].append((row["ts"], row["ts"] + max(0, row["dur"]), row["name"]))
    if not hard:
        notes.append("wake: no IRQ events; idle exits are attributed by the next task only")
    by_cpu_switch: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for ts, cpu, utid in switches:
        by_cpu_switch[cpu].append((ts, utid))
    waking_times: dict[int, list[int]] = defaultdict(list)
    waking_by: dict[int, list[int | None]] = defaultdict(list)
    tasks: dict[tuple[str, str], int] = defaultdict(int)
    for ts, utid, waker in wakings:
        waking_times[utid].append(ts)
        waking_by[utid].append(waker)
        if start <= ts < end:
            tasks[(group(waker), group(utid))] += 1

    def waker_of(utid: int, ts: int) -> str:
        index = bisect_right(waking_times.get(utid, []), ts) - 1
        return group(waking_by[utid][index]) if index >= 0 else "unknown"

    by_cpu_idle: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for ts, cpu, value in idle:
        by_cpu_idle[cpu].append((ts, value))
    counts: dict[tuple, int] = defaultdict(int)
    for cpu, samples in by_cpu_idle.items():
        cluster = clusters.get(cpu)
        if cluster is None:
            continue
        cpu_hard = sorted(hard.get(cpu, []))
        cpu_timers = sorted(timers.get(cpu, []))
        cpu_switch = by_cpu_switch.get(cpu, [])
        hard_ts = [item[0] for item in cpu_hard]
        timer_ts = [item[0] for item in cpu_timers]
        switch_ts = [item[0] for item in cpu_switch]
        for index, (ts, value) in enumerate(samples):
            if value != IDLE_EXIT or not start <= ts < end:
                continue
            stop, after = end, index + 1
            while after < len(samples):
                if samples[after][1] != IDLE_EXIT:
                    stop = samples[after][0]
                    break
                after += 1
            i = bisect_left(hard_ts, ts)
            irq = cpu_hard[i] if i < len(cpu_hard) and cpu_hard[i][0] < stop else None
            j = bisect_left(switch_ts, ts)
            task = cpu_switch[j] if j < len(cpu_switch) and cpu_switch[j][0] < stop else None
            target = group(task[1]) if task else "(none)"
            if irq and (task is None or irq[0] <= task[0]):
                name = _irq_name(irq[2])
                k = bisect_left(timer_ts, irq[0])
                if k < len(cpu_timers) and cpu_timers[k][0] <= irq[1]:
                    cause, source = "timer", cpu_timers[k][2]
                elif name in IPI_NAMES and task:
                    cause, source = "ipi", waker_of(task[1], task[0])
                else:
                    cause, source = "irq", name
            elif task:
                cause, source = "ipi", waker_of(task[1], task[0])
            else:
                cause, source = "unknown", "(none)"
            counts[(cluster, cause, source, target)] += 1
    return (
        [(*key, count) for key, count in sorted(counts.items())],
        [(*key, count) for key, count in sorted(tasks.items())],
    )


def read_wakeup_sources(path: Path) -> list[tuple]:
    """Per-name deltas (end - start) of /sys/class/wakeup counters.

    Sources that share a name are summed; a name missing at the start counts
    from zero. Counters that went backwards are rejected.
    """
    try:
        with open_binary(path) as stream:
            text = stream.read().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise RawContractError(f"Cannot read wakeup sources: {exc}") from exc
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or tuple(header) != WAKEUP_COLUMNS:
        raise RawContractError("wakeup sources: unexpected header")
    totals: dict[str, dict[str, list[int]]] = {
        "start": defaultdict(lambda: [0] * len(_COUNTERS)),
        "end": defaultdict(lambda: [0] * len(_COUNTERS)),
    }
    for number, row in enumerate(reader, 2):
        if not row:
            continue
        if len(row) != len(WAKEUP_COLUMNS) or row[0] not in totals or not row[1]:
            raise RawContractError(f"wakeup sources line {number}: bad row")
        try:
            values = [int(value) for value in row[2:]]
        except ValueError as exc:
            raise RawContractError(f"wakeup sources line {number}: {exc}") from exc
        if any(value < 0 for value in values):
            raise RawContractError(f"wakeup sources line {number}: negative counter")
        bucket = totals["start" if row[0] == "start" else "end"][row[1]]
        for position, value in enumerate(values):
            bucket[position] += value
    rows = []
    for name, after in sorted(totals["end"].items()):
        before = totals["start"].get(name, [0] * len(_COUNTERS))
        delta = [b - a for a, b in zip(before, after)]
        if any(value < 0 for value in delta):
            continue
        if any(delta):
            rows.append((name, *delta))
    return rows


def wake_metrics(
    sources: list[tuple], tasks: list[tuple], wakeups: list[tuple],
    duration_ns: int, coverage: dict,
) -> dict[str, float]:
    """Metrics from wake_sources, task_wakeups and kernel_wakeups rows.

    coverage says which inputs were present: "idle_clusters" (cluster ids
    with cpuidle samples), "tasks" and "wakeup_sources" (booleans).
    """
    seconds = duration_ns / 1e9
    values: dict[str, float] = {}
    idle_clusters = coverage.get("idle_clusters") or []
    if idle_clusters:
        per_cluster = {cid: 0 for cid in idle_clusters}
        for cluster, _, _, _, count in sources:
            per_cluster[cluster] = per_cluster.get(cluster, 0) + count
        values["idle_exits_per_s"] = sum(per_cluster.values()) / seconds
        for cluster, count in sorted(per_cluster.items()):
            values[f"idle_exits_c{cluster}_per_s"] = count / seconds
    if coverage.get("tasks"):
        values["task_wakeups_per_s"] = sum(row[-1] for row in tasks) / seconds
    if coverage.get("wakeup_sources"):
        values["ws_activations"] = sum(row[1] for row in wakeups)
        values["ws_active_s"] = sum(row[5] for row in wakeups) / 1000
    return values
