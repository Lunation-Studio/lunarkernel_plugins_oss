# SPDX-License-Identifier: Apache-2.0
"""Per-iteration metrics and scenario summaries from contract v1."""

from collections import defaultdict
import fnmatch
import json
import math
import sqlite3
import statistics

from .chain import CHAIN_METRICS, chain_metrics
from .freqdemand import FREQ_METRICS, freq_metrics
from .futex import FUTEX_METRICS
from .placement import PLACEMENT_METRICS
from .wake import WAKE_METRICS, wake_metrics

METRIC_DEFS: dict[str, tuple[str, str | None]] = {
    "fps": ("fps", "higher"),
    "jank_pct": ("%", "lower"),
    "frame_p50_ms": ("ms", "lower"),
    "frame_p90_ms": ("ms", "lower"),
    "frame_p95_ms": ("ms", "lower"),
    "frame_p99_ms": ("ms", "lower"),
    "frames_over_2vsync": ("count", "lower"),
    "frames_over_3vsync": ("count", "lower"),
    "power_avg_mw": ("mW", "lower"),
    "energy_mj": ("mJ", "lower"),
    "energy_per_frame_mj": ("mJ", "lower"),
    "temp_*_peak_c": ("°C", "lower"),
    "temp_*_end_c": ("°C", "lower"),
    "temp_*_rise_c_per_min": ("°C/min", "lower"),
    "throttle_pct": ("%", "lower"),
    "launch_ms": ("ms", "lower"),
    "retention_alive_final": ("count", "higher"),
    "retention_first_kill_step": ("step", "higher"),
    "kills": ("count", "lower"),
    "cpu_c*_avg_freq_mhz": ("MHz", None),
    "stability_events": ("count", "lower"),
    **CHAIN_METRICS,
    **FREQ_METRICS,
    **WAKE_METRICS,
    **PLACEMENT_METRICS,
    **FUTEX_METRICS,
}

_FRAME_KINDS = {"scroll", "game", "video", "chat"}


def percentile(values: list[float], q: float) -> float:
    """Return a quantile using linear interpolation."""
    if not values:
        raise ValueError("Empty percentile input")
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    lo = math.floor(index)
    hi = math.ceil(index)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (index - lo)


def _definition(name: str) -> tuple[str, str | None]:
    for pattern, definition in METRIC_DEFS.items():
        if fnmatch.fnmatchcase(name, pattern):
            return definition
    raise ValueError(f"Unknown metric: {name}")


def target_frames(rows: list[dict], package: str | None) -> list[dict]:
    """Apply the contract's target-process selection rule."""
    if package:
        return [row for row in rows if (
            row["process"] == package or package in (row["layer"] or "")
        )]
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        process = row["process"] or ""
        if process.rsplit("/", 1)[-1].lower() == "surfaceflinger":
            continue
        groups[process].append(row)
    if not groups:
        return []
    key = min(groups, key=lambda name: (-len(groups[name]), name))
    return groups[key]


def _points(rows: list[tuple[int, float]]) -> list[tuple[int, float]]:
    return sorted(dict(rows).items())


def _integral(points: list[tuple[int, float]]) -> float:
    return sum(
        (v0 + v1) * 0.5 * ((t1 - t0) / 1e9)
        for (t0, v0), (t1, v1) in zip(points, points[1:])
    )


def _union_duration(intervals: list[tuple[int, int]]) -> int:
    total = 0
    right = None
    for start, end in sorted(intervals):
        if end <= start:
            continue
        total += max(0, end - max(start, right if right is not None else start))
        right = max(right if right is not None else end, end)
    return total


