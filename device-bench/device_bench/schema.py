# SPDX-License-Identifier: Apache-2.0
"""SQLite schema from contract v1."""

from pathlib import Path
import sqlite3

SCHEMA_VERSION = 1
FRAMEWORK_VERSION = "1"

DDL = """CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);           -- schema_version, framework_version, raw meta.json text
CREATE TABLE runs (id INTEGER PRIMARY KEY, label TEXT NOT NULL, stock INTEGER NOT NULL, device TEXT, build_id TEXT, created_utc TEXT, raw_dir TEXT);
CREATE TABLE iterations (id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), scenario TEXT NOT NULL, kind TEXT NOT NULL, rep INTEGER NOT NULL, start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT, package TEXT, UNIQUE(run_id, scenario, rep));
CREATE TABLE series (iteration_id INTEGER NOT NULL REFERENCES iterations(id), ts_ns INTEGER NOT NULL, signal TEXT NOT NULL, value REAL NOT NULL);
CREATE INDEX series_by_signal ON series(iteration_id, signal, ts_ns);
CREATE TABLE frames (iteration_id INTEGER NOT NULL, layer TEXT, process TEXT, expected_start_ns INTEGER, expected_dur_ns INTEGER, actual_start_ns INTEGER NOT NULL, actual_dur_ns INTEGER NOT NULL, jank_type TEXT, present_type TEXT);
CREATE TABLE launches (iteration_id INTEGER NOT NULL, package TEXT NOT NULL, type TEXT, total_ms REAL NOT NULL, source TEXT NOT NULL);   -- source: trace / am_start
CREATE TABLE kills (iteration_id INTEGER NOT NULL, ts_ns INTEGER NOT NULL, process TEXT, pid INTEGER, oom_adj INTEGER, source TEXT NOT NULL);
CREATE TABLE retention (iteration_id INTEGER NOT NULL, step INTEGER NOT NULL, package TEXT NOT NULL, alive_count INTEGER NOT NULL);
CREATE TABLE cpufreq_residency (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, freq_khz INTEGER NOT NULL, dur_ns INTEGER NOT NULL);
CREATE TABLE metrics (iteration_id INTEGER NOT NULL, name TEXT NOT NULL, value REAL NOT NULL, unit TEXT, better TEXT, PRIMARY KEY (iteration_id, name));
CREATE TABLE notes (iteration_id INTEGER, text TEXT NOT NULL);
CREATE TABLE marks (iteration_id INTEGER NOT NULL, ts_ns INTEGER NOT NULL, end_ns INTEGER, type TEXT NOT NULL, label TEXT NOT NULL);
CREATE TABLE startups (iteration_id INTEGER NOT NULL, package TEXT NOT NULL, type TEXT, ts_ns INTEGER NOT NULL, dur_ns INTEGER NOT NULL);
CREATE TABLE thread_states (iteration_id INTEGER NOT NULL, process TEXT NOT NULL, thread TEXT NOT NULL, state TEXT NOT NULL, cluster INTEGER, dur_ns INTEGER NOT NULL);
CREATE TABLE freq_demand (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, freq_khz INTEGER NOT NULL, needed_khz INTEGER NOT NULL, active_ns INTEGER NOT NULL);
CREATE TABLE wake_sources (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, cause TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE task_wakeups (iteration_id INTEGER NOT NULL, waker TEXT NOT NULL, wakee TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE kernel_wakeups (iteration_id INTEGER NOT NULL, name TEXT NOT NULL, active_count INTEGER NOT NULL, event_count INTEGER NOT NULL, wakeup_count INTEGER NOT NULL, expire_count INTEGER NOT NULL, total_time_ms INTEGER NOT NULL, prevent_suspend_time_ms INTEGER NOT NULL);
"""


def create_db(path: Path) -> sqlite3.Connection:
    """Create a new database without replacing an existing file."""
    if str(path) != ":memory:" and path.exists():
        raise FileExistsError(path)
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(DDL)
        db.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [("schema_version", str(SCHEMA_VERSION)),
             ("framework_version", FRAMEWORK_VERSION)],
        )
        db.commit()
        return db
    except Exception:
        db.close()
        raise


def open_db(path: Path) -> sqlite3.Connection:
    """Open an existing database read-only and verify its version."""
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute(
            "SELECT value FROM meta WHERE key = ?", ("schema_version",)
        ).fetchone()
        if row is None or row[0] != str(SCHEMA_VERSION):
            raise ValueError("Unsupported device-bench schema_version")
        return db
    except Exception:
        db.close()
        raise
