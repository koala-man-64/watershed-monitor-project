"""Canale Version 9 annual total phosphorus (TP) model of Big Platte Lake, 1940-2070.

Port of the workbook's ``Lake TP Model`` sheet. Each year is a steady-state balance::

    TP = total load / (outflow + settling rate * lake area)

with five kinds of load: septic drainfields, bottom sediment, hatchery and lost fish, rain, and
lower and upper watershed nonpoint sources. Only the septic load has memory: phosphorus sorbs to
soil, so each year's drainfield discharge reaches the lake as a plume spread over decades
(Ogata-Banks advection-dispersion, retardation factor R = 171).

The sheet runs the septic plume from 1940 but the lake balance only from 2008, because it holds no
earlier nonpoint loads. The port keeps that split: before 2008 lake TP is ``None``, not a hindcast.

Two workbook behaviours are deliberately changed:

* ``YEAR(TODAY())`` decides where the workbook's projection starts, so its history shifts every
  January. Here ``LakeTpScenario.projection_start_year`` is explicit; 2026 matches the audited file.
* The average sediment release is a typed 204.6 lb (Annual Averages!E43), which is the value for the
  single year 2005: the Lake Probe macro writes to row ``year - 2010 + 48``, and row 43 is the
  average row. The true 2010-2026 mean is 172.1 lb. ``use_remediated_sediment_avg`` chooses.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import fsum, sqrt
from statistics import fmean, stdev
from typing import NamedTuple

import numpy as np
from pydantic import BaseModel, ConfigDict, Field
from scipy.optimize import minimize_scalar
from scipy.special import erfc, erfcx

from ..contracts import ReferenceConstants, RemediatedDataset

FIRST_YEAR = 1940
FIRST_LAKE_YEAR = 2008
LAST_YEAR = 2070
AUDITED_PROJECTION_START = 2026  # YEAR(TODAY()) when the audited workbook was last calculated
LEGACY_CALIBRATION_LAST_YEAR = 2023  # end of Q46 = SUM(Q47:Q62)
TP_STANDARD_UG_L = 8.0
ATTAINMENT_TARGET_PCT = 95.0

LB_PER_KG = 2.205
MG_PER_KG = 1_000_000
CFS_TO_M3_PER_YEAR = 86400 * 365 * 0.02832
LAKE_AREA_M2 = 10_222_000

# Lake TP Model!T47:T65. 2008 and 2009 are typed there; later years come from Annual Averages!C.
OBSERVED_LAKE_TP_UG_L: dict[int, float] = {
    2008: 7.94, 2009: 7.78, 2010: 8.28, 2011: 7.86, 2012: 8.04, 2013: 8.37, 2014: 7.30,
    2015: 8.34, 2016: 8.95, 2017: 7.59, 2018: 7.66, 2019: 7.78, 2020: 7.58, 2021: 7.92,
    2022: 7.84, 2023: 7.19, 2024: 7.15, 2025: 7.95, 2026: 8.52,
}  # fmt: skip


def volume_weighted_tp(
    surface: float, middle: float, bottom: float, weights: Mapping[str, float] | None = None
) -> float:
    """Whole-lake TP from the three sampled layers (12.6 / 85.6 / 1.8 % of the lake volume)."""
    w = weights or ReferenceConstants().vol_weights
    return surface * w["sur"] + middle * w["mid"] + bottom * w["bot"]


# --- Septic drainfields ------------------------------------------------------------------------


class SepticParameters(BaseModel):
    """Lake TP Model!B300:J313. Defaults are the workbook's."""

    model_config = ConfigDict(frozen=True)

    lb_per_capita_year: float = 1.21
    # Share of houses, people per house, fraction of the year occupied.
    household_mix: tuple[tuple[float, float, float], ...] = (
        (0.2, 0.0, 1.0),
        (0.3, 4.0, 1.0),
        (0.5, 4.0, 0.25),
    )
    vadose_removal: float = 0.25
    growth_rate: float = 0.05
    growth_shape: float = 4.0
    houses_start: float = 143.0
    houses_max: float = 510.0
    distance_m: float = 25.0
    pore_velocity_m_yr: float = 74.0
    dispersion_m2_yr: float = 74.0
    porosity: float = 0.39
    soil_density_kg_l: float = 2.65
    sorption_l_kg: float = 41.0

    @property
    def retardation(self) -> float:
        bulk_density = (1 - self.porosity) * self.soil_density_kg_l
        return 1 + self.sorption_l_kg * bulk_density / self.porosity

    @property
    def load_per_house_lb(self) -> float:
        """Phosphorus that leaves the unsaturated zone below one average house, per year."""
        person_years = fsum(share * people * year for share, people, year in self.household_mix)
        return person_years * self.lb_per_capita_year * (1 - self.vadose_removal)

    def houses(self, years: np.ndarray) -> np.ndarray:
        growth = (1 + np.exp(-self.growth_rate * (years - FIRST_YEAR))) ** -self.growth_shape
        return self.houses_start + growth * (self.houses_max - self.houses_start)


