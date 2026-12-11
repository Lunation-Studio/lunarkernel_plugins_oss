# SPDX-License-Identifier: Apache-2.0
"""Launch-chain marks and metrics (kind launch_chain)."""

import json
import math
from pathlib import Path
import sqlite3
import statistics

from .rawdir import RawContractError
from .samples import open_binary

MARK_TYPES = {"tap", "swipe", "mark"}
TAP_PREFIX = "tap:"
_I64_MAX = (1 << 63) - 1

CHAIN_METRICS: dict[str, tuple[str, str | None]] = {
    "chain_total_ms": ("ms", "lower"),
    "chain_ttid_ms": ("ms", "lower"),
    "chain_cold_launches": ("count", None),
    "tap_to_frame_ms": ("ms", "lower"),
    "anim_jank_pct": ("%", "lower"),
    "anim_frame_p95_ms": ("ms", "lower"),
    "anim_frame_p99_ms": ("ms", "lower"),
    "anim_frames_over_2vsync": ("count", "lower"),
    "anim_longest_jank_run": ("frames", "lower"),
    "ui_runnable_ms": ("ms", "lower"),
    "ui_io_wait_ms": ("ms", "lower"),
    "ui_big_running_pct": ("%", None),
}

# Threads whose scheduling the chain metrics follow, besides each process's
# main thread (tid == pid).
KEY_THREADS = ("RenderThread", "RenderEngine", "android.anim", "android.display")
KEY_PROCESSES = ("surfaceflinger", "system_server")


def _ns(value, name: str) -> int:
    if type(value) is not int or not 0 <= value <= _I64_MAX:
        raise RawContractError(f"marks: {name} must be a nonnegative integer")
    return value


