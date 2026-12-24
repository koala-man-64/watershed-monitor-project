"""Audit pack for land-applied septage near Big Platte Lake (Michigan NREPA Part 117).

Four pieces:

* ``Part117Site`` and ``audit_site`` hold one application site and check it against the statute;
* ``evaluate_buffer_zones`` measures the isolation distances from map features;
* ``build_foia_checklist`` lists the records to request for Benzie, Grand Traverse and Leelanau;
* ``run_septic_recalibration_sensitivity`` shows what a given septage load would do to the lake model.

Rules come from MCL 324.11701-11711 as published in December 2026. Administrative rules and local
ordinances are not covered. A check is ``unknown`` until a record settles it: a missing record or an
unmapped feature is never reported as a pass.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from math import cos, hypot, radians
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from ..models.lake_tp import (
    AUDITED_PROJECTION_START,
    FIRST_LAKE_YEAR,
    LAST_YEAR,
    TP_STANDARD_UG_L,
    LakeTpParameters,
    LakeTpScenario,
    fit_loss_rate,
    run_lake_tp_model,
)

County = Literal["Benzie", "Grand Traverse", "Leelanau"]
ApplicationMethod = Literal["surface", "injection"]
Status = Literal["pass", "fail", "unknown"]
FeatureKind = Literal[
    "type_i_public_well",
    "type_iia_public_well",
    "type_iib_public_well",
    "type_iii_public_well",
    "private_drinking_well",
    "other_water_well",
    "home_or_commercial_building",
    "surface_water",
    "road_or_property_line",
]
Geometry = Mapping[str, Any]  # GeoJSON geometry, coordinates as (longitude, latitude)

COUNTIES: tuple[County, ...] = ("Benzie", "Grand Traverse", "Leelanau")


class IsolationRule(NamedTuple):
    surface_ft: float
    injection_ft: float
    citation: str


ISOLATION_RULES: dict[FeatureKind, IsolationRule] = {
    "type_i_public_well": IsolationRule(2000, 2000, "MCL 324.11710(c)(i)"),
    "type_iia_public_well": IsolationRule(2000, 2000, "MCL 324.11710(c)(ii)"),
    "type_iib_public_well": IsolationRule(800, 800, "MCL 324.11710(c)(iii)"),
    "type_iii_public_well": IsolationRule(800, 150, "MCL 324.11710(c)(iv)"),
    "private_drinking_well": IsolationRule(800, 150, "MCL 324.11710(c)(v)"),
    "other_water_well": IsolationRule(800, 150, "MCL 324.11710(c)(vi)"),
    "home_or_commercial_building": IsolationRule(800, 150, "MCL 324.11710(c)(vii)"),
    "surface_water": IsolationRule(500, 150, "MCL 324.11710(c)(viii)"),
    "road_or_property_line": IsolationRule(200, 150, "MCL 324.11710(c)(ix)"),
}
MAX_SLOPE_PCT: dict[ApplicationMethod, float] = {"surface": 6.0, "injection": 12.0}
MIN_WATER_TABLE_IN = 30.0
MAX_INCORPORATION_HOURS = 6.0
MAX_SOIL_TEST_AGE_DAYS = 366


# --- Site and load -----------------------------------------------------------------------------


class Part117Site(BaseModel):
    """A permitted land-application site. ``None`` means the record has not been obtained."""

    model_config = ConfigDict(extra="forbid")

    site_id: str
    county: County
    township: str | None = None
    servicer: str | None = None
    permit_number: str | None = None
    geometry: dict[str, Any] | None = Field(
        default=None, description="GeoJSON Point or Polygon of the area where septage is applied."
    )
    method: ApplicationMethod
    acres: float | None = Field(default=None, gt=0)
    gallons_per_year: float | None = Field(default=None, ge=0)
    slope_pct: float | None = Field(default=None, ge=0)
    water_table_depth_in: float | None = Field(
        default=None, ge=0, description="Depth below the applied septage, not below the surface."
    )
    soil_test_date: date | None = None
    soil_test_method: Literal["bray_p1", "mehlich_3"] | None = None
    soil_test_p_ppm: float | None = Field(default=None, ge=0)
    last_application_date: date | None = None
    applied_to_frozen_ground: bool | None = None
    incorporated_within_hours: float | None = Field(default=None, ge=0)
    pathogen_treated: bool | None = None
    source_refs: list[str] = Field(default_factory=list, description="FOIA documents used.")


class SeptageLoadingEstimate(BaseModel):
    """Phosphorus applied at a site, and the part that could reach the lake each year."""

    site_id: str
    gallons_per_year: float
    septage_tp_mg_l: float
    applied_p_lb_yr: float
    applied_p_lb_per_acre_yr: float | None
    crop_removal_lb_yr: float
    surplus_p_lb_yr: float
    delivery_fraction: float
    lake_load_lb_yr: float
    assumptions: list[str]


LB_PER_GALLON_MG_L = 8.345404e-6
# Average in EPA/625/R-94/002 (1994), Table 2-2. The reported range is 20 to 760 mg/L.
TYPICAL_SEPTAGE_TP_MG_L = 210.0


def estimate_septage_load(
    site: Part117Site,
    delivery_fraction: float,
    *,
    septage_tp_mg_l: float = TYPICAL_SEPTAGE_TP_MG_L,
    crop_removal_lb_per_acre: float = 0.0,
) -> SeptageLoadingEstimate:
    """Annual phosphorus from a site's reported volume.

    ``delivery_fraction`` has no default because nothing in the workbook or the statute supports
    one: it is the share of surplus phosphorus that leaves the field and reaches the lake.
    """
    if site.gallons_per_year is None:
        raise ValueError(f"{site.site_id}: the reported volume is needed to estimate a load")
    if not 0 <= delivery_fraction <= 1:
        raise ValueError(f"delivery_fraction must be between 0 and 1, got {delivery_fraction}")
    if septage_tp_mg_l < 0 or crop_removal_lb_per_acre < 0:
        raise ValueError("concentration and crop removal must be 0 or more")
    if crop_removal_lb_per_acre and site.acres is None:
        raise ValueError(f"{site.site_id}: crop removal needs the site's acreage")
    applied = site.gallons_per_year * septage_tp_mg_l * LB_PER_GALLON_MG_L
    removed = min(applied, crop_removal_lb_per_acre * (site.acres or 0))
    surplus = applied - removed
    return SeptageLoadingEstimate(
        site_id=site.site_id,
        gallons_per_year=site.gallons_per_year,
        septage_tp_mg_l=septage_tp_mg_l,
        applied_p_lb_yr=applied,
        applied_p_lb_per_acre_yr=applied / site.acres if site.acres else None,
        crop_removal_lb_yr=removed,
        surplus_p_lb_yr=surplus,
        delivery_fraction=delivery_fraction,
        lake_load_lb_yr=surplus * delivery_fraction,
        assumptions=[
            f"septage holds {septage_tp_mg_l:g} mg/L total phosphorus",
            f"crops remove {crop_removal_lb_per_acre:g} lb of phosphorus per acre each year",
            f"{delivery_fraction:.1%} of the surplus reaches the lake",
        ],
    )


# --- Buffer zones ------------------------------------------------------------------------------


class MapFeature(BaseModel):
    kind: FeatureKind
    name: str = ""
    geometry: dict[str, Any] = Field(description="GeoJSON geometry in longitude, latitude.")


class BufferCheck(BaseModel):
    kind: FeatureKind
    required_ft: float
    nearest_ft: float | None = None
    margin_ft: float | None = None
    nearest_name: str | None = None
    status: Status
    citation: str


Point = tuple[float, float]
FT_PER_M = 3.280839895


def _paths(geometry: Geometry) -> tuple[list[list[Point]], bool]:
    """Coordinate runs of a GeoJSON geometry, and whether they enclose an area."""
    kind, coordinates = geometry["type"], geometry["coordinates"]
    if kind == "Point":
        return [[tuple(coordinates[:2])]], False
    if kind == "MultiPoint":
        return [[tuple(c[:2])] for c in coordinates], False
    if kind == "LineString":
        runs, area = [coordinates], False
    elif kind == "MultiLineString":
        runs, area = coordinates, False
    elif kind == "Polygon":
        runs, area = coordinates, True
    elif kind == "MultiPolygon":
        runs, area = [ring for polygon in coordinates for ring in polygon], True
    else:
        raise ValueError(f"unsupported geometry type {kind!r}")
    return [[tuple(c[:2]) for c in run] for run in runs], area


def _ft_per_degree(latitude: float) -> tuple[float, float]:
    """Length of one degree of longitude and of latitude on the WGS 84 ellipsoid."""
    phi = radians(latitude)
    east = 111412.84 * cos(phi) - 93.5 * cos(3 * phi) + 0.118 * cos(5 * phi)
    north = 111132.92 - 559.82 * cos(2 * phi) + 1.175 * cos(4 * phi)
    return east * FT_PER_M, north * FT_PER_M


def _to_segment(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length
    t = min(1.0, max(0.0, t))
    return hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    return _cross(a, b, c) * _cross(a, b, d) < 0 and _cross(c, d, a) * _cross(c, d, b) < 0


def _inside(p: Point, runs: list[list[Point]]) -> bool:
    """Even-odd rule over every ring, so holes count as outside."""
    inside = False
    for run in runs:
        for a, b in zip(run, run[1:], strict=False):
            if (a[1] > p[1]) != (b[1] > p[1]):
                if p[0] < (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0]:
                    inside = not inside
    return inside


def distance_ft(first: Geometry, second: Geometry) -> float:
    """Shortest ground distance between two GeoJSON geometries; 0 if they touch or overlap.

    Uses a flat projection centred on ``first``, which is accurate to well under 1 % over the few
    thousand feet that matter here.
    """
    (runs_a, area_a), (runs_b, area_b) = _paths(first), _paths(second)
    lon0, lat0 = runs_a[0][0]
    east, north = _ft_per_degree(lat0)

    def project(runs: list[list[Point]]) -> list[list[Point]]:
        return [[((lon - lon0) * east, (lat - lat0) * north) for lon, lat in run] for run in runs]

    def segments(runs: list[list[Point]]) -> list[tuple[Point, Point]]:
        return [
            pair
            for run in runs
            for pair in (zip(run, run[1:], strict=False) if len(run) > 1 else [(run[0], run[0])])
        ]

    a, b = project(runs_a), project(runs_b)
    if area_a and any(_inside(run[0], a) for run in b):
        return 0.0
    if area_b and any(_inside(run[0], b) for run in a):
        return 0.0
    edges_a, edges_b = segments(a), segments(b)
    if any(_segments_cross(*x, *y) for x in edges_a for y in edges_b):
        return 0.0
    return min(
        min(_to_segment(p, *y) for x in edges_a for p in x for y in edges_b),
        min(_to_segment(p, *x) for y in edges_b for p in y for x in edges_a),
    )


def evaluate_buffer_zones(site: Part117Site, features: Iterable[MapFeature]) -> list[BufferCheck]:
    """Check all nine isolation distances. A kind with no mapped feature stays ``unknown``."""
    features = list(features)
    checks = []
    for kind, rule in ISOLATION_RULES.items():
        required = rule.surface_ft if site.method == "surface" else rule.injection_ft
        check = BufferCheck(
            kind=kind, required_ft=required, status="unknown", citation=rule.citation
        )
        nearby = [f for f in features if f.kind == kind]
        if site.geometry is not None and nearby:
            distance, _, nearest = min(
                (distance_ft(site.geometry, f.geometry), i, f) for i, f in enumerate(nearby)
            )
            check.nearest_ft = distance
            check.margin_ft = distance - required
            check.nearest_name = nearest.name or None
            check.status = "pass" if distance >= required else "fail"
        checks.append(check)
    return checks


# --- Site audit --------------------------------------------------------------------------------


class RuleCheck(BaseModel):
    rule: str
    status: Status
    detail: str
    citation: str


class Part117Audit(BaseModel):
    site_id: str
    county: County
    status: Status = Field(description="fail if any check fails, else unknown until all pass.")
    checks: list[RuleCheck]
    buffers: list[BufferCheck]
    records_needed: list[str] = Field(description="Rules that stay open for lack of a record.")


def audit_site(site: Part117Site, features: Iterable[MapFeature] = ()) -> Part117Audit:
    """Check one site against the operating rules and isolation distances of MCL 324.11709-11711."""
    checks = []

    def check(rule: str, passed: bool | None, detail: str, citation: str) -> None:
        status: Status = "unknown" if passed is None else "pass" if passed else "fail"
        checks.append(RuleCheck(rule=rule, status=status, detail=detail, citation=citation))

    limit = MAX_SLOPE_PCT[site.method]
    slope, depth = site.slope_pct, site.water_table_depth_in
    check(
        "slope",
        None if slope is None else slope <= limit,
        f"at most {limit:g} % for {site.method} application; recorded {slope}",
        "MCL 324.11710(e)",
    )
    check(
        "water_table",
        None if depth is None else depth >= MIN_WATER_TABLE_IN,
        f"at least {MIN_WATER_TABLE_IN:g} in below the septage; recorded {depth}",
        "MCL 324.11710(f)",
    )
    tested, applied = site.soil_test_date, site.last_application_date
    age = None if tested is None or applied is None else (applied - tested).days
    check(
        "soil_test",
        None if age is None else 0 <= age <= MAX_SOIL_TEST_AGE_DAYS,
        f"soil fertility test within 1 year before application; test {tested}, applied {applied}",
        "MCL 324.11710(k)",
    )
    check(
        "soil_test_method",
        None if site.soil_test_method is None else True,
        f"Bray P1 or Mehlich 3; recorded {site.soil_test_method}",
        "MCL 324.11709(1)(e)",
    )
    if site.method == "surface":
        frozen, hours = site.applied_to_frozen_ground, site.incorporated_within_hours
        check(
            "frozen_ground",
            None if frozen is None else not frozen,
            "no surface application to frozen ground",
            "MCL 324.11711",
        )
        treated = site.pathogen_treated
        if treated or (hours is not None and hours <= MAX_INCORPORATION_HOURS):
            covered: bool | None = True
        else:
            covered = None if hours is None or treated is None else False
        check(
            "incorporation",
            covered,
            f"mixed into the soil within {MAX_INCORPORATION_HOURS:g} hours, or pathogen-treated "
            f"first; recorded {hours} hours, treated {treated}",
            "MCL 324.11710(g)",
        )
    buffers = evaluate_buffer_zones(site, features)
    statuses = [c.status for c in checks] + [b.status for b in buffers]
    return Part117Audit(
        site_id=site.site_id,
        county=site.county,
        status="fail" if "fail" in statuses else "unknown" if "unknown" in statuses else "pass",
        checks=checks,
        buffers=buffers,
        records_needed=[c.rule for c in checks if c.status == "unknown"]
        + [f"distance to {b.kind}" for b in buffers if b.status == "unknown"],
    )


# --- FOIA checklist ----------------------------------------------------------------------------


class FoiaItem(BaseModel):
    county: County
    record: str
    request_from: list[str]
    why: str
    citation: str
    received: bool = False
    notes: str = ""


_STATE = "Michigan EGLE septage program"
_HEALTH_DEPARTMENTS: dict[County, str] = {
    "Benzie": "Benzie-Leelanau District Health Department",
    "Leelanau": "Benzie-Leelanau District Health Department",
    "Grand Traverse": "Grand Traverse County Health Department",
}
# record, why it is needed, citation
_FOIA_RECORDS = (
    (
        "Site permits and applications, with site maps, for every land-application site",
        "locates each site and gives acreage, method, slope and water table",
        "MCL 324.11709",
    ),
    (
        "Annual servicer reports: gallons and location of every disposal",
        "sets the phosphorus applied each year; servicers need keep them only 5 years, so older "
        "years may survive only in agency files",
        "MCL 324.11703(5)-(6)",
    ),
    (
        "Soil fertility tests (Bray P1 or Mehlich 3)",
        "shows whether a field still holds phosphorus or is close to leaking it",
        "MCL 324.11709(1)(e), 324.11710(k)",
    ),
    (
        "Incorporation, injection and pathogen-treatment logs",
        "runoff risk depends on how soon septage was mixed into the soil",
        "MCL 324.11710(g)",
    ),
    (
        "Approvals or complaints about application to frozen ground, since 2004",
        "snowmelt carries phosphorus from frozen fields straight to streams",
        "MCL 324.11711",
    ),
    (
        "Notices to neighbours, townships and the health department",
        "confirms which parcels lie within 150 or 800 ft of a site",
        "MCL 324.11709(3)",
    ),
    (
        "Receiving-facility service areas and any exemptions",
        "inside a service area, septage must go to the facility rather than to land",
        "MCL 324.11708, 324.11701(t)",
    ),
    (
        "Complaints and enforcement files",
        "shows problems that routine reports do not",
        "MCL 324.11703(5)",
    ),
)


def build_foia_checklist(counties: Sequence[County] = COUNTIES) -> list[FoiaItem]:
    """Every record to request, once per county, with the office likely to hold it."""
    return [
        FoiaItem(
            county=county,
            record=record,
            request_from=[_STATE, _HEALTH_DEPARTMENTS[county]],
            why=why,
            citation=citation,
        )
        for county in counties
        for record, why, citation in _FOIA_RECORDS
    ]


# --- Lake model sensitivity --------------------------------------------------------------------

SEPTAGE_SCENARIOS_LB = (0.0, 50.0, 150.0, 300.0, 500.0)


class TrajectoryPoint(BaseModel):
    year: int
    modeled_tp_ug_l: float
    delta_tp_ug_l: float = Field(description="Change from the same year with no septage load.")
    modeled_attainment_pct: float


class SeptageScenarioResult(BaseModel):
    septage_load_lb_yr: float
    trajectory: list[TrajectoryPoint]
    years_at_or_below_standard: int
    first_year_above_standard: int | None
    recalibrated_loss_rate_m_yr: float = Field(
        description="Settling rate that best fits 2008-2026 if this load had been there all along."
    )
    recalibrated_sse: float
    recalibrated_tp_2070_ug_l: float


class SeptageSensitivity(BaseModel):
    standard_ug_l: float
    attainment_target_pct: float = 95.0
    mean_tp_for_attainment_ug_l: float
    headroom_lb_yr: dict[int, float] = Field(
        description="Extra load that would bring that year's mean TP to the standard."
    )
    scenarios: list[SeptageScenarioResult]
    notes: list[str]


def run_septic_recalibration_sensitivity(
    base_params: LakeTpParameters | None = None,
    septage_load_scenarios_lb: Sequence[float] = SEPTAGE_SCENARIOS_LB,
    *,
    base_scenario: LakeTpScenario | None = None,
    observed: Mapping[int, float] | None = None,
) -> SeptageSensitivity:
    """Effect of septage phosphorus that reaches the lake, 2026-2070.

    Two questions per load. *New load*: what does TP do if it starts in 2026? *Hidden load*: if it
    has been arriving since 2008 without being counted, how far off is the calibrated settling rate?
    """
    params, base = base_params or LakeTpParameters(), base_scenario or LakeTpScenario()
    if base.external_load_lb:
        raise ValueError(
            "base_scenario already has an external load; pass it as a scenario instead"
        )
    start = base.projection_start_year
    baseline = run_lake_tp_model(params, base, observed)

    def with_load(load_lb: float, since: int) -> LakeTpScenario:
        added = {"external_load_lb": load_lb, "external_load_start_year": since}
        return base.model_copy(update=added)

    scenarios = []
    for load_lb in septage_load_scenarios_lb:
        if load_lb < 0:
            raise ValueError(f"septage loads must be 0 or more, got {load_lb}")
        result = run_lake_tp_model(params, with_load(load_lb, start), observed)
        future = [y for y in result.years if y.year >= start]
        hidden = with_load(load_lb, FIRST_LAKE_YEAR)
        refitted = fit_loss_rate(params, hidden, observed)
        recalibrated = run_lake_tp_model(refitted, hidden, observed)
        scenarios.append(
            SeptageScenarioResult(
                septage_load_lb_yr=load_lb,
                trajectory=[
                    TrajectoryPoint(
                        year=y.year,
                        modeled_tp_ug_l=y.modeled_tp_ug_l,
                        delta_tp_ug_l=y.modeled_tp_ug_l - baseline.year(y.year).modeled_tp_ug_l,
                        modeled_attainment_pct=y.modeled_attainment_pct,
                    )
                    for y in future
                ],
                years_at_or_below_standard=sum(
                    y.modeled_tp_ug_l <= TP_STANDARD_UG_L for y in future
                ),
                first_year_above_standard=result.first_year_above(since=start),
                recalibrated_loss_rate_m_yr=refitted.loss_rate_m_yr[1],
                recalibrated_sse=recalibrated.calibration.sse,
                recalibrated_tp_2070_ug_l=recalibrated.year(LAST_YEAR).modeled_tp_ug_l,
            )
        )
    return SeptageSensitivity(
        standard_ug_l=TP_STANDARD_UG_L,
        mean_tp_for_attainment_ug_l=params.mean_tp_for_attainment,
        headroom_lb_yr={
            year: (TP_STANDARD_UG_L - baseline.year(year).modeled_tp_ug_l) / params.tp_per_lb()
            for year in (max(start, AUDITED_PROJECTION_START), 2050, LAST_YEAR)
        },
        scenarios=scenarios,
        notes=[
            "Loads are pounds that reach the lake, not pounds spread on fields.",
            "The load is assumed to arrive the same year. Phosphorus that travels through soil "
            "arrives decades later, so this is the fastest case.",
            "An annual mean of 8 ug/L is not attainment: the standard asks for 95 % of days at or "
            f"below 8, which this lake reaches near a mean of {params.mean_tp_for_attainment:.1f}.",
        ],
    )
