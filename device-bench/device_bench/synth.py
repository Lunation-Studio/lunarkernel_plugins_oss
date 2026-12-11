# SPDX-License-Identifier: Apache-2.0
"""Generate deterministic raw fixtures containing real Perfetto packets."""

import csv
import io
import json
import math
from pathlib import Path
import random

DURATION_NS = 12_000_000_000
FRAME_COUNT = 600
VSYNC_NS = 16_666_667
PACKAGE = "com.android.settings"


def _varint(value: int) -> bytes:
    output = bytearray()
    while value >= 128:
        output.append((value & 127) | 128)
        value >>= 7
    output.append(value)
    return bytes(output)


def _wire(number: int, value: int | str | bytes) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode("utf-8") if isinstance(value, str) else value
    return _varint((number << 3) | 2) + _varint(len(data)) + data


def _packet(builder, ts: int):
    from perfetto.protos.perfetto.trace.perfetto_trace_pb2 import TracePacket

    packet = builder.add_packet()
    packet.CopyFrom(TracePacket(timestamp=ts, timestamp_clock_id=6))
    return packet


def _timeline(builder, ts: int, event: int, fields: dict) -> None:
    # The pip protos omit Android's FrameworksNativeTracePacket extension.
    # TracePacket preserves its field 76 and the FrameTimeline wire payload.
    message = b"".join(_wire(number, value) for number, value in fields.items())
    _packet(builder, ts).MergeFromString(_wire(76, _wire(event, message)))


def _atrace(builder, ts: int, pid: int, text: str) -> None:
    packet = _packet(builder, ts)
    packet.ftrace_events.cpu = 0
    event = packet.ftrace_events.event.add()
    event.timestamp, event.pid, event.print.buf = ts, pid, text


def _slice(builder, ts: int, dur: int, pid: int, name: str) -> None:
    _atrace(builder, ts, pid, f"B|{pid}|{name}")
    _atrace(builder, ts + dur, pid, "E")