def read_marks(path: Path) -> list[tuple[int, int | None, str, str]]:
    """Parse touchreplay JSON lines into (ts_ns, end_ns, type, label) rows."""
    rows = []
    try:
        with open_binary(path) as stream:
            lines = stream.read().decode("utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise RawContractError(f"Cannot read marks: {exc}") from exc
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise RawContractError(f"marks line {number}: {exc}") from exc
        if not isinstance(item, dict) or item.get("type") not in MARK_TYPES:
            raise RawContractError(f"marks line {number}: unknown mark type")
        label = item.get("label")
        if not isinstance(label, str):
            raise RawContractError(f"marks line {number}: label must be a string")
        down = _ns(item.get("down_ns"), "down_ns")
        up = item.get("up_ns")
        rows.append((down, None if up is None else _ns(up, "up_ns"), item["type"], label))
    return sorted(rows)


def tapped_packages(marks: list[tuple]) -> list[str]:
    """Packages named by tap marks, in order of first tap."""
    seen: list[str] = []
    for _, _, kind, label in marks:
        if kind == "tap" and label.startswith(TAP_PREFIX):
            package = label[len(TAP_PREFIX):]
            if package and package not in seen:
                seen.append(package)
    return seen


def belongs(process: str | None, layer: str | None, packages: set[str]) -> bool:
    """Whether a process (or frame layer) belongs to one of the packages."""
    name = process or ""
    for package in packages:
        if name == package or name.startswith(package + ":"):
            return True
        if layer and package in layer:
            return True
    return False


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    lo, hi = math.floor(index), math.ceil(index)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (index - lo)


def _is_jank(jank_type: str | None) -> bool:
    return (jank_type or "").strip() not in {"", "None", "Buffer Stuffing"}


def chain_metrics(
    db: sqlite3.Connection, iteration: dict, vsync: float | None,
) -> tuple[dict[str, float], list[str]]:
    """Return launch-chain metrics and notes for one ok iteration."""
    values: dict[str, float] = {}
    notes: list[str] = []
    iid, start, end = iteration["id"], iteration["start_ns"], iteration["end_ns"]
    marks = list(db.execute(
        "SELECT ts_ns, end_ns, type, label FROM marks WHERE iteration_id = ? ORDER BY ts_ns",
        (iid,),
    ))
    taps = [(ts, label[len(TAP_PREFIX):]) for ts, _, kind, label in marks
            if kind == "tap" and label.startswith(TAP_PREFIX)]
    if not taps:
        return values, ["chain: no tap marks"]
    packages = {package for _, package in taps}
    launcher = iteration["package"]
    startups = [
        (package, kind, ts, dur) for package, kind, ts, dur in db.execute(
            "SELECT package, type, ts_ns, dur_ns FROM startups WHERE iteration_id = ? "
            "ORDER BY ts_ns", (iid,),
        ) if package in packages and ts >= taps[0][0]
    ]
    if startups:
        values["chain_total_ms"] = (
            max(ts + dur for _, _, ts, dur in startups) - taps[0][0]
        ) / 1e6
        values["chain_ttid_ms"] = statistics.median(dur / 1e6 for *_, dur in startups)
        values["chain_cold_launches"] = sum(kind == "cold" for _, kind, _, _ in startups)
    else:
        notes.append("chain: no startups of the tapped packages in the trace")
    owners = set(packages)
    if launcher:
        owners.add(launcher)
    frames = [
        (ts, dur, jank) for ts, dur, jank, process, layer in db.execute(
            "SELECT actual_start_ns, actual_dur_ns, jank_type, process, layer FROM frames "
            "WHERE iteration_id = ? AND actual_start_ns >= ? AND actual_start_ns < ? "
            "AND actual_dur_ns >= 0 ORDER BY actual_start_ns",
            (iid, start, end),
        ) if belongs(process, layer, owners)
    ]
    if frames:
        values["anim_jank_pct"] = 100 * sum(_is_jank(j) for *_, j in frames) / len(frames)
        durations = [dur / 1e6 for _, dur, _ in frames]
        values["anim_frame_p95_ms"] = _percentile(durations, 0.95)
        values["anim_frame_p99_ms"] = _percentile(durations, 0.99)
        if vsync:
            values["anim_frames_over_2vsync"] = sum(dur > 2 * vsync for _, dur, _ in frames)
        run = longest = 0
        for *_, jank in frames:
            run = run + 1 if _is_jank(jank) else 0
            longest = max(longest, run)
        values["anim_longest_jank_run"] = longest
        latencies = []
        for ts, _ in taps:
            ends = [f_ts + f_dur for f_ts, f_dur, _ in frames if f_ts >= ts]
            if ends:
                latencies.append((min(ends) - ts) / 1e6)
        if latencies:
            values["tap_to_frame_ms"] = statistics.median(latencies)
    else:
        notes.append("chain: no frames from the launcher or the tapped packages")
    states: dict[str, int] = {}
    running = big = 0
    lowest = db.execute(
        "SELECT MIN(cluster) FROM thread_states WHERE iteration_id = ? AND cluster IS NOT NULL",
        (iid,),
    ).fetchone()[0]
    for state, cluster, dur in db.execute(
        "SELECT state, cluster, SUM(dur_ns) FROM thread_states WHERE iteration_id = ? "
        "GROUP BY state, cluster", (iid,),
    ):
        states[state] = states.get(state, 0) + dur
        if state == "running":
            running += dur
            if cluster is not None and cluster != lowest:
                big += dur
    if states:
        values["ui_runnable_ms"] = states.get("runnable", 0) / 1e6
        values["ui_io_wait_ms"] = states.get("io", 0) / 1e6
        if running:
            values["ui_big_running_pct"] = 100 * big / running
    else:
        notes.append("chain: no thread states for the key threads")
    return values, notes


def state_group(state: str | None) -> str:
    """Fold Perfetto thread states into running, runnable, io and sleep."""
    if state == "Running":
        return "running"
    if state in {"R", "R+"}:
        return "runnable"
    if state in {"D", "DK", "D+"}:
        return "io"
    return "sleep"


def is_key_thread(row: dict, owners: set[str]) -> bool:
    """Main threads and named render threads of the chain's processes."""
    process = row.get("process") or ""
    base = process.rsplit("/", 1)[-1]
    if not (belongs(process, None, owners) or base in KEY_PROCESSES):
        return False
    return row.get("tid") == row.get("pid") or row.get("thread") in KEY_THREADS
