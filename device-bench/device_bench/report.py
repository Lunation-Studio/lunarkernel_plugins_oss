# SPDX-License-Identifier: Apache-2.0
"""Static Markdown and Agg PNG reports for contract v1 databases."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass
import html
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import median

from .metrics import scenario_summary
from .schema import open_db
from .stats import compare as compare_runs

_COLORS = {"A": "#607d95", "B": "#d8873d"}


def _rows(db: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    cursor = db.execute(sql, args)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


@dataclass
class _Run:
    tag: str
    db: sqlite3.Connection
    label: str
    meta: dict
    iterations: list[dict]


def _load(db: sqlite3.Connection, tag: str) -> _Run:
    rows = _rows(db, "SELECT label FROM runs ORDER BY id")
    if len(rows) != 1:
        raise ValueError("A report database must contain exactly one run")
    meta = {}
    for row in _rows(db, "SELECT key, value FROM meta ORDER BY key"):
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and any(k in value for k in ("display", "kernel", "device")):
            meta = value
            break
    iterations = _rows(db, "SELECT * FROM iterations ORDER BY scenario, rep, id")
    return _Run(tag, db, str(rows[0]["label"]), meta, iterations)


def _cell(value: object) -> str:
    text = html.escape(str(value), quote=False).replace("\\", "\\\\")
    text = re.sub(r"([`*\[\]])", r"\\\1", text)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>")


def _number(value: float | None) -> str:
    return f"{value:.5g}" if value is not None and math.isfinite(value) else "n/a"


def _target_frames(run: _Run, iteration: dict) -> list[dict]:
    frames = _rows(run.db, """
        SELECT layer, process, expected_dur_ns, actual_dur_ns
        FROM frames WHERE iteration_id = ? ORDER BY actual_start_ns
    """, (iteration["id"],))
    package = iteration.get("package")
    if package:
        return [frame for frame in frames if frame["process"] == package
                or package in (frame["layer"] or "")]
    counts = Counter(
        frame["process"] or "" for frame in frames
        if (frame["process"] or "").rsplit("/", 1)[-1].lower() != "surfaceflinger"
    )
    if not counts:
        return []
    process = sorted(counts, key=lambda name: (-counts[name], name))[0]
    return [frame for frame in frames if (frame["process"] or "") == process]


def _ok(run: _Run, scenario: str) -> list[dict]:
    return [i for i in run.iterations if i["scenario"] == scenario and i["status"] == "ok"]


def _vsync_ms(run: _Run, frames: list[dict]) -> float | None:
    display = run.meta.get("display") or {}
    refresh = display.get("refresh_hz") if isinstance(display, dict) else None
    if isinstance(refresh, (int, float)) and not isinstance(refresh, bool):
        if math.isfinite(refresh) and refresh > 0:
            return 1000.0 / refresh
    durations = [f["expected_dur_ns"] / 1e6 for f in frames
                 if f["expected_dur_ns"] is not None and f["expected_dur_ns"] > 0]
    return median(durations) if durations else None


def _output(root: Path, name: str) -> Path:
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Report output escapes its directory")
    return path


def _decorate(ax, xlabel: str, ylabel: str) -> None:
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    ax.grid(alpha=0.18)
    if not ax.has_data():
        ax.text(0.5, 0.5, "No data", transform=ax.transAxes, ha="center", va="center")
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(fontsize=8)


def _plots(runs: list[_Run], scenarios: list[str], root: Path) -> list[tuple[str, str]]:
    import matplotlib
    matplotlib.use("Agg", force=True)
    from matplotlib import pyplot as plt
    from matplotlib.patches import Patch

    images: list[tuple[str, str]] = []

    def save(fig, filename: str, caption: str) -> None:
        try:
            fig.tight_layout()
            fig.savefig(_output(root, filename), dpi=140, facecolor="white")
            images.append((caption, filename))
        finally:
            plt.close(fig)

    with plt.rc_context({
        "font.family": "DejaVu Sans", "font.size": 9,
        "axes.spines.top": False, "axes.spines.right": False,
        "text.usetex": False, "text.parse_math": False,
    }):
        for index, scenario in enumerate(scenarios):
            fig, axes = plt.subplots(3, 1, figsize=(9, 8), squeeze=False)
            axes = list(axes[:, 0])
            for run in runs:
                iterations = _ok(run, scenario)
                if not iterations:
                    continue
                iteration = iterations[0]
                signals = defaultdict(list)
                for row in _rows(run.db, """
                    SELECT ts_ns, signal, value FROM series
                    WHERE iteration_id = ? AND ts_ns >= ? AND ts_ns <= ?
                    ORDER BY ts_ns
                """, (iteration["id"], iteration["start_ns"], iteration["end_ns"])):
                    signals[row["signal"]].append((
                        (row["ts_ns"] - iteration["start_ns"]) / 1e9, row["value"]
                    ))
                for axis, signal in ((axes[0], "power_mw"), (axes[1], "temp_skin_c")):
                    data = signals.get(signal, [])
                    if data:
                        axis.plot([p[0] for p in data], [p[1] for p in data],
                                  color=_COLORS[run.tag], label=run.tag)
                limits = sorted(s for s in signals if re.fullmatch(r"cpu_maxfreq_c\d+", s))
                for number, signal in enumerate(limits):
                    data = signals[signal]
                    axes[2].plot(
                        [p[0] for p in data], [p[1] / 1000 for p in data],
                        color=_COLORS[run.tag], linestyle=("-", "--", ":", "-.")[number % 4],
                        label=f"{run.tag} c{signal.removeprefix('cpu_maxfreq_c')}",
                    )
            axes[0].set_title(f"Scenario {scenario}: first successful repetition")
            for axis, ylabel in zip(axes, ("Power (mW)", "Skin temperature (°C)", "CPU max frequency (MHz)")):
                _decorate(axis, "Elapsed time (s)", ylabel)
            save(fig, f"timeseries-{index:02d}.png", f"Time curves: {scenario}")

        for index, scenario in enumerate(scenarios):
            fig, ax = plt.subplots(figsize=(8, 4.5))
            for run in runs:
                frames = [frame for iteration in _ok(run, scenario)
                          for frame in _target_frames(run, iteration)]
                durations = sorted(f["actual_dur_ns"] / 1e6 for f in frames
                                   if f["actual_dur_ns"] >= 0)
                if durations:
                    ax.step(durations, [(i + 1) / len(durations) for i in range(len(durations))],
                            where="post", color=_COLORS[run.tag], label=run.tag)
                    vsync = _vsync_ms(run, frames)
                    if vsync is not None:
                        for multiple, style in ((1, ":"), (2, "--")):
                            ax.axvline(multiple * vsync, color=_COLORS[run.tag], alpha=0.6,
                                       linestyle=style, label=f"{run.tag} {multiple} vsync")
            ax.set_title(f"Scenario {scenario}: frame time CDF")
            ax.set_ylim(0, 1.03)
            _decorate(ax, "Actual frame duration (ms)", "Cumulative fraction (0–1)")
            save(fig, f"frame-cdf-{index:02d}.png", f"Frame time CDF: {scenario}")

        launches = {}
        groups = set()
        for run in runs:
            grouped = defaultdict(list)
            for row in _rows(run.db, """
                SELECT i.scenario, l.package, l.type, l.total_ms
                FROM launches l JOIN iterations i ON i.id = l.iteration_id
                WHERE i.status = ? AND i.kind IN (?, ?)
                ORDER BY i.scenario, l.package, l.type
            """, ("ok", "launch_cold", "launch_warm")):
                key = (row["scenario"], row["package"], row["type"] or "unknown")
                grouped[key].append(row["total_ms"])
            launches[run.tag] = grouped
            groups.update(grouped)
        groups = sorted(groups)
        fig, ax = plt.subplots(figsize=(max(8, len(groups) * 1.2), 5))
        for run_index, run in enumerate(runs):
            offset = (run_index - (len(runs) - 1) / 2) * 0.36
            for position, key in enumerate(groups):
                data = launches[run.tag].get(key, [])
                if data:
                    artists = ax.boxplot(data, positions=[position + offset], widths=0.28,
                                         patch_artist=True, manage_ticks=False)
                    for box in artists["boxes"]:
                        box.set_facecolor(_COLORS[run.tag])
                        box.set_alpha(0.8)
        if groups:
            ax.set_xticks(list(range(len(groups))),
                          [f"{p}\n{s} / {t}" for s, p, t in groups], rotation=25, ha="right")
            ax.legend(handles=[Patch(facecolor=_COLORS[r.tag], label=r.tag) for r in runs])
        _decorate(ax, "Package / scenario / launch type", "Launch time (ms)")
        save(fig, "launch-boxplot.png", "Launch times")

        fig, ax = plt.subplots(figsize=(8, 4.5))
        for run in runs:
            curves = defaultdict(lambda: defaultdict(list))
            for row in _rows(run.db, """
                SELECT i.scenario, r.step, r.alive_count
                FROM retention r JOIN iterations i ON i.id = r.iteration_id
                WHERE i.status = ? AND i.kind = ? ORDER BY i.scenario, r.step
            """, ("ok", "retention")):
                curves[row["scenario"]][row["step"]].append(row["alive_count"])
            for index, (scenario, steps) in enumerate(sorted(curves.items())):
                x = sorted(steps)
                ax.plot(x, [median(steps[step]) for step in x], marker="o",
                        color=_COLORS[run.tag], linestyle=("-", "--", ":")[index % 3],
                        label=f"{run.tag} {scenario}")
        _decorate(ax, "Opened applications (step)", "Alive applications (count, repetition median)")
        save(fig, "retention.png", "Retention curves")

        bars = []
        for run in runs:
            grouped = defaultdict(dict)
            for row in _rows(run.db, """
                SELECT i.scenario, c.cluster, c.freq_khz, SUM(c.dur_ns) AS duration
                FROM cpufreq_residency c JOIN iterations i ON i.id = c.iteration_id
                WHERE i.status = ? AND c.dur_ns > ?
                GROUP BY i.scenario, c.cluster, c.freq_khz
                ORDER BY i.scenario, c.cluster, c.freq_khz
            """, ("ok", 0)):
                grouped[(row["scenario"], row["cluster"])][row["freq_khz"]] = row["duration"]
            for (scenario, cluster), frequencies in sorted(grouped.items()):
                bars.append((f"{scenario} c{cluster} {run.tag}", run.tag, frequencies))
        fig, ax = plt.subplots(figsize=(9, max(4, len(bars) * 0.45 + 1.5)))
        for position, (_, tag, frequencies) in enumerate(bars):
            total = sum(frequencies.values())
            left = 0.0
            for index, (frequency, duration) in enumerate(sorted(frequencies.items())):
                width = duration / total * 100
                ax.barh(position, width, left=left, color=_COLORS[tag], edgecolor="white",
                        alpha=0.4 + 0.6 * (index + 1) / len(frequencies))
                if width >= 7:
                    ax.text(left + width / 2, position, f"{frequency / 1000:g}",
                            ha="center", va="center", fontsize=8)
                left += width
        if bars:
            ax.set_yticks(list(range(len(bars))), [bar[0] for bar in bars])
            ax.set_xlim(0, 100)
            ax.legend(handles=[Patch(facecolor=_COLORS[r.tag], label=r.tag) for r in runs])
        ax.set_title("CPU frequency residency; segment labels in MHz")
        _decorate(ax, "CPU time share (%)", "Scenario / cluster / run")
        save(fig, "cpufreq-residency.png", "CPU frequency residency")

        fig, ax = plt.subplots(figsize=(8, 4.5))
        for run in runs:
            grouped = defaultdict(list)
            for row in _rows(run.db, """
                SELECT i.scenario, x.value AS energy, y.value AS frame
                FROM iterations i
                JOIN metrics x ON x.iteration_id = i.id AND x.name = ?
                JOIN metrics y ON y.iteration_id = i.id AND y.name = ?
                WHERE i.status = ? ORDER BY i.scenario, i.rep
            """, ("energy_per_frame_mj", "frame_p95_ms", "ok")):
                grouped[row["scenario"]].append((row["energy"], row["frame"]))
            for index, (scenario, data) in enumerate(sorted(grouped.items())):
                ax.scatter([p[0] for p in data], [p[1] for p in data], alpha=0.8,
                           color=_COLORS[run.tag], marker=("o", "s", "^", "D")[index % 4],
                           label=f"{run.tag} {scenario}")
        _decorate(ax, "Energy per frame (mJ)", "Frame P95 (ms)")
        save(fig, "efficiency.png", "Energy and frame latency")
    return images


_TOP = 10


def _wake_section(runs: list[_Run]) -> list[str]:
    """Top wakeup sources of light-load scenarios, as rates over ok repetitions."""
    lines: list[str] = []
    for run in runs:
        try:
            sources = _rows(run.db, """
                SELECT i.scenario, w.cause, w.source, w.target,
                       SUM(w.count) AS count
                FROM wake_sources w JOIN iterations i ON i.id = w.iteration_id
                WHERE i.status = 'ok'
                GROUP BY i.scenario, w.cause, w.source, w.target
            """)
            wakelocks = _rows(run.db, """
                SELECT i.scenario, k.name, SUM(k.active_count) AS active_count,
                       SUM(k.total_time_ms) AS total_time_ms
                FROM kernel_wakeups k JOIN iterations i ON i.id = k.iteration_id
                WHERE i.status = 'ok'
                GROUP BY i.scenario, k.name
            """)
        except sqlite3.OperationalError:
            continue  # databases written before these tables existed
        seconds = {
            scenario: total / 1e9 for scenario, total in run.db.execute(
                "SELECT scenario, SUM(end_ns - start_ns) FROM iterations "
                "WHERE status = 'ok' GROUP BY scenario"
            )
        }
        for scenario in sorted({row["scenario"] for row in sources + wakelocks}):
            span = seconds.get(scenario) or 1
            lines.extend([f"### Wakeup sources: {_cell(run.tag)} {_cell(scenario)}", ""])
            top = sorted((r for r in sources if r["scenario"] == scenario),
                         key=lambda r: (-r["count"], r["cause"], r["source"], r["target"]))
            if top:
                lines.extend(["| Cause | Source | First task | Idle exits/s |",
                              "| --- | --- | --- | ---: |"])
                for row in top[:_TOP]:
                    cells = [row["cause"], row["source"], row["target"],
                             _number(row["count"] / span)]
                    lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
                lines.append("")
            locks = sorted((r for r in wakelocks if r["scenario"] == scenario),
                           key=lambda r: (-r["total_time_ms"], r["name"]))
            if locks:
                lines.extend(["| Kernel wakeup source | Activations | Active s |",
                              "| --- | ---: | ---: |"])
                for row in locks[:_TOP]:
                    cells = [row["name"], row["active_count"],
                             _number(row["total_time_ms"] / 1000)]
                    lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
                lines.append("")
    return lines


def build_report(
    out_dir: Path, *, compare: Path | None = None, aa: Path | None = None
) -> Path:
    """Read out_dir as B and optional compare as A, then write a static report."""
    out_dir = Path(out_dir).resolve()
    if aa is not None and compare is None:
        raise ValueError("--aa requires --compare")
    root = out_dir / "report"
    if not root.resolve().is_relative_to(out_dir):
        raise ValueError("Report directory escapes output directory")
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        runs = []
        if compare is not None:
            db = stack.enter_context(closing(open_db(Path(compare) / "data.sqlite")))
            runs.append(_load(db, "A"))
        db = stack.enter_context(closing(open_db(out_dir / "data.sqlite")))
        runs.append(_load(db, "B"))
        scenarios = sorted({i["scenario"] for r in runs for i in r.iterations})
        comparisons = compare_runs(
            Path(compare) / "data.sqlite", out_dir / "data.sqlite",
            Path(aa) / "data.sqlite" if aa is not None else None,
        ) if compare is not None else []
        lines = ["# Device bench", ""]
        lines.extend(f"{r.tag}: {_cell(r.label)}  " for r in runs)
        lines.extend(["", "## Summary", ""])
        if compare is not None:
            lines.extend([
                "| Scenario | Metric | Unit | A median | B median | B - A | Relative | 95% CI | A/A noise | n A/B | Verdict |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | ---: | --- | --- |",
            ])
            for item in comparisons:
                relative = _number(item.rel_diff * 100) + "%" if item.rel_diff is not None else "n/a"
                ci = f"[{_number(item.ci_low)}, {_number(item.ci_high)}]"
                cells = [item.scenario, item.name, item.unit, _number(item.a_median),
                         _number(item.b_median), _number(item.diff), relative, ci,
                         _number(item.noise), f"{item.n_a}/{item.n_b}", item.verdict]
                lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
            lines.extend([
                "", "Difference is median(B) - median(A). CI: independent percentile bootstrap, "
                "10,000 samples, seed 0. Relative difference divides by |median(A)|; zero gives n/a.",
                "", "better/worse requires CI strictly excluding zero and |difference| > A/A noise. "
                "same means no significant difference. n/a means missing values, n < 3, no better "
                "direction, or unavailable A/A calibration. Missing A/A metrics never imply zero noise.",
                "", "A/A noise is the larger distance from the A/A median difference to its CI endpoints; "
                "without --aa it is zero. Time curves use the first ok repetition; CDFs pool target "
                "frames from ok repetitions; retention uses repetition medians. Frequency residency "
                "pools CPU residency time from ok repetitions.",
            ])
        else:
            lines.extend([
                "| Scenario | Metric | Unit | Median | P90 | n |",
                "| --- | --- | --- | ---: | ---: | ---: |",
            ])
            for item in scenario_summary(runs[-1].db):
                cells = [item["scenario"], item["name"], item.get("unit") or "",
                         _number(item["median"]), _number(item["p90"]), item["n"]]
                lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
        if compare is not None:
            lines.extend(["", "## Repetition summaries", "",
                          "| Run | Scenario | Metric | Unit | Median | P90 | n |",
                          "| --- | --- | --- | --- | ---: | ---: | ---: |"])
            for run in runs:
                for item in scenario_summary(run.db):
                    cells = [run.tag, item["scenario"], item["name"], item.get("unit") or "",
                             _number(item["median"]), _number(item["p90"]), item["n"]]
                    lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
        lines.extend(["", "## Figures", ""])
        images = _plots(runs, scenarios, root)
        for caption, filename in images:
            lines.extend([f"### {_cell(caption)}", "", f"![Figure]({filename})", ""])
        lines.extend(_wake_section(runs))
        lines.extend(["## Failed and void iterations", "",
                      "| Run | Scenario | Rep | Status | Reason |",
                      "| --- | --- | ---: | --- | --- |"])
        failed = 0
        for run in runs:
            for iteration in run.iterations:
                if iteration["status"] != "ok":
                    failed += 1
                    cells = [run.tag, iteration["scenario"], iteration["rep"],
                             iteration["status"], iteration["reason"] or ""]
                    lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
        if not failed:
            lines.extend(["", "None."])
        lines.extend(["", "## Notes", ""])
        note_count = 0
        for run in runs:
            for note in _rows(run.db, """
                SELECT n.iteration_id, n.text, i.scenario, i.rep
                FROM notes n LEFT JOIN iterations i ON i.id = n.iteration_id
                ORDER BY n.iteration_id, n.rowid
            """):
                scope = f"{run.tag} {note['scenario']} rep {note['rep']}" if note["scenario"] is not None else run.tag
                lines.append(f"- {_cell(scope)}: {_cell(note['text'])}")
                note_count += 1
        if aa is not None:
            lines.append("- A/A calibration uses the second A run; its plots are not pooled with A or B.")
            note_count += 1
        if not note_count:
            lines.append("None.")
        path = _output(root, "report.md")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path