def breakthrough_fraction(
    elapsed_years: np.ndarray | float, septic: SepticParameters, distance_m: float | None = None
) -> np.ndarray:
    """Share of a constant discharge that reaches the water after ``elapsed_years`` (Ogata-Banks).

    The workbook evaluates ``exp(x u / D) * erfc(b)``, which overflows beyond about 700 m. The
    scaled form ``exp(-a**2) * erfcx(b)`` is algebraically the same and stays finite.
    """
    t = np.asarray(elapsed_years, dtype=float)
    x = septic.distance_m if distance_m is None else distance_m
    front = x * septic.retardation
    travelled = septic.pore_velocity_m_yr * t
    with np.errstate(divide="ignore", invalid="ignore"):
        spread = 2 * np.sqrt(septic.dispersion_m2_yr * septic.retardation * t)
        a, b = (front - travelled) / spread, (front + travelled) / spread
        fraction = 0.5 * (erfc(a) + np.exp(-(a**2)) * erfcx(b))
    return np.where(t > 0, fraction, 0.0)


def septic_lake_load(
    septic: SepticParameters, *, reduction_pct: float = 0.0, reduction_start_year: int = LAST_YEAR
) -> tuple[np.ndarray, np.ndarray]:
    """Drainfield discharge and the resulting lake load (lb/yr) for each year 1940-2070.

    Each year's discharge is a one-year pulse, so the lake load is the discharge convolved with the
    yearly increments of the breakthrough curve. The workbook builds the same sum as a triangular
    matrix.
    """
    years = np.arange(FIRST_YEAR, LAST_YEAR + 1)
    discharge = septic.houses(years) * septic.load_per_house_lb
    discharge[years >= reduction_start_year] *= 1 - reduction_pct / 100
    lag = np.arange(years.size, dtype=float)
    lag[0] = 0.1  # the workbook's stand-in for "the same year"
    increments = np.diff(breakthrough_fraction(lag, septic), prepend=0.0)
    return discharge, np.convolve(discharge, increments)[: years.size]


# --- Watershed nonpoint sources ----------------------------------------------------------------


class SourceLoad(NamedTuple):
    """Modelled source: load (lb/yr) and area (acres) for the whole watershed and its upper part."""

    total_lb: float
    upper_lb: float
    total_acres: float = 0.0
    upper_acres: float = 0.0

    def load(self, basin: str) -> float:
        """``lower`` is everything between Stone Bridge and the lake."""
        return self.upper_lb if basin == "upper" else self.total_lb - self.upper_lb

    def acres(self, basin: str) -> float:
        return self.upper_acres if basin == "upper" else self.total_acres - self.upper_acres

    def unit_load(self, basin: str) -> float:
        """lb/acre/yr."""
        return self.load(basin) / self.acres(basin)


# Lake TP Model!C200:D212 and J200:K212 (Model My Watershed runs, converted to lb and acres).
SOURCE_LOADS: dict[str, SourceLoad] = {
    "hay_pasture": SourceLoad(2.205, 1.9844999474287033, 511.4969835042953, 269.3390082478523),
    "cropland": SourceLoad(
        314.43301345825193, 294.58801345825196, 8806.643849182128, 5821.675868034363
    ),
    "woods": SourceLoad(2.205, 1.1025, 63109.33990573883, 25424.119084835052),
    "wetland": SourceLoad(
        91.28700336456299, 26.68050084114075, 8495.29796936512, 3407.5089611172675
    ),
    "open_land": SourceLoad(
        48.28949915885926, 24.69599957942963, 17173.450235652923, 7282.036771416664
    ),
    "barren": SourceLoad(
        2.8664998948574065, 1.7640000262856483, 400.3020011782646, 244.62900235652924
    ),
    "low_density": SourceLoad(
        113.9985016822815, 65.70899831771851, 3353.1469245910644, 1902.6699528694153
    ),
    "medium_density": SourceLoad(
        145.08900672912597, 82.2464983177185, 985.9290023565292, 563.3879929304122
    ),
    "high_density": SourceLoad(12.347999789714814, 5.5125, 84.01400088369846, 37.06500147283077),
    "open_space": SourceLoad(
        182.57400672912598, 97.6814983177185, 5376.896056556701, 2826.8238963127137
    ),
    "farm_animals": SourceLoad(828.198013458252, 539.784006729126),
    "stream_bank_erosion": SourceLoad(403.515, 105.84),
    "subsurface_flow": SourceLoad(5978.416607666016, 2817.1079461669924),
}
_DEVELOPED = ("low_density", "medium_density", "high_density")


