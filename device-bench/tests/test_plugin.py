# SPDX-License-Identifier: Apache-2.0
"""End-to-end plugin protocol tests with synthesized raw runs."""

from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))


class PluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        for dependency in ("perfetto", "matplotlib"):
            if importlib.util.find_spec(dependency) is None:
                raise unittest.SkipTest(f"{dependency} is unavailable")
        try:
            from device_bench.synth import make_raw
        except ImportError as exc:
            raise unittest.SkipTest(f"Synthesizer is unavailable: {exc}") from exc
        cls.shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.shared.cleanup)
        cls.source = make_raw(Path(cls.shared.name) / "source", "synthetic-A", seed=7)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = self.root / "raw-run"
        shutil.copytree(self.source, self.raw)

    def entry(self, args: list[str] | None = None, *, stdin_only: bool = False) -> tuple:
        out = self.root / "out"
        out.mkdir()
        arguments = args if args is not None else ["ingest", "--raw", str(self.raw)]
        context = {
            "schema_version": 1,
            "plugin": {"name": "device-bench", "version": "1", "dir": str(PLUGIN_DIR)},
            "run": {"id": "test-run", "dir": str(out), "args": arguments},
            "lunar": {"exe": "/unused/lunar", "argv_prefix": ["/unused/lunar"]},
            "build": {"id": "build-A", "dist": str(self.root), "profile": None,
                      "source": "test", "kernel_release": "6.12", "version": "test",
                      "features": [], "image": None, "config": None,
                      "build_json": str(self.root / "build.json")},
            "runner": "host", "jobs": 1, "future_context_field": True,
        }
        context_path = out / "context.json"
        context_path.write_text(json.dumps(context), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PLUGIN_DIR) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["LUNAR_PLUGIN_OUT"] = str(out)
        if stdin_only:
            env.pop("LUNAR_PLUGIN_CONTEXT", None)
        else:
            env["LUNAR_PLUGIN_CONTEXT"] = str(context_path)
        command = [sys.executable, "-B", "-m", "device_bench.plugin"]
        if not stdin_only:
            command.extend(arguments)
        completed = subprocess.run(command, input=json.dumps(context), text=True,
                                   capture_output=True, cwd=out, env=env, timeout=180)
        path = out / "result.json"
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        return completed, payload, out

    def assert_protocol(self, payload: dict, out: Path, status: str) -> None:
        self.assertEqual(set(payload), {
            "schema_version", "plugin", "plugin_version", "build_id", "status",
            "summary", "checks", "metrics", "artifacts", "notes",
        })
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["plugin"], "device-bench")
        self.assertEqual(payload["plugin_version"], "1")
        self.assertEqual(payload["build_id"], "build-A")
        self.assertEqual(payload["status"], status)
        self.assertIsInstance(payload["summary"], str)
        self.assertTrue(all(isinstance(note, str) for note in payload["notes"]))
        self.assertEqual({check["name"] for check in payload["checks"]},
                         {"raw.valid", "iterations.ok_ratio", "stability"})
        for check in payload["checks"]:
            self.assertEqual(set(check), {"name", "status", "expected", "actual", "note"})
            self.assertIn(check["status"], ("pass", "fail", "skip"))
            for key in ("expected", "actual", "note"):
                self.assertTrue(check[key] is None or isinstance(check[key], str))
        failed = any(check["status"] == "fail" for check in payload["checks"])
        self.assertEqual(failed, status == "failed")
        for metric in payload["metrics"]:
            self.assertEqual(set(metric), {"name", "value", "unit", "better"})
            self.assertIsInstance(metric["name"], str)
            self.assertIsInstance(metric["unit"], str)
            self.assertIn(metric["better"], ("higher", "lower", None))
            self.assertIn(type(metric["value"]), (int, float))
            self.assertTrue(math.isfinite(metric["value"]))
        self.assertEqual(payload["metrics"], json.loads(
            (out / "metrics.json").read_text(encoding="utf-8")))
        for artifact in payload["artifacts"]:
            relative = Path(artifact)
            self.assertFalse(relative.is_absolute())
            self.assertNotIn("..", relative.parts)
            self.assertTrue((out / relative).resolve().is_relative_to(out.resolve()))
            self.assertTrue((out / relative).is_file())
        self.assertIn("data.sqlite", payload["artifacts"])
        self.assertIn("metrics.json", payload["artifacts"])
        self.assertIn("report/report.md", payload["artifacts"])
        self.assertTrue(any(name.endswith(".png") for name in payload["artifacts"]))

    def test_pass_and_build_id_mismatch_note(self) -> None:
        meta_path = self.raw / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.setdefault("kernel", {})["build_id"] = "another-build"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        before = {p.relative_to(self.raw): p.read_bytes() for p in self.raw.rglob("*") if p.is_file()}
        completed, payload, out = self.entry()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assert_protocol(payload, out, "passed")
        self.assertTrue(any("build_id" in note and "another-build" in note for note in payload["notes"]))
        after = {p.relative_to(self.raw): p.read_bytes() for p in self.raw.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_stability_failure_returns_three(self) -> None:
        path = self.raw / "iterations.json"
        iterations = json.loads(path.read_text(encoding="utf-8"))
        iterations[0]["stability"] = {"anr": 1, "crash": 0, "kernel_warn": 0}
        path.write_text(json.dumps(iterations), encoding="utf-8")
        completed, payload, out = self.entry()
        self.assertEqual(completed.returncode, 3, completed.stderr)
        self.assert_protocol(payload, out, "failed")
        self.assertEqual(next(c["status"] for c in payload["checks"] if c["name"] == "stability"), "fail")

    def test_low_ok_ratio_returns_three(self) -> None:
        path = self.raw / "iterations.json"
        iterations = json.loads(path.read_text(encoding="utf-8"))
        for iteration in iterations[:len(iterations) // 5 + 1]:
            iteration["status"], iteration["reason"] = "void", "thermal limit"
        path.write_text(json.dumps(iterations), encoding="utf-8")
        completed, payload, out = self.entry()
        self.assertEqual(completed.returncode, 3, completed.stderr)
        self.assert_protocol(payload, out, "failed")
        self.assertEqual(next(c["status"] for c in payload["checks"]
                              if c["name"] == "iterations.ok_ratio"), "fail")

    def test_raw_path_traversal_returns_four(self) -> None:
        path = self.raw / "iterations.json"
        iterations = json.loads(path.read_text(encoding="utf-8"))
        iterations[0]["trace"] = "../outside.perfetto-trace"
        path.write_text(json.dumps(iterations), encoding="utf-8")
        completed, payload, _ = self.entry()
        self.assertEqual(completed.returncode, 4, completed.stderr)
        self.assertIsNone(payload)

    def test_invalid_arguments_return_four(self) -> None:
        completed, payload, _ = self.entry(["ingest", "--raw", str(self.raw), "--unknown"])
        self.assertEqual(completed.returncode, 4, completed.stderr)
        self.assertIsNone(payload)

    def test_stdin_context_and_context_arguments(self) -> None:
        completed, payload, out = self.entry(stdin_only=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assert_protocol(payload, out, "passed")


if __name__ == "__main__":
    unittest.main()
