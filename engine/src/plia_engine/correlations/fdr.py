"""Correlations across Platte Lake and its tributary stations, with false-discovery control.

Three stages of questions, tested together as one family per method:

1. within one station: do its parameters move together?
2. across stream stations: does one parameter move together along the watershed?
3. from stream to lake: does a stream parameter move with a lake parameter?

Stream pairs that differ in both station and parameter are not tested; they answer no question and
would only weaken the false-discovery correction for the pairs that do.

Water samples taken weeks apart are not independent: warm months follow warm months. Treating them
as independent makes almost any two seasonal series "significant". Each p-value therefore uses an
effective sample size reduced for lag-1 autocorrelation, and ``deseasonalize=True`` removes each
series' yearly cycle first, which asks whether *unusual* values coincide.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date
from itertools import combinations
from math import sqrt
from typing import Any, Literal, NamedTuple

import numpy as np
from pydantic import BaseModel, Field
from scipy import stats

from ..contracts import RemediatedDataset

LAKE = "Platte Lake"
DUPLICATE_FLAG = "quarantined_cross_site_duplicate"
CONDUCTIVITY_OUTLIER_FLAG = "cond_outlier_review"
MIN_PAIRS = 10
MIN_SEASONAL_YEARS = 3  # fewer years cannot tell a normal season from an unusual one
SEASONAL_HARMONICS = 2
ALPHA = 0.05

STREAM_PROBE_PARAMETERS = ("do_mg_l", "temp_f", "ph", "cond_us_cm")
LAKE_CHEMISTRY_PARAMETERS = ("vol_wt_tp", "bot_tp", "tdp", "no3", "chl", "secchi_ft")
# name: probe field, depth in feet
LAKE_PROBE_PARAMETERS = {
    "surface_temp_f": ("temp_f", 0.0),
    "surface_cond_us_cm": ("cond_us_cm", 0.0),
    "bottom_do_mg_l": ("do_mg_l", 90.0),
}
# One is computed from the other, so their correlation is arithmetic rather than evidence.
STRUCTURAL_PAIRS = frozenset({frozenset({"vol_wt_tp", "bot_tp"})})


class SeriesKey(NamedTuple):
    site: str
    parameter: str

    @property
    def label(self) -> str:
        return f"{self.site} | {self.parameter}"


Series = dict[date, float]


class CorrelationPair(BaseModel):
    stage: Literal[1, 2, 3]
    site_a: str
    parameter_a: str
    site_b: str
    parameter_b: str
    n: int = Field(description="Days on which both were measured.")
    n_effective: float = Field(description="n reduced for autocorrelation; used for p-values.")
    first_date: date
    last_date: date
    pearson_r: float
    pearson_p: float
    pearson_q: float
    pearson_significant: bool
    spearman_rho: float
    spearman_p: float
    spearman_q: float
    spearman_significant: bool


class FdrCorrelationMatrix(BaseModel):
    method: str = "Benjamini-Hochberg"
    alpha: float
    deseasonalized: bool
    pairs_tested: int
    pairs_skipped: int = Field(description="Too few shared days, or a series that never varies.")
    pearson_significant: int
    spearman_significant: int
    pairs: list[CorrelationPair]
    heatmap: dict[str, Any]


def collect_series(dataset: RemediatedDataset) -> dict[SeriesKey, Series]:
    """Daily mean per station and parameter, without values that remediation set aside.

    A TP value copied between two stations would correlate perfectly with itself, so both copies
    are left out. Conductivity of 0 is an instrument blank.
    """
    extract = dataset.extract
    readings: dict[SeriesKey, dict[date, list[float]]] = defaultdict(lambda: defaultdict(list))

    def add(site: str, parameter: str, day: date | None, value: float | None) -> None:
        if day is None or value is None or (parameter.endswith("cond_us_cm") and value <= 0):
            return
        readings[SeriesKey(site, parameter)][day].append(value)

    for r in extract.stream_chemistry:
        if DUPLICATE_FLAG not in r.flags:
            add(r.site, "tp_ug_l", r.sample_date, r.tp_ug_l)
    for r in extract.stream_probe:
        for parameter in STREAM_PROBE_PARAMETERS:
            if parameter != "cond_us_cm" or CONDUCTIVITY_OUTLIER_FLAG not in r.flags:
                add(r.site, parameter, r.sample_date, getattr(r, parameter))
    for r in extract.lake_chemistry:
        if r.parameter in LAKE_CHEMISTRY_PARAMETERS:
            add(LAKE, r.parameter, r.sample_date, r.value)
    for r in extract.lake_probe:
        for name, (field, depth) in LAKE_PROBE_PARAMETERS.items():
            if r.depth_ft == depth:
                add(LAKE, name, r.sample_date, getattr(r, field))
    return {
        key: {day: float(np.mean(values)) for day, values in sorted(by_day.items())}
        for key, by_day in sorted(readings.items())
    }


def _without_season(series: Series) -> Series:
    """Departures from the series' own yearly cycle, fitted as an annual and a half-yearly wave.

    Calendar-month means would leave the rise or fall *inside* each month, and two series that share
    it would still look related. Series that span fewer than three years are dropped.
    """
    if len({day.year for day in series}) < MIN_SEASONAL_YEARS:
        return {}
    values = np.fromiter(series.values(), dtype=float)
    angle = np.array([2 * np.pi * day.timetuple().tm_yday / 365.25 for day in series])
    waves = [f(k * angle) for k in range(1, SEASONAL_HARMONICS + 1) for f in (np.sin, np.cos)]
    design = np.column_stack([np.ones_like(angle), *waves])
    cycle, *_ = np.linalg.lstsq(design, values, rcond=None)
    return dict(zip(series, (values - design @ cycle).tolist(), strict=True))


def _stage(a: SeriesKey, b: SeriesKey) -> Literal[1, 2, 3] | None:
    if a.site == b.site:
        structural = frozenset({a.parameter, b.parameter}) in STRUCTURAL_PAIRS
        return None if structural else 1
    if LAKE in (a.site, b.site):
        return 3
    return 2 if a.parameter == b.parameter else None


def _lag1(values: np.ndarray) -> float:
    centred = values - values.mean()
    return float((centred[:-1] * centred[1:]).sum() / (centred**2).sum())


def effective_sample_size(x: np.ndarray, y: np.ndarray) -> float:
    """Independent pairs carried by two autocorrelated series (Bretherton et al. 1999, lag 1)."""
    product = _lag1(x) * _lag1(y)
    if product <= 0:
        return float(len(x))
    return max(3.0, len(x) * (1 - product) / (1 + product))


def _p_value(r: float, n_effective: float) -> float:
    """Two-sided t test of zero correlation."""
    dof = n_effective - 2
    if abs(r) >= 1:
        return 0.0
    return float(2 * stats.t.sf(abs(r) * sqrt(dof / (1 - r * r)), dof))


def benjamini_hochberg(p_values: Iterable[float]) -> list[float]:
    """q-values: the smallest false-discovery rate at which each test would be accepted."""
    p = np.fromiter(p_values, dtype=float)
    return stats.false_discovery_control(p, method="bh").tolist() if p.size else []


def compute_fdr_correlation_matrix(
    dataset: RemediatedDataset,
    *,
    alpha: float = ALPHA,
    min_pairs: int = MIN_PAIRS,
    deseasonalize: bool = False,
) -> FdrCorrelationMatrix:
    """Pearson and Spearman correlations of same-day values, with q-values and a heatmap."""
    series = collect_series(dataset)
    if deseasonalize:
        series = {key: _without_season(values) for key, values in series.items()}

    tested: list[dict[str, Any]] = []
    skipped = 0
    for a, b in combinations(series, 2):
        stage = _stage(a, b)
        if stage is None:
            continue
        days = sorted(series[a].keys() & series[b].keys())
        x = np.array([series[a][day] for day in days])
        y = np.array([series[b][day] for day in days])
        if len(days) < min_pairs or np.ptp(x) == 0 or np.ptp(y) == 0:
            skipped += 1
            continue
        rank_x, rank_y = stats.rankdata(x), stats.rankdata(y)
        r = float(np.corrcoef(x, y)[0, 1])
        rho = float(np.corrcoef(rank_x, rank_y)[0, 1])
        n_effective = effective_sample_size(x, y)
        tested.append(
            {
                "stage": stage,
                "site_a": a.site,
                "parameter_a": a.parameter,
                "site_b": b.site,
                "parameter_b": b.parameter,
                "n": len(days),
                "n_effective": n_effective,
                "first_date": days[0],
                "last_date": days[-1],
                "pearson_r": r,
                "pearson_p": _p_value(r, n_effective),
                "spearman_rho": rho,
                "spearman_p": _p_value(rho, effective_sample_size(rank_x, rank_y)),
            }
        )
    for method in ("pearson", "spearman"):
        q_values = benjamini_hochberg(pair[f"{method}_p"] for pair in tested)
        for pair, q in zip(tested, q_values, strict=True):
            pair[f"{method}_q"] = q
            pair[f"{method}_significant"] = q < alpha
    pairs = [CorrelationPair(**pair) for pair in tested]
    return FdrCorrelationMatrix(
        alpha=alpha,
        deseasonalized=deseasonalize,
        pairs_tested=len(pairs),
        pairs_skipped=skipped,
        pearson_significant=sum(p.pearson_significant for p in pairs),
        spearman_significant=sum(p.spearman_significant for p in pairs),
        pairs=pairs,
        heatmap=_heatmap(pairs),
    )


def _heatmap(pairs: list[CorrelationPair]) -> dict[str, Any]:
    """Symmetric matrices over the tested series. ``null`` marks a pair that was not tested."""
    keys = sorted(
        {SeriesKey(p.site_a, p.parameter_a) for p in pairs}
        | {SeriesKey(p.site_b, p.parameter_b) for p in pairs}
    )
    index = {key: i for i, key in enumerate(keys)}

    def matrix(value: Callable[[CorrelationPair], Any]) -> list[list[Any]]:
        cells: list[list[Any]] = [[None] * len(keys) for _ in keys]
        for p in pairs:
            i = index[SeriesKey(p.site_a, p.parameter_a)]
            j = index[SeriesKey(p.site_b, p.parameter_b)]
            cells[i][j] = cells[j][i] = value(p)
        return cells

    return {
        "labels": [key.label for key in keys],
        "series": [{"site": key.site, "parameter": key.parameter} for key in keys],
        "stage": matrix(lambda p: p.stage),
        "n": matrix(lambda p: p.n),
        "pearson_r": matrix(lambda p: round(p.pearson_r, 4)),
        "pearson_q": matrix(lambda p: p.pearson_q),
        "pearson_significant": matrix(lambda p: p.pearson_significant),
        "spearman_rho": matrix(lambda p: round(p.spearman_rho, 4)),
        "spearman_q": matrix(lambda p: p.spearman_q),
        "spearman_significant": matrix(lambda p: p.spearman_significant),
    }
