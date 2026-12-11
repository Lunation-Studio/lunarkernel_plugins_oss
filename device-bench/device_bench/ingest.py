# SPDX-License-Identifier: Apache-2.0
"""Ingest a read-only raw directory into an output directory."""

from dataclasses import dataclass
import json
from pathlib import Path

from .chain import read_marks, tapped_packages
from .metrics import compute_iteration_metrics, scenario_summary
from .rawdir import RawContractError, load_raw, safe_path
from .samples import read_samples
from .schema import create_db
from .trace import TraceRows, read_trace
from .wake import read_wakeup_sources


@dataclass
class IngestResult:
    """Artifacts and check inputs for a completed ingestion."""

    db_path: Path
    metrics_path: Path
    notes: list[str]
    iterations_total: int
    iterations_ok: int
    stability_total: int


def ingest(
    raw_dir: Path, out_dir: Path, *, tp_shell: str | None = None,
) -> IngestResult:
    """Create data.sqlite and the scenario-median metrics.json."""
    raw = load_raw(Path(raw_dir))
    out = Path(out_dir).resolve()
    if out.is_relative_to(raw.dir):
        raise RawContractError("The output must be outside the read-only raw directory")
    db_path, metrics_path = out / "data.sqlite", out / "metrics.json"
    if db_path.exists() or metrics_path.exists():
        raise FileExistsError("data.sqlite or metrics.json already exists")
    out.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    stability_total = 0
    db = create_db(db_path)
    try:
        with db:
            db.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?)",
                ("raw_meta", safe_path(raw.dir, "meta.json").read_text(encoding="utf-8")),
            )
            kernel, device = raw.meta.get("kernel") or {}, raw.meta.get("device") or {}
            run_id = db.execute(
                "INSERT INTO runs(label, stock, device, build_id, created_utc, raw_dir) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (kernel.get("label") or "unknown", int(bool(kernel.get("stock"))),
                 device.get("model"), kernel.get("build_id"),
                 raw.meta.get("created_utc"), str(raw.dir)),
            ).lastrowid
            for item in raw.iterations:
                iteration_id = db.execute(
                    "INSERT INTO iterations(run_id, scenario, kind, rep, start_ns, end_ns, "
                    "status, reason, package) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, item.scenario, item.kind, item.rep, item.start_ns,
                     item.end_ns, item.status, item.reason, item.package),
                ).lastrowid
                local_notes: list[str] = []
                db.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?)",
                    (f"iteration.{iteration_id}.stability",
                     json.dumps(item.stability, ensure_ascii=False, allow_nan=False)),
                )
                stability_total += sum(
                    item.stability.get(key, 0) for key in ("anr", "crash", "kernel_warn")
                )
                if item.samples:
                    samples = read_samples(
                        safe_path(raw.dir, item.samples), raw.meta, local_notes
                    )
                    db.executemany(
                        "INSERT INTO series(iteration_id, ts_ns, signal, value) VALUES (?, ?, ?, ?)",
                        [(iteration_id, *row) for row in samples],
                    )
                else:
                    local_notes.append("samples: no sample file")
                marks = []
                if item.marks:
                    marks = read_marks(safe_path(raw.dir, item.marks))
                    db.executemany(
                        "INSERT INTO marks(iteration_id, ts_ns, end_ns, type, label) "
                        "VALUES (?, ?, ?, ?, ?)",
                        [(iteration_id, *row) for row in marks],
                    )
                elif item.kind == "launch_chain":
                    local_notes.append("marks: no marks file")
                owners = None
                if item.kind == "launch_chain":
                    owners = set(tapped_packages(marks))
                    if item.package:
                        owners.add(item.package)
                trace = TraceRows()
                if item.trace:
                    trace = read_trace(
                        safe_path(raw.dir, item.trace), item, raw.meta,
                        local_notes, tp_shell=tp_shell, chain_owners=owners,
                    )
                else:
                    local_notes.append("trace: no trace file")
                db.executemany(
                    "INSERT INTO frames(iteration_id, layer, process, expected_start_ns, "
                    "expected_dur_ns, actual_start_ns, actual_dur_ns, jank_type, present_type) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.frames],
                )
                covered = {row[0] for row in trace.launches}
                launch_rows = trace.launches + [
                    (row["package"], row.get("type"), row["total_ms"], "am_start")
                    for row in item.launches if row["package"] not in covered
                ]
                db.executemany(
                    "INSERT INTO launches(iteration_id, package, type, total_ms, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in launch_rows],
                )
                db.executemany(
                    "INSERT INTO kills(iteration_id, ts_ns, process, pid, oom_adj, source) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.kills],
                )
                db.executemany(
                    "INSERT INTO cpufreq_residency(iteration_id, cluster, freq_khz, dur_ns) "
                    "VALUES (?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.cpufreq_residency],
                )
                db.executemany(
                    "INSERT INTO startups(iteration_id, package, type, ts_ns, dur_ns) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.startups],
                )
                db.executemany(
                    "INSERT INTO thread_states(iteration_id, process, thread, state, "
                    "cluster, dur_ns) VALUES (?, ?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.thread_states],
                )
                db.executemany(
                    "INSERT INTO freq_demand(iteration_id, cluster, freq_khz, needed_khz, "
                    "active_ns) VALUES (?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.freq_demand],
                )
                db.executemany(
                    "INSERT INTO wake_sources(iteration_id, cluster, cause, source, target, "
                    "count) VALUES (?, ?, ?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.wake_sources],
                )
                db.executemany(
                    "INSERT INTO task_wakeups(iteration_id, waker, wakee, count) "
                    "VALUES (?, ?, ?, ?)",
                    [(iteration_id, *row) for row in trace.task_wakeups],
                )
                light = dict(trace.light or {})
                if item.wakeup_sources:
                    db.executemany(
                        "INSERT INTO kernel_wakeups(iteration_id, name, active_count, "
                        "event_count, wakeup_count, expire_count, total_time_ms, "
                        "prevent_suspend_time_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [(iteration_id, *row) for row in read_wakeup_sources(
                            safe_path(raw.dir, item.wakeup_sources)
                        )],
                    )
                    light["wakeup_sources"] = True
                for key, value in (("light", light), ("placement", trace.placement),
                                   ("futex", trace.futex)):
                    if value:
                        db.execute(
                            "INSERT INTO meta(key, value) VALUES (?, ?)",
                            (f"iteration.{iteration_id}.{key}",
                             json.dumps(value, ensure_ascii=False, allow_nan=False)),
                        )
                db.executemany(
                    "INSERT INTO retention(iteration_id, step, package, alive_count) "
                    "VALUES (?, ?, ?, ?)",
                    [(iteration_id, row["step"], row["package"], len(row["alive"]))
                     for row in item.retention],
                )
                db.executemany(
                    "INSERT INTO notes(iteration_id, text) VALUES (?, ?)",
                    [(iteration_id, text) for text in local_notes],
                )
                compute_iteration_metrics(db, iteration_id, raw.meta)
            summary = scenario_summary(db)
            notes = [
                f"{row[0]}: {row[1]}" if row[0] is not None else row[1]
                for row in db.execute(
                    "SELECT iteration_id, text FROM notes ORDER BY rowid"
                )
            ]
        metrics = [
            {"name": row["scenario"] + "." + row["name"], "value": row["median"],
             "unit": row["unit"], "better": row["better"]}
            for row in summary
        ]
        metrics_path.write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    finally:
        db.close()
    return IngestResult(
        db_path, metrics_path, notes, len(raw.iterations),
        sum(item.status == "ok" for item in raw.iterations), stability_total,
    )
