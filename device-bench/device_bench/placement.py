# SPDX-License-Identifier: Apache-2.0
"""Cluster placement: how much processes spread over clusters.

These four cluster placement measurements use repetitions with scheduler
data and at least two clusters:

- cross share: in 100 ms buckets, the runtime of a user process outside the
  cluster where it ran most in that bucket;
- cross migrations: consecutive running slices of a user thread on different
  clusters;
- same-process wakeups: a thread woken by another thread of its process, and
  whether the waker and the wakee ran on different clusters;
- big-cluster wakes: a CPU of the big cluster (highest top frequency) starts a
  task on that CPU's first recorded slice or after more than 50 us of idle.
  Every other CPU in the cluster must be idle. Classify the other threads
  of the same process within 50 ms as on big, only on other clusters ("lone"),
  or nothing.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import Any

BUCKET_NS = 100_000_000
GAP_NS = 50_000
NEAR_NS = 50_000_000
CROSS_LIMIT_PCT = 15
# Processes of the collector itself; they are left out of the busiest five
# and of the big-cluster wake shares.
COLLECTOR = {"traced_probes", "traced", "perfetto", "awk", "sleep", "toybox", "sh", "cat"}

PLACEMENT_METRICS: dict[str, tuple[str, str | None]] = {
    "cross_pct": ("%", None),
    "cross_top5": ("count", None),
    "cross_migrations_per_s": ("1/s", None),
    "same_proc_wakeups_per_s": ("1/s", None),
    "same_proc_cross_pct": ("%", None),
    "big_wakes_per_s": ("1/s", None),
    "big_lone_wake_pct": ("%", None),
}

THREADS_SQL = """
SELECT t.utid, t.tid, t.name AS thread, t.upid, p.pid, p.name AS process,
       pp.pid AS ppid
FROM thread t
LEFT JOIN process p USING (upid)
LEFT JOIN process pp ON pp.upid = p.parent_upid
"""
BUCKET_SQL = """
SELECT t.upid, (s.ts - {start}) / {bucket} AS bucket, s.cpu, SUM(s.dur) AS dur
FROM sched s JOIN thread t USING (utid)
WHERE s.dur > 0 AND t.tid != 0 AND t.upid IS NOT NULL
  AND s.ts >= {start} AND s.ts < {end}
GROUP BY t.upid, bucket, s.cpu
"""
MIGRATION_SQL = """
SELECT utid, prev_cpu, cpu, COUNT(*) AS n
FROM (
  SELECT s.utid, s.cpu,
         LAG(s.cpu) OVER (PARTITION BY s.utid ORDER BY s.ts) AS prev_cpu
  FROM sched s JOIN thread t USING (utid)
  WHERE s.dur > 0 AND t.tid != 0 AND s.ts >= {start} AND s.ts < {end}
)
WHERE prev_cpu IS NOT NULL AND prev_cpu != cpu
GROUP BY utid, prev_cpu, cpu
"""
# The next state of a runnable row is read from rows up to 1 s after the end.
WAKEUP_SQL = """
WITH st AS (
  SELECT id, ts, utid, state, waker_id,
         LEAD(state) OVER (PARTITION BY utid ORDER BY ts) AS next_state,
         LEAD(cpu) OVER (PARTITION BY utid ORDER BY ts) AS next_cpu
  FROM thread_state
  WHERE ts >= {start} AND ts < {end} + 1000000000
)
SELECT st.utid, w.utid AS waker, w.cpu AS waker_cpu, st.next_cpu AS cpu,
       COUNT(*) AS n
FROM st JOIN thread_state w ON w.id = st.waker_id
WHERE st.state = 'R' AND st.next_state = 'Running' AND st.ts < {end}
  AND w.cpu IS NOT NULL AND st.next_cpu IS NOT NULL
GROUP BY st.utid, w.utid, w.cpu, st.next_cpu
"""
WAKERS_SQL = "SELECT 1 AS found FROM thread_state WHERE waker_id IS NOT NULL LIMIT 1"
BIG_SQL = """
SELECT s.cpu, s.ts, s.ts + s.dur AS stop, s.utid
FROM sched s JOIN thread t USING (utid)
WHERE s.dur > 0 AND t.tid != 0 AND s.cpu IN ({cpus})
  AND s.ts < {end} AND s.ts + s.dur > {start} - 1000000000
ORDER BY s.cpu, s.ts
"""
NEAR_SQL = """
SELECT t.upid, s.ts, s.utid, s.cpu
FROM sched s JOIN thread t USING (utid)
WHERE s.dur > 0 AND t.upid IN ({upids})
  AND s.ts >= {start} - {near} AND s.ts < {end} + {near}