def compute_iteration_metrics(
    db: sqlite3.Connection, iteration_id: int, meta: dict,
) -> None:
    """Replace the metrics for an ok iteration without committing."""
    db.execute("DELETE FROM metrics WHERE iteration_id = ?", (iteration_id,))
    cursor = db.execute("SELECT * FROM iterations WHERE id = ?", (iteration_id,))
    found = cursor.fetchone()
    if found is None:
        raise ValueError(f"No iteration {iteration_id}")
    iteration = dict(zip([col[0] for col in cursor.description], found))
    if iteration["status"] != "ok":
        return
    start, end = iteration["start_ns"], iteration["end_ns"]
    duration_s = (end - start) / 1e9
    if duration_s <= 0:
        raise ValueError("Iteration duration must be positive")
    values: dict[str, float] = {}
    kind = iteration["kind"]
    series: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for ts, signal, value in db.execute(
        "SELECT ts_ns, signal, value FROM series WHERE iteration_id = ? "
        "AND ts_ns >= ? AND ts_ns <= ? ORDER BY ts_ns, rowid",
        (iteration_id, start, end),
    ):
        series[signal].append((ts, value))
    series = {name: _points(points) for name, points in series.items()}
    frames: list[dict] = []
    if kind in _FRAME_KINDS:
        cursor = db.execute(
            "SELECT * FROM frames WHERE iteration_id = ? "
            "AND actual_start_ns >= ? AND actual_start_ns < ? "
            "AND actual_dur_ns >= 0",
            (iteration_id, start, end),
        )
        names = [col[0] for col in cursor.description]
        frames = target_frames(
            [dict(zip(names, row)) for row in cursor], iteration["package"]
        )
        values["fps"] = len(frames) / duration_s
        refresh = (meta.get("display") or {}).get("refresh_hz")
        vsync = None
        if isinstance(refresh, (int, float)) and refresh > 0 and math.isfinite(refresh):
            vsync = 1e9 / refresh
        else:
            expected = [
                row["expected_dur_ns"] for row in frames
                if row["expected_dur_ns"] is not None and row["expected_dur_ns"] > 0
            ]
            if expected:
                vsync = statistics.median(expected)
        if vsync is not None:
            for multiple in (2, 3):
                values[f"frames_over_{multiple}vsync"] = sum(
                    row["actual_dur_ns"] > multiple * vsync for row in frames
                )
        if frames:
            values["jank_pct"] = 100 * sum(
                (row["jank_type"] or "").strip() not in {"", "None", "Buffer Stuffing"}
                for row in frames
            ) / len(frames)
            durations = [row["actual_dur_ns"] / 1e6 for row in frames]
            for p in (50, 90, 95, 99):
                values[f"frame_p{p}_ms"] = percentile(durations, p / 100)
        else:
            db.execute(
                "INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
                (iteration_id, "frames: no frames for the target process"),
            )
        if vsync is None:
            db.execute(
                "INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
                (iteration_id, "frames: no refresh_hz or positive expected duration"),
            )
    power = series.get("power_mw", [])
    if power:
        energy = _integral(power)
        observed_s = (power[-1][0] - power[0][0]) / 1e9
        values["energy_mj"] = energy
        values["power_avg_mw"] = energy / observed_s if observed_s else power[0][1]
        if kind in {"scroll", "game"} and frames:
            values["energy_per_frame_mj"] = energy / len(frames)
        if power[0][0] > start or power[-1][0] < end:
            db.execute(
                "INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
                (iteration_id, "power: integration uses observed coverage only"),
            )
    for signal, points in series.items():
        if not signal.startswith("temp_") or not signal.endswith("_c"):
            continue
        prefix = signal[:-2]
        values[prefix + "_peak_c"] = max(value for _, value in points)
        values[prefix + "_end_c"] = points[-1][1]
        # Edge windows: 30 s, shrunk to a fifth of the run so they never overlap.
        window_ns = min(30_000_000_000, (end - start) // 5)
        first = [v for ts, v in points if ts <= start + window_ns]
        last = [v for ts, v in points if ts >= end - window_ns]
        if first and last:
            values[prefix + "_rise_c_per_min"] = (
                statistics.mean(last) - statistics.mean(first)
            ) / (duration_s / 60)
    low_intervals = []
    has_limits = False
    for cluster in meta.get("clusters") or []:
        freqs = cluster.get("freqs_khz") or []
        if not freqs:
            continue
        maximum = max(freqs)
        points = series.get(f"cpu_maxfreq_c{cluster['id']}", [])
        if not points:
            continue
        has_limits = True
        for index, (ts, value) in enumerate(points):
            next_ts = points[index + 1][0] if index + 1 < len(points) else end
            if value < maximum:
                low_intervals.append((ts, next_ts))
    if has_limits:
        values["throttle_pct"] = 100 * _union_duration(low_intervals) / (end - start)
    if kind == "launch_chain":
        refresh = (meta.get("display") or {}).get("refresh_hz")
        vsync_chain = (
            1e9 / refresh
            if isinstance(refresh, (int, float)) and refresh > 0 and math.isfinite(refresh)
            else None
        )
        chain_values, chain_notes = chain_metrics(db, iteration, vsync_chain)
        values.update(chain_values)
        db.executemany(
            "INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
            [(iteration_id, text) for text in chain_notes],
        )
    if kind.startswith("launch_"):
        launches = [row[0] for row in db.execute(
            "SELECT total_ms FROM launches WHERE iteration_id = ?", (iteration_id,)
        )]
        if launches:
            values["launch_ms"] = statistics.median(launches)
    if kind == "retention":
        points = list(db.execute(
            "SELECT step, alive_count FROM retention WHERE iteration_id = ? ORDER BY step",
            (iteration_id,),
        ))
        if points:
            values["retention_alive_final"] = points[-1][1]
            values["retention_first_kill_step"] = next(
                (step for (_, previous), (step, current) in zip(points, points[1:])
                 if current < previous),
                len(points) + 1,
            )
    row = db.execute(
        "SELECT value FROM meta WHERE key = ?", (f"iteration.{iteration_id}.light",)
    ).fetchone()
    if row:
        light = json.loads(row[0])
        values.update(freq_metrics(
            list(db.execute(
                "SELECT cluster, freq_khz, needed_khz, active_ns FROM freq_demand "
                "WHERE iteration_id = ?", (iteration_id,),
            )), end - start, light.get("freq_clusters") or [],
        ))
        values.update(wake_metrics(
            list(db.execute(
                "SELECT cluster, cause, source, target, count FROM wake_sources "
                "WHERE iteration_id = ?", (iteration_id,),
            )),
            list(db.execute(
                "SELECT waker, wakee, count FROM task_wakeups WHERE iteration_id = ?",
                (iteration_id,),
            )),
            list(db.execute(
                "SELECT name, active_count, event_count, wakeup_count, expire_count, "
                "total_time_ms, prevent_suspend_time_ms FROM kernel_wakeups "
                "WHERE iteration_id = ?", (iteration_id,),
            )),
            end - start, light,
        ))
    for key in ("placement", "futex"):
        row = db.execute(
            "SELECT value FROM meta WHERE key = ?", (f"iteration.{iteration_id}.{key}",)
        ).fetchone()
        if row:
            values.update(json.loads(row[0])["values"])
    values["kills"] = db.execute(
        "SELECT COUNT(*) FROM kills WHERE iteration_id = ?", (iteration_id,)
    ).fetchone()[0]
    for cluster, weighted, total in db.execute(
        "SELECT cluster, SUM(1.0 * freq_khz * dur_ns), SUM(dur_ns) "
        "FROM cpufreq_residency WHERE iteration_id = ? AND dur_ns > 0 GROUP BY cluster",
        (iteration_id,),
    ):
        values[f"cpu_c{cluster}_avg_freq_mhz"] = weighted / total / 1000
    row = db.execute(
        "SELECT value FROM meta WHERE key = ?", (f"iteration.{iteration_id}.stability",)
    ).fetchone()
    stability = json.loads(row[0]) if row else {}
    values["stability_events"] = sum(
        stability.get(key, 0) for key in ("anr", "crash", "kernel_warn")
    )
    db.executemany(
        "INSERT INTO metrics(iteration_id, name, value, unit, better) VALUES (?, ?, ?, ?, ?)",
        [(iteration_id, name, value, *_definition(name))
         for name, value in values.items() if math.isfinite(value)],
    )


def scenario_summary(db: sqlite3.Connection) -> list[dict]:
    """Summarize ok repetitions; a database must contain at most one run."""
    if db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] > 1:
        raise ValueError("scenario_summary requires one run per database")
    groups: dict[tuple, list[float]] = defaultdict(list)
    for scenario, name, unit, better, value in db.execute(
        "SELECT i.scenario, m.name, m.unit, m.better, m.value "
        "FROM metrics m JOIN iterations i ON i.id = m.iteration_id "
        "WHERE i.status = ? ORDER BY i.scenario, m.name, i.rep, i.id", ("ok",)
    ):
        groups[(scenario, name, unit, better)].append(value)
    return [
        dict(scenario=scenario, name=name, unit=unit, better=better,
             median=statistics.median(values), p90=percentile(values, 0.9),
             n=len(values), values=values)
        for (scenario, name, unit, better), values in sorted(groups.items())
    ]
