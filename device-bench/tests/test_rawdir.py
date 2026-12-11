# SPDX-License-Identifier: Apache-2.0
"""Validate raw contracts, path confinement and sample conversion."""

from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from device_bench.rawdir import RawContractError, load_raw, safe_path
from device_bench.samples import read_samples
from device_bench.schema import create_db, open_db


class RawDirTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "raw-run"
        self.root.mkdir()
        self.meta = {"schema_version": 1, "kind": "device-bench-raw"}
        self.record = {
            "scenario": "S0", "kind": "idle", "rep": 1,
            "start_ns": 0, "end_ns": 1_000_000_000, "status": "ok",
        }

    def write(self, records=None):
        (self.root / "meta.json").write_text(json.dumps(self.meta), encoding="utf-8")
        (self.root / "iterations.json").write_text(
            json.dumps([self.record] if records is None else records), encoding="utf-8"
        )

    def test_optional_fields_are_not_required(self):
        self.meta["kernel"] = None
        self.write()
        run = load_raw(self.root)
        self.assertEqual(run.dir, self.root.resolve())
        item = run.iterations[0]
        self.assertIsNone(item.trace)
        self.assertIsNone(item.package)
        self.assertEqual(item.stability, {})
        self.assertEqual(item.retention, [])

    def test_reject_unsafe_and_cross_platform_paths(self):
        for rel in ("/etc/passwd", "../escape", "raw/../escape", ".", "",
                    "C:/Windows/system.ini", r"C:\Windows\system.ini",
                    r"\\server\share\file", "raw/\x00x"):
            with self.subTest(rel=rel), self.assertRaises(RawContractError):
                safe_path(self.root, rel)

    def test_symlink_escapes_in_data_and_metadata(self):
        outside = Path(self.temp.name) / "outside"
        outside.write_text("{}", encoding="utf-8")
        link = self.root / "link"
        link.symlink_to(outside)
        with self.assertRaises(RawContractError):
            safe_path(self.root, "link")
        self.write()
        (self.root / "meta.json").unlink()
        (self.root / "meta.json").symlink_to(outside)
        with self.assertRaises(RawContractError):
            load_raw(self.root)

    def test_required_fields_duplicates_and_invalid_types(self):
        for key, value in (
            ("kind", "unknown"), ("status", "bad"), ("rep", True),
            ("rep", 0), ("start_ns", -1), ("end_ns", 0),
            ("end_ns", 1.5), ("end_ns", 1 << 63),
            ("trace", "../elsewhere"), ("samples", "missing.csv"),
            ("launches", [{"package": "p", "total_ms": float("nan")}]),
            ("retention", [{"step": 1, "package": "p", "alive": ["p", "p"]}]),
            ("stability", {"crash": -1}), ("stability", []),
            ("launches", {}), ("retention", False),
        ):
            original = dict(self.record)
            self.record[key] = value
            self.write()
            with self.subTest(key=key, value=value), self.assertRaises(RawContractError):
                load_raw(self.root)
            self.record = original
        self.write([self.record, self.record])
        with self.assertRaises(RawContractError):
            load_raw(self.root)

    def test_sample_units_sign_unknown_signals_and_async_pairing(self):
        samples = self.root / "samples.csv"
        samples.write_text(
            "ts_ns,signal,value\n"
            "0,bat_current,-100000\n"
            "0,bat_voltage,4000000\n"
            "1000000000,bat_current,-200000\n"
            "1000000000,bat_voltage,4000000\n"
            "0,temp_skin,32500\n0,unknown,7\n",
            encoding="utf-8",
        )
        notes = []
        rows = read_samples(samples, {
            "battery": {"current_unit": "uA", "current_sign": -1, "voltage_unit": "uV"},
        }, notes)
        power = {ts: value for ts, signal, value in rows if signal == "power_mw"}
        self.assertAlmostEqual(power[0], 400)
        self.assertAlmostEqual(power[1_000_000_000], 800)
        self.assertIn((0, "bat_current", -100000), rows)
        self.assertIn((0, "temp_skin_c", 32.5), rows)
        self.assertNotIn((0, "temp_skin", 32500), rows)
        self.assertIn((0, "unknown", 7), rows)
        self.assertFalse(notes)
        samples.write_text(
            "ts_ns,signal,value\n0,bat_current,100\n2,bat_current,200\n"
            "1,bat_voltage,4\n3,bat_voltage,4\n", encoding="utf-8",
        )
        rows = read_samples(samples, {
            "battery": {"current_unit": "mA", "current_sign": 1, "voltage_unit": "V"},
        }, [])
        self.assertEqual(
            [(ts, value) for ts, signal, value in rows if signal == "power_mw"],
            [(1, 400), (2, 800)],
        )

    def test_sample_errors_and_missing_units(self):
        samples = self.root / "samples.csv"
        for text in ("bad,header\n", "ts_ns,signal,value\n0,x,nan\n",
                     "ts_ns,signal,value\n-1,x,1\n", "ts_ns,signal,value\n0,x,1,extra\n"):
            samples.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaises(RawContractError):
                read_samples(samples, {}, [])
        samples.write_text(
            "ts_ns,signal,value\n0,bat_current,100\n0,bat_voltage,4\n",
            encoding="utf-8",
        )
        notes = []
        self.assertFalse(any(row[1] == "power_mw" for row in read_samples(samples, {}, notes)))
        self.assertTrue(notes)

    def test_schema_is_checked_without_creating_missing_databases(self):
        path = Path(self.temp.name) / "data.sqlite"
        db = create_db(path)
        db.execute("UPDATE meta SET value = ? WHERE key = ?", ("2", "schema_version"))
        db.commit()
        db.close()
        with self.assertRaises(ValueError):
            open_db(path)
        missing = Path(self.temp.name) / "missing.sqlite"
        with self.assertRaises(Exception):
            open_db(missing)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