def _modelled_basin_load(basin: str, growth: np.ndarray | float = 1.0) -> np.ndarray:
    """Load after developed land has grown by the factor ``growth``.

    Low-density homes replace woods; medium and high density replace developed open space.
    """
    load = np.asarray(fsum(source.load(basin) for source in SOURCE_LOADS.values()))
    for land_use in _DEVELOPED:
        source = SOURCE_LOADS[land_use]
        replaced = SOURCE_LOADS["woods" if land_use == "low_density" else "open_space"]
        gain_per_acre = source.unit_load(basin) - replaced.unit_load(basin)
        load = load + source.acres(basin) * (np.asarray(growth) - 1) * gain_per_acre
    return load


# --- Parameters and scenario -------------------------------------------------------------------


class MeanSd(NamedTuple):
    mean: float
    sd: float


class LakeTpParameters(BaseModel):
    """Model inputs. The defaults are the audited 2026-12-04 workbook, at full precision.

    ``from_dataset`` recomputes everything that the workbook itself derives from yearly data.
    """

    model_config = ConfigDict(frozen=True)

    sediment_release_lb: MeanSd = MeanSd(172.12941176470588, 59.127275481645164)
    legacy_sediment_release_avg_lb: float = 204.6
    lost_fish_lb: MeanSd = MeanSd(109.74724999999998, 38.72271568902853)
    hatchery_net_lb: MeanSd = MeanSd(59.856875, 36.332219258531396)
    atmospheric_lb: MeanSd = MeanSd(238.95901531265054, 31.037593371784634)

    usgs_flow_cfs: MeanSd = MeanSd(132.01599366531926, 18.37834585905223)
    outflow_slope: float = 1.3328453995335932  # M22 flow against USGS flow
    outflow_intercept: float = -14.458690379797105
    # Lower nonpoint load against USGS flow; sets the low and high nonpoint bands.
    nonpoint_flow_slope: float = 50.143911120556524
    nonpoint_flow_intercept: float = -2543.098259108705
    measured_lower_nonpoint_lb: float = 4076.699993737016
    measured_upper_nonpoint_lb: float = 1793.8929645589087
    lower_development_pct_yr: float = 1.1
    upper_development_pct_yr: float = 1.3

    # Settling rate (m/yr) for the low, average and high load cases.
    loss_rate_m_yr: tuple[float, float, float] = (21.6, 25.0, 27.8)
    # Percent of days at or below 8 ug/L = slope * annual mean TP + intercept.
    attainment_slope: float = -30.45695061948019
    attainment_intercept: float = 299.11137803693816
    lake_volume_m3: float = ReferenceConstants().lake_volume_m3
    septic: SepticParameters = SepticParameters()

    @classmethod
    def from_dataset(cls, dataset: RemediatedDataset) -> LakeTpParameters:
        """Refresh averages, spreads, loads and flow ratings from a remediated dataset."""
        years = dataset.extract.annual_averages

        def spread(values: Iterable[float | None]) -> MeanSd:
            known = [value for value in values if value is not None]
            if len(known) < 2:
                raise ValueError("the lake model needs at least two years of every annual input")
            return MeanSd(fmean(known), stdev(known))

        def load(name: str) -> float:
            return spread(record.subbasin_loads.get(name) for record in years).mean

        hatchery_net = spread(r.hatchery_metrics.get("credit_load_lb") for r in years)
        flows, nonpoint = [], []
        for record in years:
            parts = [record.subbasin_loads.get(k) for k in ("Direct", "NBranch", "USGS", "Stone")]
            parts.append(record.hatchery_metrics.get("credit_load_lb"))
            if record.usgs_flow_cfs is None or None in parts:
                continue
            direct, north_branch, usgs, stone, credit = parts
            flows.append(record.usgs_flow_cfs)
            nonpoint.append(direct + north_branch + usgs - stone - credit)
        slope, intercept = np.polyfit(flows, nonpoint, 1)

        outflow = next((r for r in dataset.extract.trib_regressions if r.site == "M22"), None)
        if outflow is None or outflow.slope is None or outflow.intercept is None:
            raise ValueError("the lake model needs the M22 against USGS flow rating")
        typed_average = dataset.extract.annual_summary_cells.get("E43") or {}
        legacy = typed_average.get("value") if typed_average.get("hardcoded") else None
        return cls(
            sediment_release_lb=spread(r.sediment_release for r in years),
            **({} if legacy is None else {"legacy_sediment_release_avg_lb": legacy}),
            lost_fish_lb=spread(r.hatchery_metrics.get("lost_fish_lb") for r in years),
            hatchery_net_lb=hatchery_net,
            atmospheric_lb=spread(getattr(r, "rain_load_lb", None) for r in years),
            usgs_flow_cfs=spread(r.usgs_flow_cfs for r in years),
            outflow_slope=outflow.slope,
            outflow_intercept=outflow.intercept,
            nonpoint_flow_slope=float(slope),
            nonpoint_flow_intercept=float(intercept),
            measured_lower_nonpoint_lb=(
                load("Direct") + load("NBranch") + load("USGS") - load("Stone") - hatchery_net.mean
            ),
            measured_upper_nonpoint_lb=load("Stone"),
            lake_volume_m3=dataset.extract.reference_constants.lake_volume_m3,
        )

    @property
    def flow_cases_cfs(self) -> tuple[float, float, float]:
        mean, sd = self.usgs_flow_cfs
        return mean - sd, mean, mean + sd

    def outflow_m3_yr(self, usgs_cfs: float) -> float:
        return (self.outflow_slope * usgs_cfs + self.outflow_intercept) * CFS_TO_M3_PER_YEAR

    def tp_per_lb(self, case: int = 1) -> float:
        """Lake TP (ug/L) added by one pound per year. ``case``: 0 low, 1 average, 2 high."""
        flushing = self.outflow_m3_yr(self.flow_cases_cfs[case])
        return MG_PER_KG / LB_PER_KG / (flushing + LAKE_AREA_M2 * self.loss_rate_m_yr[case])

    def attainment_pct(self, mean_tp_ug_l: float) -> float:
        """Percent of days at or below 8 ug/L expected at an annual mean TP."""
        return min(
            100.0, max(0.0, self.attainment_slope * mean_tp_ug_l + self.attainment_intercept)
        )

    @property
    def mean_tp_for_attainment(self) -> float:
        """Annual mean TP at which 95 % of days meet 8 ug/L. Well below 8."""
        return (ATTAINMENT_TARGET_PCT - self.attainment_intercept) / self.attainment_slope

    @property
    def residence_time_yr(self) -> float:
        return self.lake_volume_m3 / self.outflow_m3_yr(self.usgs_flow_cfs.mean)

    def lower_nonpoint_adjustment(self) -> float:
        """Measured over modelled lower load (Lake TP Model!F194)."""
        return self.measured_lower_nonpoint_lb / float(_modelled_basin_load("lower"))


