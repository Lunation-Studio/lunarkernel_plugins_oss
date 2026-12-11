# SPDX-License-Identifier: Apache-2.0
"""Frequency overshoot: chosen cluster frequency against per-window demand.

For every cluster and every window, the demand is the frequency at which the
busiest CPU of the cluster would have run the work it did in that window at
TARGET_BUSY utilization, assuming cycles scale with frequency. The needed
frequency is the lowest OPP that meets demand, capped at the highest OPP.
Bin time with any CPU busy by (actual frequency, needed frequency).
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
import math

# Same 80% busy target as the 1.25 margin of schedutil and WALT's governor.
TARGET_BUSY = 0.8
DEFAULT_WINDOW_NS = 16_000_000

FREQ_METRICS: dict[str, tuple[str, str | None]] = {
    "freq_over_c*_pct": ("%", "lower"),
    "freq_excess_c*_mhz": ("MHz", "lower"),
    "cluster_c*_active_pct": ("%", None),
}

# Busy slices: everything the scheduler ran except the idle task (tid 0).
SCHED_SQL = """
SELECT s.ts, s.dur, s.cpu, s.utid
FROM sched s JOIN thread t USING (utid)
WHERE s.dur > 0 AND t.tid != 0 AND s.ts < {end} AND s.ts + s.dur > {start}
ORDER BY s.cpu, s.ts
"""


def window_ns(meta: dict) -> int:
    """Scheduler window from meta.sched.window_ns, or WALT's 16 ms default."""
    value = (meta.get("sched") or {}).get("window_ns")
    if type(value) is int and 1_000_000 <= value <= 1_000_000_000:
        return value
    return DEFAULT_WINDOW_NS


def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for left, right in sorted(intervals):
        if right <= left:
            continue
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return [(left, right) for left, right in merged]


def _steps(points: list[tuple[int, float]], times: list[int], left: int, right: int):
    """Yield (a, b, value) pieces of a step function clipped to [left, right).

    times holds the timestamps of points, precomputed once per track.
    """
    index = bisect_right(times, left) - 1
    if index < 0:
        index = 0
        left = max(left, times[0]) if times else right
    while left < right and index < len(points):
        stop = points[index + 1][0] if index + 1 < len(points) else right
        stop = min(stop, right)
        if stop > left:
            yield left, stop, points[index][1]
        left = max(left, stop)
        index += 1


def _windows(left: int, right: int, window: int):
    """Yield (window index, a, b) pieces of [left, right) on absolute windows."""
    while left < right:
        index = left // window
        stop = min(right, (index + 1) * window)
        yield index, left, stop
        left = stop


def freq_demand(
    busy: list[tuple[int, int, int]], freqs: list[tuple[int, int, float]],
    clusters: list[dict], start: int, end: int, window: int, notes: list[str],
) -> tuple[list[tuple[int, int, int, int]], list[int]]:
    """Return (cluster, freq_khz, needed_khz, active_ns) rows and the ids of
    the clusters that could be analyzed.

    busy holds (ts, dur, cpu) scheduler slices of non-idle tasks; freqs holds
    (ts, cpu, freq_khz) cpufreq counter samples.
    """
    by_cpu_busy: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for ts, dur, cpu in busy:
        left, right = max(start, ts), min(end, ts + dur)
        if right > left:
            by_cpu_busy[cpu].append((left, right))
    by_cpu_freq: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for ts, cpu, value in freqs:
        by_cpu_freq[cpu].append((ts, value))
    rows, analyzed = [], []
    for cluster in clusters:
        cpus = sorted(cluster.get("cpus") or [])
        opps = sorted(set(cluster.get("freqs_khz") or []))
        cid = cluster["id"]
        track = next((by_cpu_freq[cpu] for cpu in cpus if by_cpu_freq.get(cpu)), None)
        if not cpus or not opps or track is None:
            notes.append(f"freq demand: cluster {cid} lacks CPUs, OPPs or cpufreq samples")
            continue
        track = sorted(track)
        times = [ts for ts, _ in track]
        analyzed.append(cid)
        if track[0][0] > start:
            notes.append(f"freq demand: cluster {cid} has no frequency before "
                         f"{(track[0][0] - start) / 1e9:.3f} s; that time is skipped")
        cycles: dict[int, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        intervals = []
        for cpu in cpus:
            for left, right in _merge(by_cpu_busy.get(cpu, [])):
                intervals.append((left, right))
                for a, b, khz in _steps(track, times, left, right):
                    for index, c, d in _windows(a, b, window):
                        cycles[index][cpu] += (d - c) * khz
        needed: dict[int, int] = {}
        for index, per_cpu in cycles.items():
            length = min(end, (index + 1) * window) - max(start, index * window)
            demand = max(per_cpu.values()) / length / TARGET_BUSY
            position = bisect_left(opps, math.ceil(demand - 1e-6))
            needed[index] = opps[min(position, len(opps) - 1)]
        bins: dict[tuple[int, int], int] = defaultdict(int)
        for left, right in _merge(intervals):
            for a, b, khz in _steps(track, times, left, right):
                for index, c, d in _windows(a, b, window):
                    bins[(int(khz), needed[index])] += d - c
        rows.extend(
            (cid, freq, need, active) for (freq, need), active in sorted(bins.items())
        )
    return rows, analyzed


def freq_metrics(
    rows: list[tuple[int, int, int, int]], duration_ns: int, clusters: list[int],
) -> dict[str, float]:
    """Per-cluster overshoot metrics from freq_demand rows of analyzed clusters."""
    totals: dict[int, list[float]] = {cid: [0.0, 0.0, 0.0] for cid in clusters}
    for cluster, freq, need, active in rows:
        total = totals.setdefault(cluster, [0.0, 0.0, 0.0])
        total[0] += active
        if freq > need:
            total[1] += active
            total[2] += (freq - need) * active
    values = {}
    for cluster, (active, over, excess) in sorted(totals.items()):
        values[f"cluster_c{cluster}_active_pct"] = 100 * active / duration_ns
        if active > 0:
            values[f"freq_over_c{cluster}_pct"] = 100 * over / active
            values[f"freq_excess_c{cluster}_mhz"] = excess / active / 1000
    return values
