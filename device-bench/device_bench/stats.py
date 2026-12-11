# SPDX-License-Identifier: Apache-2.0
"""Bootstrap comparisons for contract v1 metrics."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import math
from pathlib import Path
import random
from statistics import median

from .metrics import scenario_summary
from .schema import open_db


@dataclass
class Comparison:
    """One scenario metric, with B minus A differences."""

    scenario: str
    name: str
    unit: str
    better: str | None
    a_median: float | None
    b_median: float | None
    diff: float | None
    rel_diff: float | None
    ci_low: float | None
    ci_high: float | None
    noise: float | None
    n_a: int
    n_b: int
    verdict: str


def _numbers(values: list[float]) -> list[float]:
    result = [float(value) for value in values]
    if not result or not all(math.isfinite(value) for value in result):
        raise ValueError("Samples must be nonempty and finite")
    return result


def _percentile(ordered: list[float], fraction: float) -> float:
    position = (len(ordered) - 1) * fraction
    left = math.floor(position)
    right = math.ceil(position)
    return ordered[left] + (ordered[right] - ordered[left]) * (position - left)


def bootstrap_diff_ci(
    a: list[float],
    b: list[float],
    *,
    iters: int = 10000,
    seed: int = 0,
    level: float = 0.95,
) -> tuple[float, float]:
    """Return a percentile bootstrap CI for median(B) minus median(A)."""
    if isinstance(iters, bool) or not isinstance(iters, int) or iters < 1:
        raise ValueError("iters must be a positive integer")
    if not math.isfinite(level) or not 0 < level < 1:
        raise ValueError("level must be between zero and one")
    a, b = _numbers(a), _numbers(b)
    rng = random.Random(seed)
    differences = []
    for _ in range(iters):
        a_sample = [a[rng.randrange(len(a))] for _ in a]
        b_sample = [b[rng.randrange(len(b))] for _ in b]
        differences.append(median(b_sample) - median(a_sample))
    differences.sort()
    tail = (1 - level) / 2
    return _percentile(differences, tail), _percentile(differences, 1 - tail)


def _summaries(path: Path) -> dict[tuple[str, str], dict]:
    with closing(open_db(Path(path))) as db:
        if db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] > 1:
            raise ValueError("A comparison database must contain only one run")
        items = scenario_summary(db)
    result = {}
    for item in items:
        key = (item["scenario"], item["name"])
        if key in result:
            raise ValueError("Duplicate scenario metric in summary")
        item = dict(item)
        item["values"] = _numbers(item["values"])
        item["unit"] = item.get("unit") or ""
        result[key] = item
    return result


def _pair(a: dict | None, b: dict | None) -> tuple:
    if a is not None and b is not None:
        if (a["unit"], a.get("better")) != (b["unit"], b.get("better")):
            raise ValueError("Metric unit or better direction differs between runs")
    av = a["values"] if a is not None else []
    bv = b["values"] if b is not None else []
    am = float(median(av)) if av else None
    bm = float(median(bv)) if bv else None
    difference = bm - am if am is not None and bm is not None else None
    ci = bootstrap_diff_ci(av, bv) if av and bv else (None, None)
    return av, bv, am, bm, difference, ci


def compare(
    a_db: Path, b_db: Path, aa_db: Path | None = None
) -> list[Comparison]:
    """Compare runs; aa_db is a second measurement of the A kernel."""
    a, b = _summaries(a_db), _summaries(b_db)
    aa = _summaries(aa_db) if aa_db is not None else None
    results = []
    for key in sorted(a.keys() | b.keys()):
        left, right = a.get(key), b.get(key)
        definition = left if left is not None else right
        assert definition is not None
        av, bv, am, bm, difference, (low, high) = _pair(left, right)
        noise: float | None = 0.0
        if aa is not None:
            noise = None
            if left is not None and key in aa:
                nv_a, nv_b, _, _, nd, (nl, nh) = _pair(left, aa[key])
                if len(nv_a) >= 3 and len(nv_b) >= 3:
                    assert nd is not None and nl is not None and nh is not None
                    noise = max(abs(nd - nl), abs(nh - nd))
        better = definition.get("better")
        verdict = "n/a"
        if (
            len(av) >= 3 and len(bv) >= 3
            and better in ("higher", "lower") and noise is not None
        ):
            assert difference is not None and low is not None and high is not None
            verdict = "same"
            if (low > 0 or high < 0) and abs(difference) > noise:
                improves = (difference > 0) == (better == "higher")
                verdict = "better" if improves else "worse"
        results.append(Comparison(
            scenario=key[0], name=key[1], unit=definition["unit"],
            better=better, a_median=am, b_median=bm, diff=difference,
            rel_diff=(difference / abs(am) if am not in (None, 0) and difference is not None else None),
            ci_low=low, ci_high=high, noise=noise, n_a=len(av), n_b=len(bv),
            verdict=verdict,
        ))
    return results