class LakeTpScenario(BaseModel):
    """What-if controls. Changes start in ``projection_start_year``; earlier years are history.

    The workbook's farm-animal, erosion and new-point-load knobs are all zero in Version 9 and are
    covered by ``watershed_bmp_pct`` and ``external_load_lb``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    septic_reduction_pct: float = Field(
        default=0.0,
        ge=0,
        le=100,
        description="Cut in drainfield discharge. Soil delays the effect.",
    )
    watershed_bmp_pct: float = Field(
        default=0.0, ge=0, le=100, description="Cut in all lower and upper nonpoint load."
    )
    hatchery_load_lb: float | None = Field(
        default=None, ge=0, description="Net hatchery load; None keeps the average of past years."
    )
    anoxia_multiplier: float = Field(
        default=1.0, ge=0, description="Scales low-oxygen days and so the sediment release."
    )
    external_load_lb: float = Field(
        default=0.0, ge=0, description="Extra load that reaches the lake, such as septage runoff."
    )
    external_load_start_year: int | None = Field(
        default=None, description="None means the projection start."
    )
    use_remediated_sediment_avg: bool = Field(
        default=True, description="False reproduces the typed 204.6 lb in Annual Averages!E43."
    )
    projection_start_year: int = Field(default=AUDITED_PROJECTION_START, ge=FIRST_LAKE_YEAR)


# --- Results -----------------------------------------------------------------------------------


class LakeTpYear(BaseModel):
    """One model year. Loads are lb/yr. Before 2008 only the septic columns are modelled."""

    year: int
    septic_discharge_lb: float
    septic_load_lb: float
    sediment_load_lb: float | None = None
    hatchery_load_lb: float | None = None
    lost_fish_load_lb: float | None = None
    atmospheric_load_lb: float | None = None
    lower_nonpoint_load_lb: float | None = None
    upper_nonpoint_load_lb: float | None = None
    external_load_lb: float | None = None
    total_load_lb: float | None = None
    modeled_tp_ug_l: float | None = None
    modeled_tp_low_ug_l: float | None = None
    modeled_tp_high_ug_l: float | None = None
    modeled_attainment_pct: float | None = None
    observed_tp_ug_l: float | None = None
    squared_error: float | None = None


class Calibration(BaseModel):
    """Fit over every year that has an observation. Missing years are skipped, never errors."""

    sse: float
    n_years: int
    first_year: int
    last_year: int
    rmse_ug_l: float
    mean_error_ug_l: float = Field(description="Model minus observed.")


class LakeTpResult(BaseModel):
    scenario: LakeTpScenario
    years: list[LakeTpYear]
    calibration: Calibration | None = None
    residence_time_yr: float
    mean_tp_for_attainment_ug_l: float

    def year(self, year: int) -> LakeTpYear:
        if not FIRST_YEAR <= year <= LAST_YEAR:
            raise ValueError(f"the model covers {FIRST_YEAR}-{LAST_YEAR}, not {year}")
        return self.years[year - FIRST_YEAR]

    def first_year_above(
        self, limit: float = TP_STANDARD_UG_L, since: int = FIRST_LAKE_YEAR
    ) -> int | None:
        """First year from ``since`` whose modelled annual mean TP exceeds ``limit``."""
        later = (y for y in self.years if y.year >= since and y.modeled_tp_ug_l is not None)
        return next((y.year for y in later if y.modeled_tp_ug_l > limit), None)


def calibrate(result: LakeTpResult, through_year: int = LAST_YEAR) -> Calibration | None:
    """Fit statistics up to ``through_year``. The workbook's own sum stops at 2023."""
    fitted = [y for y in result.years if y.squared_error is not None and y.year <= through_year]
    if not fitted:
        return None
    sse = fsum(y.squared_error for y in fitted)
    return Calibration(
        sse=sse,
        n_years=len(fitted),
        first_year=fitted[0].year,
        last_year=fitted[-1].year,
        rmse_ug_l=sqrt(sse / len(fitted)),
        mean_error_ug_l=fmean(y.modeled_tp_ug_l - y.observed_tp_ug_l for y in fitted),
    )


