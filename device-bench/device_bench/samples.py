# SPDX-License-Identifier: Apache-2.0
"""Read long-form samples and convert battery and thermal units."""

from collections import defaultdict
from contextlib import contextmanager
import csv
import io
import math
from pathlib import Path
from typing import BinaryIO, Iterator

from .rawdir import RawContractError

_CURRENT = {"A": 1.0, "mA": 1e-3, "uA": 1e-6, "µA": 1e-6, "μA": 1e-6}
_VOLTAGE = {"V": 1.0, "mV": 1e-3, "uV": 1e-6, "µV": 1e-6, "μV": 1e-6}


@contextmanager
def open_binary(path: Path) -> Iterator[BinaryIO]:
    """Open plain data or stream-decompress a .zst file."""
    try:
        with path.open("rb") as source:
            if path.suffix == ".zst":
                try:
                    import zstandard
                except ImportError as exc:
                    raise RawContractError("Reading .zst requires zstandard") from exc
                with zstandard.ZstdDecompressor().stream_reader(source) as stream:
                    yield stream
            else:
                yield source
    except RawContractError:
        raise
    except Exception as exc:
        raise RawContractError(f"Cannot read {path.name}: {exc}") from exc


def read_samples(
    path: Path, meta: dict, notes: list[str],
) -> list[tuple[int, str, float]]:
    """Keep raw signals and derive power at shared current/voltage coverage."""
    rows = []
    with open_binary(path) as binary:
        with io.TextIOWrapper(binary, encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != ["ts_ns", "signal", "value"]:
                raise RawContractError("samples header must be ts_ns,signal,value")
            for number, row in enumerate(reader, 2):
                try:
                    if None in row or any(v is None for v in row.values()):
                        raise ValueError("Wrong column count")
                    ts = int(row["ts_ns"])
                    value = float(row["value"])
                    signal = row["signal"]
                    if (not 0 <= ts < (1 << 63) or not math.isfinite(value)
                            or not signal or "\x00" in signal):
                        raise ValueError("Invalid timestamp, signal or value")
                except (ValueError, TypeError, OverflowError) as exc:
                    raise RawContractError(f"Invalid sample row {number}") from exc
                rows.append((ts, signal, value))
    signals: dict[str, dict[int, float]] = defaultdict(dict)
    derived = []
    for ts, signal, value in rows:
        signals[signal][ts] = value
        if signal.startswith("temp_") and not signal.endswith("_c"):
            derived.append((ts, signal + "_c", value / 1000))
    # A temperature is replaced by its converted signal.
    rows = [r for r in rows if not (
        r[1].startswith("temp_") and not r[1].endswith("_c")
    )]
    current = signals.get("bat_current", {})
    voltage = signals.get("bat_voltage", {})
    battery = meta.get("battery") or {}
    ci = _CURRENT.get(battery.get("current_unit"))
    cv = _VOLTAGE.get(battery.get("voltage_unit"))
    sign = battery.get("current_sign")
    if current or voltage:
        if ci is None or cv is None or sign not in (-1, 1):
            notes.append("power: missing/unsupported battery units or current_sign")
        elif current and voltage:
            # Hold each reading until its next update; do not extend past
            # either sensor's last sample or before both have a first sample.
            start = max(min(current), min(voltage))
            end = min(max(current), max(voltage))
            c = v = None
            for ts in sorted(current.keys() | voltage.keys()):
                c = current.get(ts, c)
                v = voltage.get(ts, v)
                if start <= ts <= end and c is not None and v is not None:
                    power = c * ci * sign * v * cv * 1000
                    if not math.isfinite(power):
                        raise RawContractError("Non-finite converted power")
                    derived.append((ts, "power_mw", power))
            if end <= start:
                notes.append("power: less than two timestamps of shared sensor coverage")
        else:
            notes.append("power: current or voltage samples are missing")
    # Sensor-derived power takes precedence over an injected power_mw signal.
    if any(signal == "power_mw" for _, signal, _ in derived):
        rows = [row for row in rows if row[1] != "power_mw"]
    return sorted(rows + derived, key=lambda row: (row[0], row[1]))
