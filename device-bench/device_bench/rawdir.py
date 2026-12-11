# SPDX-License-Identifier: Apache-2.0
"""Validate raw-run metadata and confine referenced paths."""

from dataclasses import dataclass, field
import json
import math
from pathlib import Path, PureWindowsPath
from typing import Any


class RawContractError(Exception):
    """The input does not satisfy raw contract v1."""


@dataclass
class RawIteration:
    """One repetition from iterations.json."""

    scenario: str
    kind: str
    rep: int
    start_ns: int
    end_ns: int
    status: str
    reason: str | None = None
    trace: str | None = None
    samples: str | None = None
    marks: str | None = None
    wakeup_sources: str | None = None
    package: str | None = None
    launches: list[dict] = field(default_factory=list)
    retention: list[dict] = field(default_factory=list)
    stability: dict = field(default_factory=dict)


@dataclass
class RawRun:
    """A validated raw run."""

    dir: Path
    meta: dict
    iterations: list[RawIteration]


KINDS = {
    "idle", "launch_cold", "launch_warm", "retention", "scroll",
    "video", "game", "stress", "standby", "launch_chain", "chat",
}
_I64_MAX = (1 << 63) - 1


def safe_path(raw_dir: Path, rel: str) -> Path:
    """Resolve a nonempty relative path within the raw directory."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise RawContractError("Invalid relative path")
    p = Path(rel)
    win = PureWindowsPath(rel)
    if (p.is_absolute() or win.is_absolute() or win.drive
            or "\\" in rel or ".." in p.parts or p == Path(".")):
        raise RawContractError(f"Unsafe raw path: {rel!r}")
    try:
        root = Path(raw_dir).resolve()
        resolved = (root / p).resolve()
        if not resolved.is_relative_to(root) or resolved == root:
            raise RawContractError(f"Raw path escapes its directory: {rel!r}")
        return resolved
    except (OSError, RuntimeError, ValueError) as exc:
        raise RawContractError(f"Cannot resolve raw path: {rel!r}") from exc


def _integer(value: Any, name: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _I64_MAX:
        raise RawContractError(f"{name} must be an integer >= {minimum}")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise RawContractError(f"{name} must be a nonempty string")
    return value


def _number(value: Any, name: str) -> float:
    if type(value) not in (int, float):
        raise RawContractError(f"{name} must be finite")
    try:
        result = float(value)
    except (ValueError, OverflowError) as exc:
        raise RawContractError(f"{name} must be finite") from exc
    if not math.isfinite(result):
        raise RawContractError(f"{name} must be finite")
    return result


def _read_json(raw_dir: Path, rel: str) -> Any:
    try:
        with safe_path(raw_dir, rel).open(encoding="utf-8") as stream:
            return json.load(stream, parse_constant=lambda s: _bad_constant(s))
    except (OSError, UnicodeError, ValueError) as exc:
        raise RawContractError(f"Cannot read {rel}: {exc}") from exc


def _bad_constant(value: str) -> None:
    raise RawContractError(f"Non-finite JSON number: {value}")


def _validate_meta(meta: dict) -> None:
    for name in (
        "device", "kernel", "display", "battery", "thermal_zones",
        "apps", "plan", "collector",
    ):
        if meta.get(name) is not None and not isinstance(meta[name], dict):
            raise RawContractError(f"meta.{name} must be an object or null")
    if meta.get("created_utc") is not None:
        _text(meta["created_utc"], "meta.created_utc")
    for section, keys in (
        ("kernel", ("label", "uname", "build_id", "boot_sha256")),
        ("device", ("model", "serial_hash", "fingerprint", "soc")),
        ("battery", ("current_unit", "voltage_unit")),
    ):
        for key in keys:
            value = (meta.get(section) or {}).get(key)
            if value is not None:
                _text(value, f"meta.{section}.{key}")
    stock = (meta.get("kernel") or {}).get("stock")
    if stock is not None and type(stock) is not bool:
        raise RawContractError("kernel.stock must be boolean or null")
    battery = meta.get("battery") or {}
    sign = battery.get("current_sign")
    if sign is not None and (
        type(sign) not in (int, float) or sign not in (-1, 1)
    ):
        raise RawContractError("battery.current_sign must be -1 or 1")
    refresh = (meta.get("display") or {}).get("refresh_hz")
    if refresh is not None and _number(refresh, "refresh_hz") <= 0:
        raise RawContractError("refresh_hz must be positive")
    clusters = meta.get("clusters")
    if clusters is None:
        return
    if not isinstance(clusters, list):
        raise RawContractError("clusters must be an array or null")
    ids, cpus = set(), set()
    for cluster in clusters:
        if not isinstance(cluster, dict):
            raise RawContractError("cluster must be an object")
        cid = _integer(cluster.get("id"), "cluster.id")
        if cid in ids:
            raise RawContractError("Duplicate cluster id")
        ids.add(cid)
        for key in ("cpus", "freqs_khz"):
            values = cluster.get(key)
            if values is not None and not isinstance(values, list):
                raise RawContractError(f"cluster.{key} must be an array")
            for value in values or []:
                _integer(value, f"cluster.{key}", 0 if key == "cpus" else 1)
                if key == "cpus":
                    if value in cpus:
                        raise RawContractError("CPU belongs to multiple clusters")
                    cpus.add(value)


def load_raw(raw_dir: Path) -> RawRun:
    """Load contract v1, rejecting unsafe paths and invalid required fields."""
    root = Path(raw_dir).resolve()
    meta = _read_json(root, "meta.json")
    if (not isinstance(meta, dict) or type(meta.get("schema_version")) is not int
            or meta.get("schema_version") != 1
            or meta.get("kind") != "device-bench-raw"):
        raise RawContractError("Expected device-bench-raw schema_version 1")
    _validate_meta(meta)
    records = _read_json(root, "iterations.json")
    if not isinstance(records, list):
        raise RawContractError("iterations.json must be an array")
    iterations = []
    seen = set()
    for record in records:
        if not isinstance(record, dict):
            raise RawContractError("Iteration must be an object")
        scenario = _text(record.get("scenario"), "scenario")
        kind = _text(record.get("kind"), "kind")
        status = _text(record.get("status"), "status")
        if kind not in KINDS or status not in {"ok", "failed", "void"}:
            raise RawContractError("Unknown iteration kind or status")
        rep = _integer(record.get("rep"), "rep", 1)
        start = _integer(record.get("start_ns"), "start_ns")
        end = _integer(record.get("end_ns"), "end_ns")
        if end <= start:
            raise RawContractError("end_ns must exceed start_ns")
        if (scenario, rep) in seen:
            raise RawContractError("Duplicate scenario/rep")
        seen.add((scenario, rep))
        optional = {
            k: record.get(k) for k in (
                "reason", "trace", "samples", "marks", "wakeup_sources", "package",
            )
        }
        for key, value in optional.items():
            if value is not None:
                _text(value, key)
                if key in {"trace", "samples", "marks", "wakeup_sources"}:
                    if not safe_path(root, value).is_file():
                        raise RawContractError(f"Missing raw file: {value!r}")
        launches = record.get("launches", [])
        retention = record.get("retention", [])
        stability = record.get("stability", {})
        launches = [] if launches is None else launches
        retention = [] if retention is None else retention
        stability = {} if stability is None else stability
        if not isinstance(launches, list) or not isinstance(retention, list):
            raise RawContractError("launches and retention must be arrays")
        if not isinstance(stability, dict):
            raise RawContractError("stability must be an object")
        for launch in launches:
            if not isinstance(launch, dict):
                raise RawContractError("Launch must be an object")
            _text(launch.get("package"), "launch.package")
            if _number(launch.get("total_ms"), "launch.total_ms") < 0:
                raise RawContractError("launch.total_ms must be nonnegative")
            for key in ("type", "source"):
                if launch.get(key) is not None:
                    _text(launch[key], f"launch.{key}")
        steps = set()
        for point in retention:
            if not isinstance(point, dict):
                raise RawContractError("Retention point must be an object")
            step = _integer(point.get("step"), "retention.step", 1)
            if step in steps:
                raise RawContractError("Duplicate retention step")
            steps.add(step)
            _text(point.get("package"), "retention.package")
            alive = point.get("alive")
            if not isinstance(alive, list):
                raise RawContractError("retention.alive must be an array")
            for package in alive:
                _text(package, "retention.alive package")
            if len(set(alive)) != len(alive):
                raise RawContractError("Duplicate alive package")
        for key in ("anr", "crash", "kernel_warn"):
            _integer(stability.get(key, 0), f"stability.{key}")
        iterations.append(RawIteration(
            scenario, kind, rep, start, end, status, **optional,
            launches=launches, retention=retention, stability=stability,
        ))
    return RawRun(root, meta, iterations)
