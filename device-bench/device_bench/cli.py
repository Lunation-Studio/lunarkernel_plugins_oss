# SPDX-License-Identifier: Apache-2.0
"""Standalone device-bench commands."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .ingest import ingest
from .rawdir import RawContractError
from .synth import make_raw


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(4, f"{self.prog}: {message}\n")


def main(argv: list[str] | None = None) -> int:
    """Run a standalone command and return a plugin-compatible exit code."""
    parser = _Parser(prog="device-bench")
    commands = parser.add_subparsers(dest="command", required=True)
    synth = commands.add_parser("synth")
    synth.add_argument("out", type=Path)
    synth.add_argument("--label", required=True)
    synth.add_argument("--seed", type=int, default=0)
    synth.add_argument("--jank-scale", type=float, default=1.0)
    synth.add_argument("--power-scale", type=float, default=1.0)
    synth.add_argument("--launch-scale", type=float, default=1.0)
    synth.add_argument("--kill-shift", type=int, default=0)
    load = commands.add_parser("ingest")
    load.add_argument("raw", type=Path)
    load.add_argument("out", type=Path)
    load.add_argument("--tp-shell")
    report = commands.add_parser("report")
    report.add_argument("out", type=Path)
    report.add_argument("--compare", type=Path)
    report.add_argument("--aa", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "synth":
            print(make_raw(
                args.out, args.label, seed=args.seed, jank_scale=args.jank_scale,
                power_scale=args.power_scale, launch_scale=args.launch_scale,
                kill_shift=args.kill_shift,
            ))
        elif args.command == "ingest":
            print(json.dumps(
                asdict(ingest(args.raw, args.out, tp_shell=args.tp_shell)),
                default=str, ensure_ascii=False, allow_nan=False,
            ))
        else:
            from .report import build_report

            print(build_report(args.out, compare=args.compare, aa=args.aa))
        return 0
    except (RawContractError, ValueError) as exc:
        print(f"device-bench: {exc}", file=sys.stderr)
        return 4
    except Exception as exc:
        print(f"device-bench: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
