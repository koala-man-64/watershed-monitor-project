"""SOP section 4.9 parcel screening: phosphorus effect of a land-use change on Big Platte Lake.

Runoff uses the lake model's own export rates (lb/acre/yr, lower watershed), septic phosphorus uses
its drainfield and soil-transport parameters, and the lake response uses its balance. A parcel
result is therefore consistent with the whole-lake model, and shares its limits: the rates are
basin averages, so a steep or eroding parcel can export far more.

The triage limits in ``TriageThresholds`` are engineering defaults. The SOP text was not available
when this was written, so they must be confirmed against section 4.9 before a rating is relied on.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy.optimize import brentq

from .lake_tp import (
    AUDITED_PROJECTION_START,
    LAST_YEAR,
    SOURCE_LOADS,
    TP_STANDARD_UG_L,
    LakeTpParameters,
    SepticParameters,
    breakthrough_fraction,
)

KG_PER_LB = 0.45359237
M_PER_FT = 0.3048

Rating = Literal["green", "amber", "red"]

# Impervious cover already implied by each land-use class (midpoints of the NLCD classes).
CLASS_IMPERVIOUS_PCT: dict[str, float] = {
    "woods": 0, "wetland": 0, "open_land": 0, "hay_pasture": 0, "cropland": 0, "barren": 0,
    "open_space": 10, "low_density": 35, "medium_density": 65, "high_density": 90,
}  # fmt: skip
_ALIASES = {
    "forest": "woods",
    "wooded": "woods",
    "wooded_areas": "woods",
    "wetlands": "wetland",
    "grassland": "open_land",
    "hay": "hay_pasture",
    "pasture": "hay_pasture",
    "crop": "cropland",
    "row_crop": "cropland",
    "low_density_residential": "low_density",
    "medium_density_residential": "medium_density",
    "high_density_residential": "high_density",
    "commercial": "high_density",
    "developed_open_space": "open_space",
}

# Vegetated buffers: the median phosphorus removal in Zhang et al. (2010), J. Environ. Qual.
# 39:76-84, credited in full only at 30 m and in proportion below that.
MAX_BUFFER_REMOVAL = 0.719
FULL_BUFFER_M = 30.0

ARRIVAL_YEARS = tuple(range(0, 201, 10))


class TriageThresholds(BaseModel):
    """Unconfirmed defaults; see the module docstring."""

    model_config = ConfigDict(frozen=True)

    amber_export_lb: float = 0.5
    red_export_lb: float = 5.0
    amber_septic_arrival_yr: float = 100.0  # half of the drainfield load arrives within this time
    red_septic_arrival_yr: float = 50.0
    min_buffer_ft: float = 35.0
    riparian_distance_ft: float = 500.0
    de_minimis_lb: float = 0.05  # increases below this do not count against a lake over its limit
    confirmed_against_sop: bool = False


class ArrivalPoint(BaseModel):
    years_after_start: int
    fraction_arriving: float
    lake_load_lb_yr: float


class ParcelImpact(BaseModel):
    """Loads are changes in annual phosphorus export to the lake, long-term unless noted."""

    runoff_delta_lb_yr: float
    septic_load_lb_yr: float
    export_delta_lb_yr: float
    export_delta_kg_yr: float
    export_delta_2070_lb_yr: float
    delta_lake_tp_ug_l: float
    delta_lake_tp_2070_ug_l: float
    baseline_lake_tp_ug_l: float
    projected_lake_tp_ug_l: float
    buffer_removal_fraction: float
    septic_retardation: float
    septic_arrival_curve: list[ArrivalPoint]
    septic_half_arrival_yr: float | None
    rating: Rating
    reasons: list[str]
    rationale: str
    thresholds: TriageThresholds


def _land_use(name: str) -> str:
    key = name.strip().lower().replace("-", "_").replace("/", "_").replace(" ", "_")
    key = _ALIASES.get(key, key)
    if key not in CLASS_IMPERVIOUS_PCT:
        known = ", ".join(sorted(CLASS_IMPERVIOUS_PCT))
        raise ValueError(f"unknown land use {name!r}; use one of: {known}")
    return key


def _runoff_coefficient(impervious_pct: float) -> float:
    """Schueler's Simple Method: share of rain that runs off."""
    return 0.05 + 0.9 * impervious_pct / 100


def _half_arrival_years(septic: SepticParameters, distance_m: float) -> float:
    """Years until half of a steady drainfield discharge reaches the water."""
    travel = distance_m * septic.retardation / septic.pore_velocity_m_yr
    if travel == 0:
        return 0.0

    def shortfall(years: float) -> float:
        return float(breakthrough_fraction(years, septic, distance_m)) - 0.5

    return float(brentq(shortfall, travel * 1e-3, travel * 2))


