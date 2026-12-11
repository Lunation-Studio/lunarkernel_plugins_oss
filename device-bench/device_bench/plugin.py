# SPDX-License-Identifier: Apache-2.0
"""Lunar build-chain plugin protocol v1 entry point."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import traceback

from .ingest import ingest
from .rawdir import RawContractError, load_raw
from .report import build_report
from .schema import open_db

PLUGIN = "device-bench"
VERSION = "1"


class _Rejected(Exception):
    """An unusable context, argument, or raw contract."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _Rejected(message)


def _context() -> dict:
    filename = os.environ.get("LUNAR_PLUGIN_CONTEXT")
    try:
        text = Path(filename).read_text(encoding="utf-8") if filename else sys.stdin.read()
        context = json.loads(text)
    except (OSError, ValueError, UnicodeError) as exc:
        raise _Rejected(f"Cannot read plugin context: {exc}") from exc
    if not isinstance(context, dict) or type(context.get("schema_version")) is not int:
        raise _Rejected("Context must be an object with schema_version = 1")
    if context["schema_version"] != 1:
        raise _Rejected("Unsupported context schema_version")
    for key in ("plugin", "run", "build"):
        if not isinstance(context.get(key), dict):
            raise _Rejected(f"Context has no {key} object")
    if context["plugin"].get("name") != PLUGIN:
        raise _Rejected("Context plugin name must be device-bench")
    version = context["plugin"].get("version", VERSION)
    if not isinstance(version, str):
        raise _Rejected("Context plugin version must be a string")
    if not isinstance(context["build"].get("id"), str) or not context["build"]["id"]:
        raise _Rejected("Context has no build id")
    directory = context["run"].get("dir")
    if not isinstance(directory, str) or not directory or not Path(directory).is_absolute():
        raise _Rejected("Context run.dir must be an absolute path")
    args = context["run"].get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise _Rejected("Context run.args must be a string array")
    if os.environ.get("LUNAR_PLUGIN_OUT"):
        if Path(os.environ["LUNAR_PLUGIN_OUT"]).resolve() != Path(directory).resolve():
            raise _Rejected("LUNAR_PLUGIN_OUT differs from context run.dir")
    return context


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = _Parser(prog=PLUGIN, add_help=False, allow_abbrev=False)
    subcommands = parser.add_subparsers(dest="command", required=True)
    command = subcommands.add_parser("ingest", add_help=False, allow_abbrev=False)
    command.add_argument("--raw", type=Path, required=True)
    command.add_argument("--compare", type=Path)
    command.add_argument("--aa", type=Path)
    command.add_argument("--tp-shell")
    args = parser.parse_args(argv)
    if args.aa is not None and args.compare is None:
        raise _Rejected("--aa requires --compare")
    for directory in (args.compare, args.aa):
        if directory is None:
            continue
        path = directory / "data.sqlite"
        try:
            if not path.is_file():
                raise ValueError(f"No database: {path}")
            with closing(open_db(path)):
                pass
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise _Rejected(f"Invalid comparison directory: {exc}") from exc
    return args


def _check(name: str, passed: bool, expected: str, actual: str) -> dict:
    return {"name": name, "status": "pass" if passed else "fail",
            "expected": expected, "actual": actual, "note": None}


def _metrics(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("metrics.json must contain an array")
    metrics = []
    names = set()
    for item in data:
        if not isinstance(item, dict) or set(item) != {"name", "value", "unit", "better"}:
            raise ValueError("Invalid metrics.json fields")
        name, value = item["name"], item["value"]
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("Invalid or duplicate metric name")
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Metric value must be a finite number")
        if not isinstance(item["unit"], str) or item["better"] not in (None, "higher", "lower"):
            raise ValueError("Invalid metric unit or better direction")
        names.add(name)
        metrics.append(dict(item))
    return metrics


def _artifact(path: Path, out: Path) -> str:
    path = path.resolve()
    if not path.is_relative_to(out) or not path.is_file():
        raise ValueError("Artifact must be a file inside the plugin output directory")
    return path.relative_to(out).as_posix()


def _run(context: dict, args: argparse.Namespace) -> int:
    out = Path(context["run"]["dir"]).resolve()
    raw_dir = args.raw.resolve()
    if out.is_relative_to(raw_dir):
        raise _Rejected("Plugin output must be outside the raw run directory")
    try:
        raw = load_raw(raw_dir)
    except (RawContractError, OSError, UnicodeError, ValueError) as exc:
        raise _Rejected(f"Invalid raw run: {exc}") from exc
    out.mkdir(parents=True, exist_ok=True)
    try:
        result = ingest(
            raw_dir, out,
            tp_shell=args.tp_shell or os.environ.get("DEVICE_BENCH_TP_SHELL"),
        )
    except RawContractError as exc:
        raise _Rejected(f"Invalid raw run: {exc}") from exc
    total, ok, stability = result.iterations_total, result.iterations_ok, result.stability_total
    checks = [
        _check("raw.valid", True, "contract v1", "valid"),
        _check("iterations.ok_ratio", total > 0 and ok * 5 >= total * 4,
               ">= 80%", f"{ok}/{total} ({ok / total * 100 if total else 0:.2f}%)"),
        _check("stability", stability == 0, "0 events", f"{stability} events"),
    ]
    notes = list(result.notes)
    kernel = raw.meta.get("kernel") or {}
    raw_build = kernel.get("build_id")
    build_id = context["build"]["id"]
    if raw_build != build_id:
        notes.append(f"Raw kernel build_id {raw_build!r} differs from context build_id {build_id!r}.")
    report = build_report(out, compare=args.compare, aa=args.aa)
    metrics = _metrics(result.metrics_path)
    artifact_paths = [result.db_path, result.metrics_path, report]
    artifact_paths.extend(sorted(report.parent.glob("*.png")))
    artifacts = sorted({_artifact(path, out) for path in artifact_paths})
    failed = any(check["status"] == "fail" for check in checks)
    payload = {
        "schema_version": 1, "plugin": PLUGIN,
        "plugin_version": context["plugin"].get("version", VERSION),
        "build_id": build_id, "status": "failed" if failed else "passed",
        "summary": f"{ok}/{total} iterations ok; {stability} stability events",
        "checks": checks, "metrics": metrics, "artifacts": artifacts, "notes": notes,
    }
    target = out / "result.json"
    if not target.resolve().is_relative_to(out):
        raise ValueError("result.json escapes the plugin output directory")
    target.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                      encoding="utf-8")
    print(payload["summary"], file=sys.stderr)
    return 3 if failed else 0


def main(argv: list[str] | None = None) -> int:
    """Run the plugin, returning Lunar's 0, 3, 4, or 1 exit code."""
    try:
        context = _context()
        arguments = list(sys.argv[1:] if argv is None else argv)
        if not arguments:
            arguments = context["run"].get("args", [])
        return _run(context, _arguments(arguments))
    except _Rejected as exc:
        print(f"{PLUGIN}: {exc}", file=sys.stderr)
        return 4
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