def _trace(
    start: int, end: int, durations: list[int], janks: list[bool],
    launch_ns: int | None, kill_count: int,
) -> bytes:
    from perfetto.trace_builder.proto_builder import TraceProtoBuilder

    builder = TraceProtoBuilder()
    packet = _packet(builder, start)
    processes = [
        (100, "system_server"), (200, "/system/bin/surfaceflinger"),
        (300, PACKAGE), (400, "lmkd"),
    ] + [(501 + i, f"com.example.victim{i}") for i in range(kill_count)]
    for pid, name in processes:
        process = packet.process_tree.processes.add()
        process.pid, process.ppid = pid, 1
        process.cmdline.append(name)
        thread = packet.process_tree.threads.add()
        thread.tid, thread.tgid, thread.name = pid, pid, name
    for index, (duration, jank) in enumerate(zip(durations, janks)):
        ts = start + 1_000_000_000 + index * VSYNC_NS
        token, cookie = index + 1, index * 4 + 1
        _timeline(builder, ts, 1, {1: cookie, 2: token, 3: 200})
        _timeline(builder, ts + VSYNC_NS, 5, {1: cookie})
        _timeline(builder, ts, 2, {
            1: cookie + 1, 2: token, 3: 200, 4: 1, 5: 1, 6: 0, 7: 1, 8: 1,
        })
        _timeline(builder, ts + VSYNC_NS, 5, {1: cookie + 1})
        _timeline(builder, ts, 3, {
            1: cookie + 2, 2: token, 3: token, 4: 300, 5: PACKAGE + "/Main",
        })
        _timeline(builder, ts + VSYNC_NS, 5, {1: cookie + 2})
        _timeline(builder, ts, 4, {
            1: cookie + 3, 2: token, 3: token, 4: 300, 5: PACKAGE + "/Main",
            6: 2 if jank else 1, 7: int(not jank), 8: 0,
            9: 64 if jank else 1, 10: 1, 11: 1,
        })
        _timeline(builder, ts + duration, 5, {1: cookie + 3})
    if launch_ns is not None:
        ts = start + 1_000_000_000
        _atrace(builder, ts, 100, "S|100|launchingActivity#1|1")
        _atrace(builder, ts + launch_ns, 100, "F|100|launchingActivity#1|1")
        _atrace(
            builder, ts + launch_ns, 100,
            "I|100|launchingActivity#1:completed-cold:" + PACKAGE,
        )
        for index, name in enumerate(("bindApplication", "activityStart", "activityResume")):
            offset = (index + 1) * launch_ns // 5
            _slice(builder, ts + offset, max(1, launch_ns // 10), 300, name)
    for index in range(kill_count):
        ts = start + (index + 1) * (end - start) // (kill_count + 1)
        _slice(builder, ts, 100_000, 400, f"lmk,{501 + index},8,900")
    for cpu in (0, 1, 2, 3):
        low, high = (600_000, 1_800_000) if cpu < 2 else (1_000_000, 3_000_000)
        for ts, freq in ((start, low), ((start + end) // 2, high), (end, high)):
            packet = _packet(builder, ts)
            packet.ftrace_events.cpu = cpu
            event = packet.ftrace_events.event.add()
            event.timestamp, event.pid = ts, 0
            event.cpu_frequency.cpu_id, event.cpu_frequency.state = cpu, freq
    builder.trace.packet.sort(key=lambda packet: packet.timestamp)
    return builder.serialize()


def _samples(start: int, current: int, temp_mc: int) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["ts_ns", "signal", "value"])
    for second in range(13):
        ts = start + second * 1_000_000_000
        writer.writerows([
            (ts, "bat_current", current), (ts, "bat_voltage", 4_000_000),
            (ts, "temp_skin", temp_mc + 100 * second),
            (ts, "cpu_maxfreq_c0", 1_200_000 if 4 <= second < 8 else 1_800_000),
            (ts, "cpu_maxfreq_c1", 2_000_000 if 6 <= second < 10 else 3_000_000),
            (ts, "mem_available", 2_000_000 - second * 1000),
            (ts, "psi_memory_some_avg10", 0.1),
        ])
    return output.getvalue()


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    x = (len(ordered) - 1) * q
    low, high = math.floor(x), math.ceil(x)
    return ordered[low] * (high - x) + ordered[high] * (x - low) if high != low else ordered[low]


def make_raw(
    out: Path, label: str, *, seed: int = 0, jank_scale: float = 1.0,
    power_scale: float = 1.0, launch_scale: float = 1.0, kill_shift: int = 0,
) -> Path:
    """Write a new synthetic raw directory and its injection manifest."""
    if not isinstance(label, str) or not label:
        raise ValueError("label must be nonempty")
    for name, value in (
        ("jank_scale", jank_scale), ("power_scale", power_scale),
        ("launch_scale", launch_scale),
    ):
        if not math.isfinite(value) or value < 0 or (name != "jank_scale" and value == 0):
            raise ValueError(f"{name} must be finite and positive (jank may be zero)")
    if type(kill_shift) is not int:
        raise ValueError("kill_shift must be an integer")
    # Keep the launch inside the fixed observation window for any scale.
    if launch_scale > 9:
        raise ValueError("launch_scale must be <= 9 for this fixture")
    root = Path(out).resolve()
    root.mkdir(parents=True, exist_ok=False)
    (root / "raw").mkdir()
    rng = random.Random(seed)
    expected = {}
    meta = {
        "schema_version": 1, "kind": "device-bench-raw",
        "created_utc": "2026-11-15T00:00:00Z",
        "device": {"model": "synthetic", "serial_hash": "000000000000",
                   "fingerprint": "synthetic/device-bench", "soc": "synthetic"},
        "kernel": {"label": label, "uname": "Linux synthetic", "build_id": None,
                   "stock": False, "boot_sha256": None},
        "display": {"refresh_hz": 60, "brightness": 128, "auto_brightness": False},
        "battery": {"current_unit": "uA", "current_sign": 1, "voltage_unit": "uV",
                    "level_start": 70, "temp_start_c": 30, "charging": False},
        "clusters": [
            {"id": 0, "cpus": [0, 1], "freqs_khz": [600_000, 1_200_000, 1_800_000]},
            {"id": 1, "cpus": [2, 3], "freqs_khz": [1_000_000, 2_000_000, 3_000_000]},
        ],
        "thermal_zones": {"skin": "thermal_zone0"}, "apps": {PACKAGE: "1"},
        "plan": {"name": "synthetic", "sha256": None},
        "collector": {"name": "device-bench", "version": "1"},
        "synth": {"seed": seed, "expected": expected},
    }
    iterations = []
    for scenario, kind in (("S0", "idle"), ("S1", "launch_cold"),
                           ("S3", "retention"), ("S4", "scroll")):
        for rep in range(1, 4):
            start = (1 + len(iterations) * 20) * 1_000_000_000
            end = start + DURATION_NS
            current = max(1, round(250_000 * power_scale * rng.uniform(0.975, 1.025)))
            temp_mc = 30_000 + rng.randrange(-150, 151)
            durations, janks = [], []
            if kind == "scroll":
                for _ in range(FRAME_COUNT):
                    jank = rng.random() < min(0.95, 0.12 * jank_scale)
                    multiple = rng.uniform(2.1, 3.5) if jank else rng.uniform(0.65, 0.95)
                    durations.append(round(VSYNC_NS * multiple))
                    janks.append(jank)
            launch_ns = (
                max(10, round(500_000_000 * launch_scale * rng.uniform(0.975, 1.025)))
                if kind == "launch_cold" else None
            )
            retention = []
            first_drop = max(2, min(7, 5 + kill_shift))
            counts = []
            if kind == "retention":
                for step in range(1, 7):
                    count = step if step < first_drop else max(0, counts[-1] - 1)
                    counts.append(count)
                    retention.append({
                        "step": step, "package": f"com.example.app{step}",
                        "alive": [f"com.example.app{i}" for i in range(1, count + 1)],
                    })
            kills = sum(
                max(0, previous - current_count)
                for previous, current_count in zip(counts, counts[1:])
            )
            stem = f"raw/{scenario}-{rep}"
            trace_rel, samples_rel = stem + ".perfetto-trace", stem + ".samples.csv"
            (root / trace_rel).write_bytes(
                _trace(start, end, durations, janks, launch_ns, kills)
            )
            (root / samples_rel).write_text(
                _samples(start, current, temp_mc), encoding="utf-8"
            )
            iterations.append({
                "scenario": scenario, "kind": kind, "rep": rep,
                "start_ns": start, "end_ns": end, "status": "ok", "reason": None,
                "trace": trace_rel, "samples": samples_rel,
                "package": PACKAGE if kind in {"scroll", "launch_cold"} else None,
                "launches": (
                    [{"package": PACKAGE, "type": "cold", "total_ms": 99_999,
                      "source": "am_start"}] if launch_ns is not None else []
                ),
                "retention": retention,
                "stability": {"anr": 0, "crash": 0, "kernel_warn": 0},
            })
            power = current * 0.004
            metrics = {
                "power_avg_mw": power, "energy_mj": power * 12,
                "temp_skin_peak_c": (temp_mc + 1200) / 1000,
                "temp_skin_end_c": (temp_mc + 1200) / 1000,
                # 2.4 s edge windows: samples 0-2 s vs 10-12 s, +1.0 C over 0.2 min.
                "temp_skin_rise_c_per_min": 5.0,
                "throttle_pct": 50, "kills": kills, "stability_events": 0,
                "cpu_c0_avg_freq_mhz": 1200, "cpu_c1_avg_freq_mhz": 2000,
            }
            if durations:
                metrics.update({
                    "fps": FRAME_COUNT / 12, "jank_pct": sum(janks) * 100 / FRAME_COUNT,
                    "frames_over_2vsync": sum(d > 2e9 / 60 for d in durations),
                    "frames_over_3vsync": sum(d > 3e9 / 60 for d in durations),
                    "energy_per_frame_mj": power * 12 / FRAME_COUNT,
                })
                for p in (50, 90, 95, 99):
                    metrics[f"frame_p{p}_ms"] = _quantile(
                        [d / 1e6 for d in durations], p / 100
                    )
            if launch_ns is not None:
                metrics["launch_ms"] = launch_ns / 1e6
            if counts:
                metrics["retention_alive_final"] = counts[-1]
                metrics["retention_first_kill_step"] = next(
                    (step for step, (a, b) in enumerate(zip(counts, counts[1:]), 2)
                     if b < a),
                    len(counts) + 1,
                )
            expected[f"{scenario}.{rep}"] = {
                "frames": len(durations), "launches": int(launch_ns is not None),
                "kills": kills, "metrics": metrics,
            }
    (root / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    (root / "iterations.json").write_text(
        json.dumps(iterations, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return root