ORDER BY t.upid, s.ts
"""


def big_cluster(clusters: list[dict]) -> dict | None:
    """The cluster with the highest top frequency (then the highest id).

    None when there are fewer than two clusters with CPUs.
    """
    usable = [cluster for cluster in clusters if cluster.get("cpus")]
    if len(usable) < 2:
        return None
    return max(usable, key=lambda c: (max(c.get("freqs_khz") or [0]), c["id"]))


def thread_info(rows: list[dict]) -> dict[int, dict]:
    """Per utid: upid, process name, and the kthread and collector flags.

    A kernel thread has no process, is pid 0 or 2, or is a child of kthreadd.
    """
    info = {}
    for row in rows:
        thread = row["thread"] or ""
        process = row["process"] or thread
        info[row["utid"]] = {
            "upid": row["upid"],
            "process": process,
            "main": row["tid"] == row["pid"],
            "kthread": (row["upid"] is None or row["pid"] in (0, 2)
                        or row["ppid"] == 2),
            "collector": (process.rsplit("/", 1)[-1] in COLLECTOR
                          or thread in COLLECTOR),
        }
    return info


def cross_share(
    buckets: list[tuple[int, int, int, int]], info: dict[int, dict],
    clusters: dict[int, int],
) -> tuple[dict[str, float], list[dict]]:
    """cross_pct and cross_top5 from (upid, bucket, cpu, dur) rows."""
    # A process takes its name and flags from its main thread when the trace has it.
    procs: dict[int, dict] = {}
    for thread in info.values():
        upid = thread["upid"]
        if upid is not None and (upid not in procs or thread["main"]):
            procs[upid] = thread
    runtime: dict[tuple[int, int], dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for upid, bucket, cpu, dur in buckets:
        proc = procs.get(upid)
        cluster = clusters.get(cpu)
        if proc is None or proc["kthread"] or cluster is None:
            continue
        runtime[(upid, bucket)][cluster] += dur
    total: dict[int, int] = defaultdict(int)
    off: dict[int, int] = defaultdict(int)
    for (upid, _), per_cluster in runtime.items():
        busy = sum(per_cluster.values())
        total[upid] += busy
        off[upid] += busy - max(per_cluster.values())
    values: dict[str, float] = {}
    if sum(total.values()):
        values["cross_pct"] = 100 * sum(off.values()) / sum(total.values())
    busiest = sorted(
        (upid for upid in total if not procs[upid]["collector"]),
        key=lambda upid: (-total[upid], upid),
    )[:5]
    top = [
        {"process": procs[upid]["process"], "run_s": total[upid] / 1e9,
         "cross_pct": 100 * off[upid] / total[upid]}
        for upid in busiest
    ]
    if total:
        values["cross_top5"] = sum(row["cross_pct"] >= CROSS_LIMIT_PCT for row in top)
    return values, top


def migrations(
    rows: list[tuple[int, int, int, int]], info: dict[int, dict],
    clusters: dict[int, int],
) -> int:
    """User-thread cluster changes from (utid, prev_cpu, cpu, n) rows."""
    count = 0
    for utid, prev_cpu, cpu, n in rows:
        thread = info.get(utid)
        if thread is None or thread["kthread"]:
            continue
        before, after = clusters.get(prev_cpu), clusters.get(cpu)
        if before is not None and after is not None and before != after:
            count += n
    return count


def same_process_wakeups(
    rows: list[tuple[int, int, int, int, int]], info: dict[int, dict],
    clusters: dict[int, int],
) -> tuple[int, int]:
    """(same-process wakeups, of which cross-cluster) from
    (utid, waker utid, waker cpu, wakee cpu, n) rows."""
    same = cross = 0
    for utid, waker, waker_cpu, cpu, n in rows:
        wakee, by = info.get(utid), info.get(waker)
        if (wakee is None or by is None or wakee["kthread"]
                or wakee["upid"] is None or wakee["upid"] != by["upid"]
                or utid == waker):
            continue
        same += n
        before, after = clusters.get(waker_cpu), clusters.get(cpu)
        if before is not None and after is not None and before != after:
            cross += n
    return same, cross


def big_wakes(
    slices: dict[int, list[tuple[int, int, int]]], cpus: list[int],
    start: int, end: int,
) -> list[tuple[int, int]]:
    """(ts, utid) of big-cluster wakes inside [start, end).

    slices maps each CPU of the cluster to its (ts, stop, utid) running
    slices sorted by ts. The first slice of a CPU counts as a wake.
    """
    starts = {cpu: [row[0] for row in slices.get(cpu, [])] for cpu in cpus}
    events = []
    for cpu in cpus:
        previous = None
        for ts, stop, utid in slices.get(cpu, []):
            woke = previous is None or ts - previous > GAP_NS
            previous = stop
            if not woke or not start <= ts < end:
                continue
            busy = False
            for other in cpus:
                if other == cpu:
                    continue
                index = bisect_right(starts[other], ts) - 1
                if index >= 0 and slices[other][index][1] > ts:
                    busy = True
                    break
            if not busy:
                events.append((ts, utid))
    return sorted(events)


def classify_wakes(
    events: list[tuple[int, int]], near: dict[int, list[tuple[int, int, int]]],
    info: dict[int, dict], big: set[int],
) -> tuple[dict[str, int], dict[str, int]]:
    """Class each wake; near maps upid to its (ts, utid, cpu) slices by ts.

    Returns the counts per class and the lone wakes per process.
    """
    classes = {"kthread": 0, "collector": 0, "proc_on_big": 0, "lone": 0,
               "proc_only_this_thread": 0}
    lone: dict[str, int] = defaultdict(int)
    times = {upid: [row[0] for row in rows] for upid, rows in near.items()}
    for ts, utid in events:
        thread = info.get(utid)
        if thread is None or thread["kthread"]:
            classes["kthread"] += 1
            continue
        if thread["collector"]:
            classes["collector"] += 1
            continue
        rows = near.get(thread["upid"], [])
        stamps = times.get(thread["upid"], [])
        other = on_big = False
        for index in range(bisect_left(stamps, ts - NEAR_NS), bisect_left(stamps, ts + NEAR_NS)):
            _, other_utid, cpu = rows[index]
            if other_utid == utid:
                continue
            other = True
            if cpu in big:
                on_big = True
                break
        if on_big:
            classes["proc_on_big"] += 1
        elif other:
            classes["lone"] += 1
            lone[thread["process"]] += 1
        else:
            classes["proc_only_this_thread"] += 1
    return classes, dict(lone)


def _tuples(tp: Any, sql: str, notes: list[str], label: str) -> list[tuple]:
    # Row attributes are set in column order, so values() follows SELECT.
    try:
        return [tuple(vars(row).values()) for row in tp.query(sql)]
    except Exception as exc:
        notes.append(f"trace {label}: {type(exc).__name__}: {exc}")
        return []


def read_placement(
    tp: Any, start: int, end: int, clusters: list[dict], notes: list[str],
) -> dict | None:
    """Run the placement queries on an open trace.

    Returns {"big_cluster", "values", "top_cross", "top_lone"}, or None when
    the trace has no scheduler slices or meta has fewer than two clusters.
    """
    bounds = {"start": int(start), "end": int(end)}
    buckets = _tuples(
        tp, BUCKET_SQL.format(bucket=BUCKET_NS, **bounds), notes, "placement buckets"
    )
    if not buckets:
        return None
    big = big_cluster(clusters)
    if big is None:
        notes.append("placement: meta lists fewer than two clusters")
        return None
    cpu_clusters = {
        cpu: cluster["id"] for cluster in clusters for cpu in cluster.get("cpus") or []
    }
    try:
        info = thread_info([vars(row) for row in tp.query(THREADS_SQL)])
    except Exception as exc:
        notes.append(f"trace placement threads: {type(exc).__name__}: {exc}")
        return None
    seconds = (end - start) / 1e9
    values, top_cross = cross_share(buckets, info, cpu_clusters)
    moves = migrations(
        _tuples(tp, MIGRATION_SQL.format(**bounds), notes, "placement migrations"),
        info, cpu_clusters,
    )
    values["cross_migrations_per_s"] = moves / seconds
    if _tuples(tp, WAKERS_SQL, notes, "placement wakers"):
        same, cross = same_process_wakeups(
            _tuples(tp, WAKEUP_SQL.format(**bounds), notes, "placement wakeups"),
            info, cpu_clusters,
        )
        values["same_proc_wakeups_per_s"] = same / seconds
        if same:
            values["same_proc_cross_pct"] = 100 * cross / same
    else:
        notes.append("placement: no wakers in the trace (needs sched_waking)")
    cpus = sorted(big["cpus"])
    slices: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    for cpu, ts, stop, utid in _tuples(
        tp, BIG_SQL.format(cpus=", ".join(str(int(cpu)) for cpu in cpus), **bounds),
        notes, "placement big cluster",
    ):
        slices[cpu].append((ts, stop, utid))
    events = big_wakes(slices, cpus, start, end)
    values["big_wakes_per_s"] = len(events) / seconds
    upids = sorted({
        info[utid]["upid"] for _, utid in events
        if utid in info and not info[utid]["kthread"]
    })
    near: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    if upids:
        for upid, ts, utid, cpu in _tuples(
            tp, NEAR_SQL.format(upids=", ".join(str(int(u)) for u in upids),
                                near=NEAR_NS, **bounds),
            notes, "placement near slices",
        ):
            near[upid].append((ts, utid, cpu))
    classes, lone = classify_wakes(events, near, info, set(cpus))
    user = len(events) - classes["kthread"] - classes["collector"]
    if user:
        values["big_lone_wake_pct"] = 100 * classes["lone"] / user
    return {
        "big_cluster": big["id"],
        "values": values,
        "big_wake_classes": classes,
        "top_cross": top_cross,
        "top_lone": sorted(lone.items(), key=lambda item: (-item[1], item[0]))[:5],
    }
