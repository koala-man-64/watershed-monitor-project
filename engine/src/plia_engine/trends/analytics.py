"""Annual averages, moving averages, attainment and long-term trends.

Everything returned here is JSON-ready. A year without monitoring is ``None``, never 0, and a value
the workbook modelled is never mixed in with measured ones.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta
from math import fsum, isclose
from statistics import fmean, stdev
from typing import Any

from scipy.stats import kendalltau, theilslopes

from ..contracts import AnnualAverageRecord, RemediatedDataset
from .series import SAMPLING_SITE, Observation, lake_series, stream_tp_series

ATTAINMENT_LIMIT_UG_L = 8.0

#: Differences below this come from rounding in the workbook's typed annual values.
ANNUAL_MEAN_TOLERANCE_UG_L = 0.05

#: A year with one or two samples describes a season, not a year.
MIN_SAMPLES_PER_YEAR = 4
#: Below this many years a Mann-Kendall test has too little power to call "no trend" a finding.
MIN_TREND_YEARS = 8
TREND_ALPHA = 0.05


# --- Attainment --------------------------------------------------------------------------------


def interpolated_attainment(
    observations: Sequence[Observation],
    start: date,
    end: date,
    limit: float = ATTAINMENT_LIMIT_UG_L,
) -> dict[str, Any] | None:
    """Share of days in ``start..end`` at or below ``limit``, interpolating linearly between samples.

    ``observations`` are sorted by day, one per day. This is the Annual Averages "% Attain"
    convention: a day counts against attainment only when its interpolated value is above the limit.
    Days outside the sampled period are not counted, because there is nothing to interpolate
    towards; the workbook instead holds the last result flat to 31 December.
    """
    if not observations:
        return None
    start, end = max(start, observations[0].day), min(end, observations[-1].day)
    if start > end:
        return None
    n_days = (end - start).days + 1
    attaining = index = 0
    for offset in range(n_days):
        day = start + timedelta(days=offset)
        while index + 1 < len(observations) and observations[index + 1].day <= day:
            index += 1
        left = observations[index]
        value = left.value
        if day > left.day:
            right = observations[index + 1]
            fraction = (day - left.day).days / (right.day - left.day).days
            value += (right.value - left.value) * fraction
        attaining += value <= limit
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "window_days": n_days,
        "days_attaining": attaining,
        "days_exceeding": n_days - attaining,
        "pct_days_attaining": 100 * attaining / n_days,
        "limit_ug_l": limit,
        "n_samples": sum(start <= o.day <= end for o in observations),
    }


# --- Annual averages ---------------------------------------------------------------------------


def compute_annual_averages(dataset: RemediatedDataset) -> list[dict[str, Any]]:
    """The Annual Averages table, one row per year, with its known distortions taken out.

    * ``stream_tp_by_site`` holds measured annual means only. ``None`` means not monitored. Where
      the workbook fills such a year with an average of other years, that figure moves to
      ``stream_tp_modeled_fill`` and a flag states how far it is from the measured mean.
    * ``attainment`` is worked out from the lake samples over the days they cover. The workbook's own
      figure stays in ``pct_attainment``; it divides by 365 even while the year is running.
    * ``usgs_flow_cfs`` is recomputed from the daily record, so cells for days that do not exist
      (day 366 of 2025 holds a 0) no longer dilute it.
    * ``rain_in`` is the workbook's yearly total. Where it has none yet, it is the sum of the daily
      record so far, and ``rain_days`` says how many days that is.
    * ``partial_year`` marks the year the latest lake sample falls in: its totals are still growing.
    * ``stream_sample_means`` recomputes each mean from Stream Chemistry. Where it disagrees with
      the workbook's typed value the row is flagged, not overwritten: which of the two is right is
      a question for the analyst.
    """
    samples = {site: _by_year(points) for site, points in stream_tp_series(dataset).items()}
    daily_flow, daily_rain = defaultdict(list), defaultdict(list)
    for r in dataset.extract.flow_rain:
        if r.usgs_flow_cfs:  # the Platte River never stops, so a 0 is an empty slot
            daily_flow[r.record_date.year].append(r.usgs_flow_cfs)
        if r.rain_avg_in is not None:
            daily_rain[r.record_date.year].append(r.rain_avg_in)
    records = sorted(dataset.extract.annual_averages, key=lambda r: r.year)
    site_means = _measured_site_means(records)
    lake = lake_series(dataset, "vol_wt_tp")
    return [
        _annual_row(
            r, samples, daily_flow.get(r.year, []), daily_rain.get(r.year, []), site_means, lake
        )
        for r in records
    ]


def _annual_row(
    record: AnnualAverageRecord,
    samples: Mapping[str, Mapping[int, list[float]]],
    flows: list[float],
    rain: list[float],
    site_means: Mapping[str, float],
    lake: Sequence[Observation],
) -> dict[str, Any]:
    flags: list[dict[str, Any]] = []
    measured: dict[str, float | None] = {}
    fills: dict[str, float] = {}
    sample_means: dict[str, dict[str, Any]] = {}
    for site, value in record.stream_tp_by_site.items():
        by_year = samples.get(SAMPLING_SITE.get(site, site), {})
        taken = by_year.get(record.year, [])
        if taken:
            sample_means[site] = {"mean": fmean(taken), "n_samples": len(taken)}
        is_fill = _is_fill(record, site)
        measured[site] = None if is_fill else value
        if value is None:
            flags.append({"kind": "not_monitored", "site": site, "n_samples": len(taken)})
        elif is_fill:
            fills[site] = value
            flags.append(_fill_flag(record.year, site, value, by_year, site_means.get(site)))
        elif taken and abs(value - fmean(taken)) > ANNUAL_MEAN_TOLERANCE_UG_L:
            flags.append(
                {
                    "kind": "workbook_mean_differs_from_samples",
                    "site": site,
                    "workbook_mean": value,
                    "sample_mean": fmean(taken),
                    "n_samples": len(taken),
                }
            )

    flow, workbook_flow = fmean(flows) if flows else None, record.usgs_flow_cfs
    if flow and workbook_flow and not isclose(flow, workbook_flow, rel_tol=1e-6):
        flags.append(
            {
                "kind": "usgs_flow_corrected",
                "workbook_mean_cfs": workbook_flow,
                "corrected_mean_cfs": flow,
                "n_days": len(flows),
            }
        )
    first_day, last_day = date(record.year, 1, 1), date(record.year, 12, 31)
    return {
        "year": record.year,
        "partial_year": bool(lake) and first_day <= lake[-1].day < last_day,
        "lake_tp": record.lake_tp,
        "pct_attainment": record.pct_attainment,
        "attainment": interpolated_attainment(lake, first_day, last_day),
        "sediment_release": record.sediment_release,
        "lake_loss_rate": record.lake_loss_rate,
        "stream_tp_by_site": measured,
        "stream_tp_modeled_fill": fills,
        "stream_sample_means": sample_means,
        "hatchery_metrics": dict(record.hatchery_metrics),
        "usgs_flow_cfs": workbook_flow if flow is None else flow,
        "usgs_flow_days": len(flows),
        "usgs_flow_complete": len(flows) == 365 + calendar.isleap(record.year),
        "rain_in": fsum(rain) if record.rain_in is None and rain else record.rain_in,
        "rain_days": len(rain),
        "total_load_kg": record.total_load_kg,
        "subbasin_loads": dict(record.subbasin_loads),
        "flags": flags,
        "source_ref": record.source_ref,
    }


def _is_fill(record: AnnualAverageRecord, site: str) -> bool:
    return f"stream_tp_by_site.{site}" in record.modeled_fill_fields


def _measured_site_means(records: Iterable[AnnualAverageRecord]) -> dict[str, float]:
    values = defaultdict(list)
    for record in records:
        for site, value in record.stream_tp_by_site.items():
            if value is not None and not _is_fill(record, site):
                values[site].append(value)
    return {site: fmean(annual) for site, annual in values.items()}


def _fill_flag(
    year: int, site: str, fill: float, by_year: Mapping[int, list[float]], measured: float | None
) -> dict[str, Any]:
    first_year = min(by_year, default=None)
    pre_monitoring = first_year is not None and year < first_year
    return {
        "kind": "modeled_pre_monitoring" if pre_monitoring else "modeled_gap_fill",
        "site": site,
        "workbook_fill": fill,
        "measured_annual_mean": measured,
        "bias_ug_l": None if measured is None else fill - measured,
        "first_monitored_year": first_year,
    }


_SUMMARY_COLUMNS = (
    "lake_tp",
    "pct_attainment",
    "sediment_release",
    "lake_loss_rate",
    "usgs_flow_cfs",
    "rain_in",
)
_GROWS_ALL_YEAR = {"usgs_flow_cfs", "rain_in"}


def summarize_annual_averages(dataset: RemediatedDataset) -> dict[str, dict[str, Any]]:
    """Min, max, mean and SD per column over measured years only.

    Flow and rain leave the running year out: a year without its winter is not a dry year.
    ``sediment_release`` also carries the workbook's own average, cell E43: a typed 204.6 that does
    not follow the annual column it claims to summarize.
    """
    rows = compute_annual_averages(dataset)
    columns = {
        name: [r[name] for r in rows if not (r["partial_year"] and name in _GROWS_ALL_YEAR)]
        for name in _SUMMARY_COLUMNS
    }
    for site in rows[0]["stream_tp_by_site"] if rows else ():
        columns[f"stream_tp_by_site.{site}"] = [row["stream_tp_by_site"].get(site) for row in rows]
    summary: dict[str, dict[str, Any]] = {}
    for name, column in columns.items():
        values = [v for v in column if v is not None]
        summary[name] = {
            "n_years": len(values),
            "mean": fmean(values) if values else None,
            "sd": _sd(values),
            "min": min(values, default=None),
            "max": max(values, default=None),
        }
    cell = dataset.extract.annual_summary_cells.get("E43")
    summary["sediment_release"]["workbook_mean"] = (
        cell.get("value") if isinstance(cell, Mapping) else cell
    )
    return summary


# --- Moving average ----------------------------------------------------------------------------

SeriesInput = Mapping[int | date, float | None] | Iterable[tuple[int | date, float | None]]


def compute_moving_averages(series: SeriesInput, window_years: int = 3) -> list[dict[str, Any]]:
    """Trailing ``window_years`` moving average with 1 and 2 SD bands, one row per calendar year.

    ``series`` is keyed by year (annual values) or by date (samples, pooled across the window the
    way the Moving Average sheet pools them). The average is ``None`` until every year in the window
    has data, so a gap shows as a gap instead of as a shorter average. The bands also need at least
    two values.
    """
    if window_years < 1:
        raise ValueError(f"window_years must be at least 1, got {window_years}")
    by_year: dict[int, list[float]] = defaultdict(list)
    for key, value in series.items() if isinstance(series, Mapping) else series:
        year = key.year if isinstance(key, date) else int(key)
        by_year[year] += [] if value is None else [float(value)]
    if not by_year:
        return []
    rows = []
    for year in range(min(by_year), max(by_year) + 1):
        window = [by_year.get(y, []) for y in range(year - window_years + 1, year + 1)]
        pooled = [value for values in window for value in values]
        mean = fmean(pooled) if all(window) else None
        sd = None if mean is None else _sd(pooled)
        bands = {
            f"{side}_{k}sd": None if sd is None else mean + sign * k * sd
            for k in (1, 2)
            for side, sign in (("lower", -1), ("upper", 1))
        }
        rows.append(
            {
                "year": year,
                "value": fmean(window[-1]) if window[-1] else None,
                "moving_average": mean,
                "sd": sd,
                **bands,
                "n_values": len(pooled),
                "years_with_data": sum(bool(values) for values in window),
                "window_years": window_years,
            }
        )
    return rows


# --- Long-term trends --------------------------------------------------------------------------


def compute_long_term_trends(dataset: RemediatedDataset) -> list[dict[str, Any]]:
    """Theil-Sen slope and Mann-Kendall test on annual means, for the lake and every stream site.

    Annual means come from the samples, not from the Annual Averages table, whose filled years would
    invent a flat trend. Years with fewer than ``MIN_SAMPLES_PER_YEAR`` samples and results
    quarantined under DEF-06 are left out. The p-value assumes independent years.
    """
    series = [
        ("Platte Lake", "vol_wt_tp", lake_series(dataset, "vol_wt_tp")),
        ("Platte Lake", "secchi_ft", lake_series(dataset, "secchi_ft")),
        *((site, "tp", points) for site, points in stream_tp_series(dataset).items()),
    ]
    return [_trend(site, parameter, points) for site, parameter, points in series if points]


def _trend(site: str, parameter: str, points: list[Observation]) -> dict[str, Any]:
    by_year = _by_year(p for p in points if not p.quarantined)
    annual = {y: fmean(v) for y, v in by_year.items() if len(v) >= MIN_SAMPLES_PER_YEAR}
    years, values = list(annual), list(annual.values())
    row: dict[str, Any] = {
        "site": site,
        "parameter": parameter,
        "unit": "ft" if parameter == "secchi_ft" else "ug/L",
        "record_start": points[0].day.isoformat(),
        "record_end": points[-1].day.isoformat(),
        "n_samples": len(points),
        "first_year": min(years, default=None),
        "last_year": max(years, default=None),
        "n_years": len(years),
        "excluded_years": [y for y in by_year if y not in annual],
        "theil_sen_slope_per_year": None,
        "slope_ci95_low": None,
        "slope_ci95_high": None,
        "theil_sen_intercept": None,
        "mann_kendall_tau": None,
        "p_value": None,
        "trend": "insufficient_record",
        "improving": None,
    }
    if len(years) < MIN_TREND_YEARS:
        return row
    slope = theilslopes(values, years, alpha=0.95)
    tau, p_value = (float(x) for x in kendalltau(years, values))
    if tau != tau:  # NaN: every year is identical, which is the absence of a trend
        tau, p_value = 0.0, 1.0
    significant, rising = p_value < TREND_ALPHA, tau > 0
    direction = "increasing" if rising else "decreasing"
    return row | {
        "theil_sen_slope_per_year": float(slope.slope),
        "slope_ci95_low": float(slope.low_slope),
        "slope_ci95_high": float(slope.high_slope),
        "theil_sen_intercept": float(slope.intercept),
        "mann_kendall_tau": tau,
        "p_value": p_value,
        "trend": direction if significant else "no_significant_trend",
        # Deeper Secchi readings mean clearer water; more phosphorus is worse.
        "improving": (rising == (parameter == "secchi_ft")) if significant else None,
    }


def _by_year(points: Iterable[Observation]) -> dict[int, list[float]]:
    years: dict[int, list[float]] = defaultdict(list)
    for point in points:
        years[point.day.year].append(point.value)
    return dict(sorted(years.items()))


def _sd(values: Sequence[float]) -> float | None:
    return stdev(values) if len(values) > 1 else None
