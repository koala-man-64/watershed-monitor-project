"""Tributary flow from the USGS gauge: Canale's straight lines, and a version that cannot go negative.

Trib Flow Corr fits ``site = slope * usgs + intercept`` to paired readings. With a negative intercept
the line runs below zero at low winter flow (M 665 below 111.55 cfs, Collison below 104.58 cfs).

The constrained rating keeps the line above a break flow ``q0`` and continues below it as

    ``site = y0 * (usgs / q0) ** b``,  ``y0 = slope * q0 + intercept``,  ``b = slope * q0 / y0``

That choice of ``b`` makes the curve meet the line with equal value and slope, so it has no step or
kink, falls smoothly to 0 at 0, and adds a single parameter: the break.
"""

from __future__ import annotations

from collections.abc import Mapping
from math import fsum
from typing import Any

from ..contracts import RemediatedDataset, TribRegressionRecord


def build_tributary_ratings(dataset: RemediatedDataset) -> list[dict[str, Any]]:
    """Both ratings for all stations of Trib Flow Corr, in sheet order.

    Where the line reaches zero inside the river's recorded flow range, the break is the measured
    flow that gives the smallest squared error over the station's own points. Elsewhere the line is
    sound over the measured range, so it is kept there and the curve only takes over below it.
    Slots without measurements are returned with ``status = "no_measurements"``.
    """
    flows = [r.usgs_flow_cfs for r in dataset.extract.flow_rain if r.usgs_flow_cfs]
    return [_rating(record, flows) for record in dataset.extract.trib_regressions]


def predict_ols(rating: Mapping[str, Any], q_usgs: float) -> float:
    """Canale's line as the workbook evaluates it. Can be negative."""
    _require_rated(rating)
    return rating["slope"] * q_usgs + rating["intercept"]


def predict_constrained(rating: Mapping[str, Any], q_usgs: float) -> float:
    """Tributary flow (cfs) at a USGS flow of ``q_usgs`` cfs; never negative."""
    _require_rated(rating)
    if not q_usgs >= 0:  # also rejects NaN
        raise ValueError(f"q_usgs must be 0 or more, got {q_usgs}")
    return _constrained_flow(rating["constrained"], q_usgs)


def _require_rated(rating: Mapping[str, Any]) -> None:
    if rating["status"] != "rated":
        raise ValueError(f"{rating['site']} has no rating: {rating['status']}")


def _constrained_flow(curve: Mapping[str, Any], q: float) -> float:
    if curve["break_cfs"] is not None and q < curve["break_cfs"]:
        return curve["flow_at_break_cfs"] * (q / curve["break_cfs"]) ** curve["exponent"]
    return curve["slope"] * q + curve["intercept"]


def _rating(record: TribRegressionRecord, flows: list[float]) -> dict[str, Any]:
    slope, intercept = record.slope, record.intercept
    points = [(p["usgs_cfs"], p["site_cfs"]) for p in getattr(record, "points", [])]
    rating: dict[str, Any] = {
        "site": record.site,
        "status": "rated",
        "slope": slope,
        "intercept": intercept,
        "r_squared": record.r_squared,
        "zero_crossing_cfs": None,
        "n_points": record.n_points,
        "x_min_cfs": min((x for x, _ in points), default=record.x_min_cfs),
        "x_max_cfs": max((x for x, _ in points), default=None),
        "usgs_days_on_record": len(flows),
        "usgs_days_line_is_negative": None,
        "constrained": None,
        "sse_line": None,
        "sse_constrained": None,
        "source_ref": record.source_ref,
    }
    if slope is None or intercept is None or not points:
        return rating | {"status": "no_measurements"}
    if slope <= 0:  # a tributary that falls as the river rises is a data problem, not a rating
        return rating | {"status": "not_a_rising_line"}

    zero_crossing = -intercept / slope if intercept < 0 else None
    curve = {
        "form": "line",
        "slope": slope,
        "intercept": intercept,
        "break_cfs": None,
        "flow_at_break_cfs": None,
        "exponent": None,
    }
    if zero_crossing is not None:
        measured = sorted({x for x, _ in points if x > zero_crossing})
        if not measured:
            return rating | {"status": "line_never_positive"}
        lowest = min([*flows, *(x for x, _ in points)])
        candidates = [_bend(slope, intercept, x) for x in measured]
        curve = (
            min(candidates, key=lambda c: _squared_error(c, points))
            if zero_crossing >= lowest
            else candidates[0]
        )
    return rating | {
        "zero_crossing_cfs": zero_crossing,
        "usgs_days_line_is_negative": sum(slope * q + intercept < 0 for q in flows),
        "constrained": curve,
        "sse_line": fsum((slope * x + intercept - y) ** 2 for x, y in points),
        "sse_constrained": _squared_error(curve, points),
    }


def _bend(slope: float, intercept: float, break_cfs: float) -> dict[str, Any]:
    flow_at_break = slope * break_cfs + intercept
    return {
        "form": "line_above_break_power_below",
        "slope": slope,
        "intercept": intercept,
        "break_cfs": break_cfs,
        "flow_at_break_cfs": flow_at_break,
        "exponent": slope * break_cfs / flow_at_break,
    }


def _squared_error(curve: Mapping[str, Any], points: list[tuple[float, float]]) -> float:
    return fsum((_constrained_flow(curve, x) - y) ** 2 for x, y in points)