def observed_lake_tp(dataset: RemediatedDataset) -> dict[int, float]:
    """Observed annual mean TP, as the workbook pairs it with the model."""
    return {
        record.year: record.observed_tp
        for record in dataset.extract.lake_tp_model
        if record.observed_tp is not None
    }


def run_lake_tp_model(
    params: LakeTpParameters | None = None,
    scenario: LakeTpScenario | None = None,
    observed: Mapping[int, float] | None = None,
) -> LakeTpResult:
    """Run 1940-2070. ``observed`` defaults to the audited workbook's 2008-2026 annual means."""
    p = params or LakeTpParameters()
    s = scenario or LakeTpScenario()
    seen = OBSERVED_LAKE_TP_UG_L if observed is None else observed

    years = np.arange(FIRST_YEAR, LAST_YEAR + 1)
    start = s.projection_start_year
    projected = years >= start
    discharge, septic = septic_lake_load(
        p.septic, reduction_pct=s.septic_reduction_pct, reduction_start_year=start
    )
    sediment_avg = (
        p.sediment_release_lb.mean
        if s.use_remediated_sediment_avg
        else p.legacy_sediment_release_avg_lb
    )
    sediment = np.where(projected, sediment_avg * s.anoxia_multiplier, sediment_avg)
    hatchery_avg = p.hatchery_net_lb.mean
    hatchery_new = hatchery_avg if s.hatchery_load_lb is None else s.hatchery_load_lb
    hatchery = np.where(projected, hatchery_new, hatchery_avg)
    external_start = start if s.external_load_start_year is None else s.external_load_start_year
    external = np.where(years >= external_start, s.external_load_lb, 0.0)

    nonpoint = {}
    for basin, measured, pct in (
        ("lower", p.measured_lower_nonpoint_lb, p.lower_development_pct_yr),
        ("upper", p.measured_upper_nonpoint_lb, p.upper_development_pct_yr),
    ):
        growth = (1 + pct / 100) ** np.maximum(0.0, years - start + 1.0)
        # Scale the land-use model so that today's land use gives the measured load.
        scale = measured / _modelled_basin_load(basin)
        remaining = np.where(projected, 1 - s.watershed_bmp_pct / 100, 1.0)
        nonpoint[basin] = _modelled_basin_load(basin, growth) * scale * remaining

    internal_parts = (p.sediment_release_lb, p.lost_fish_lb, p.hatchery_net_lb, p.atmospheric_lb)
    internal_sd = fsum(part.sd for part in internal_parts)
    internal = sediment + hatchery + p.lost_fish_lb.mean + p.atmospheric_lb.mean
    flow_loads = [p.nonpoint_flow_slope * q + p.nonpoint_flow_intercept for q in p.flow_cases_cfs]
    loads, tp = [], []
    for case, sd_sign in enumerate((-1, 0, 1)):
        nonpoint_ratio = flow_loads[case] / flow_loads[1]
        load = septic + internal + sd_sign * internal_sd + external
        load = load + (nonpoint["lower"] + nonpoint["upper"]) * nonpoint_ratio
        loads.append(load)
        tp.append(load * p.tp_per_lb(case))

    rows = []
    for i, year in enumerate(years.tolist()):
        row = LakeTpYear(
            year=year, septic_discharge_lb=float(discharge[i]), septic_load_lb=float(septic[i])
        )
        if year >= FIRST_LAKE_YEAR:
            row.sediment_load_lb = float(sediment[i])
            row.hatchery_load_lb = float(hatchery[i])
            row.lost_fish_load_lb = p.lost_fish_lb.mean
            row.atmospheric_load_lb = p.atmospheric_lb.mean
            row.lower_nonpoint_load_lb = float(nonpoint["lower"][i])
            row.upper_nonpoint_load_lb = float(nonpoint["upper"][i])
            row.external_load_lb = float(external[i])
            row.total_load_lb = float(loads[1][i])
            row.modeled_tp_low_ug_l, row.modeled_tp_ug_l, row.modeled_tp_high_ug_l = (
                float(series[i]) for series in tp
            )
            row.modeled_attainment_pct = p.attainment_pct(row.modeled_tp_ug_l)
            row.observed_tp_ug_l = seen.get(year)
            if row.observed_tp_ug_l is not None:
                row.squared_error = (row.modeled_tp_ug_l - row.observed_tp_ug_l) ** 2
        rows.append(row)

    result = LakeTpResult(
        scenario=s,
        years=rows,
        residence_time_yr=p.residence_time_yr,
        mean_tp_for_attainment_ug_l=p.mean_tp_for_attainment,
    )
    result.calibration = calibrate(result)
    return result


def fit_loss_rate(
    params: LakeTpParameters | None = None,
    scenario: LakeTpScenario | None = None,
    observed: Mapping[int, float] | None = None,
) -> LakeTpParameters:
    """``params`` with the average settling rate that minimises the squared error."""
    p = params or LakeTpParameters()
    low, _, high = p.loss_rate_m_yr

    def with_rate(rate: float) -> LakeTpParameters:
        return p.model_copy(update={"loss_rate_m_yr": (low, float(rate), high)})

    def sse(rate: float) -> float:
        calibration = run_lake_tp_model(with_rate(rate), scenario, observed).calibration
        if calibration is None:
            raise ValueError("a loss rate cannot be fitted without observed lake TP")
        return calibration.sse

    return with_rate(minimize_scalar(sse, bounds=(1.0, 100.0), method="bounded").x)