def estimate_parcel_impact(
    acres: float,
    land_use_from: str,
    land_use_to: str,
    impervious_pct: float,
    distance_to_water_ft: float,
    septic_units: float,
    shoreline_buffer_ft: float,
    baseline_lake_tp_ug_l: float = 8.52,
    *,
    params: LakeTpParameters | None = None,
    thresholds: TriageThresholds | None = None,
) -> ParcelImpact:
    """Screen one parcel. ``impervious_pct`` describes the parcel after the change.

    The buffer reduces only *added* runoff phosphorus, so a parcel that does not change scores 0.
    ``septic_units`` are new drainfields; the rating uses their full long-term load, because soil
    delays that load but does not remove it.
    """
    for name, value in (
        ("acres", acres),
        ("distance_to_water_ft", distance_to_water_ft),
        ("septic_units", septic_units),
        ("shoreline_buffer_ft", shoreline_buffer_ft),
        ("baseline_lake_tp_ug_l", baseline_lake_tp_ug_l),
    ):
        if not value >= 0:
            raise ValueError(f"{name} must be 0 or more, got {value}")
    if not 0 <= impervious_pct <= 100:
        raise ValueError(f"impervious_pct must be between 0 and 100, got {impervious_pct}")
    p, limits = params or LakeTpParameters(), thresholds or TriageThresholds()
    before, after = _land_use(land_use_from), _land_use(land_use_to)

    adjustment = p.lower_nonpoint_adjustment()
    runoff_ratio = _runoff_coefficient(impervious_pct) / _runoff_coefficient(
        CLASS_IMPERVIOUS_PCT[after]
    )
    if before == after and impervious_pct <= CLASS_IMPERVIOUS_PCT[after]:
        runoff_ratio = 1.0  # same class and no more paving than the class implies: no change
    export_before = acres * SOURCE_LOADS[before].unit_load("lower") * adjustment
    export_after = acres * SOURCE_LOADS[after].unit_load("lower") * adjustment * runoff_ratio
    buffer_m = shoreline_buffer_ft * M_PER_FT
    removal = MAX_BUFFER_REMOVAL * min(1.0, buffer_m / FULL_BUFFER_M)
    runoff_delta = export_after - export_before
    if runoff_delta > 0:
        runoff_delta *= 1 - removal

    distance_m = distance_to_water_ft * M_PER_FT
    septic_load = septic_units * p.septic.load_per_house_lb
    fractions = breakthrough_fraction(np.array(ARRIVAL_YEARS), p.septic, distance_m)
    by_2070 = float(
        breakthrough_fraction(LAST_YEAR - AUDITED_PROJECTION_START, p.septic, distance_m)
    )
    half_arrival = _half_arrival_years(p.septic, distance_m) if septic_units else None

    export_delta = runoff_delta + septic_load
    export_2070 = runoff_delta + septic_load * by_2070
    delta_tp = export_delta * p.tp_per_lb()
    projected = baseline_lake_tp_ug_l + delta_tp

    red, amber = [], []
    if export_delta >= limits.red_export_lb:
        red.append(
            f"it would add {export_delta:.1f} lb of phosphorus a year, at or above the "
            f"{limits.red_export_lb:g} lb red limit"
        )
    elif export_delta >= limits.amber_export_lb:
        amber.append(
            f"it would add {export_delta:.1f} lb of phosphorus a year, at or above the "
            f"{limits.amber_export_lb:g} lb amber limit"
        )
    if half_arrival is not None and half_arrival <= limits.amber_septic_arrival_yr:
        fast = half_arrival <= limits.red_septic_arrival_yr
        (red if fast else amber).append(
            f"the drainfield is {distance_to_water_ft:g} ft from water, so half of its phosphorus "
            f"arrives within about {half_arrival:.0f} years"
        )
    riparian = distance_to_water_ft <= limits.riparian_distance_ft
    if export_delta > 0 and riparian and shoreline_buffer_ft < limits.min_buffer_ft:
        amber.append(
            f"the {shoreline_buffer_ft:g} ft shoreline buffer is narrower than "
            f"{limits.min_buffer_ft:g} ft"
        )
    if projected > TP_STANDARD_UG_L and export_delta > limits.de_minimis_lb:
        amber.append(
            f"the lake averages {baseline_lake_tp_ug_l:g} ug/L and would be above its "
            f"{TP_STANDARD_UG_L:g} ug/L goal, so any added phosphorus needs review"
        )
    rating: Rating = "red" if red else "amber" if amber else "green"
    reasons = red + amber or ["no screening limit is reached"]
    action = {
        "red": "Red: do not approve without a full engineering review and an offset plan.",
        "amber": "Amber: review by the technical committee before approval.",
        "green": "Green: no further phosphorus review is needed.",
    }[rating]
    lake_effect = f"Long-term effect on the lake: {delta_tp:+.4f} ug/L."
    rationale = f"{action} Reason: {'; '.join(reasons)}. {lake_effect}"
    if not limits.confirmed_against_sop:
        rationale += " Limits are defaults not yet confirmed against SOP section 4.9."

    return ParcelImpact(
        runoff_delta_lb_yr=runoff_delta,
        septic_load_lb_yr=septic_load,
        export_delta_lb_yr=export_delta,
        export_delta_kg_yr=export_delta * KG_PER_LB,
        export_delta_2070_lb_yr=export_2070,
        delta_lake_tp_ug_l=delta_tp,
        delta_lake_tp_2070_ug_l=export_2070 * p.tp_per_lb(),
        baseline_lake_tp_ug_l=baseline_lake_tp_ug_l,
        projected_lake_tp_ug_l=projected,
        buffer_removal_fraction=removal,
        septic_retardation=p.septic.retardation,
        septic_arrival_curve=[
            ArrivalPoint(
                years_after_start=year,
                fraction_arriving=float(fraction),
                lake_load_lb_yr=septic_load * float(fraction),
            )
            for year, fraction in zip(ARRIVAL_YEARS, fractions, strict=True)
        ],
        septic_half_arrival_yr=half_arrival,
        rating=rating,
        reasons=reasons,
        rationale=rationale,
        thresholds=limits,
    )
