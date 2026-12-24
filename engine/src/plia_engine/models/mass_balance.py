"""Annual sub-basin phosphorus loads and lake retention (workbook sheet ``Watershed Mass Bal``).

Each stream station's load is split into storm days and the rest of the year::

    load = (base flow * base TP * (365 - events) + event flow * event TP * events) * LB_PER_CFS_UG_L

Station flow follows from the USGS gauge through a linear rating. Differences between stations give
the nonpoint load of each reach.

The workbook macro stops with a message box as soon as one input is 0 or empty, so a single
discontinued station (Collison, last sampled in February 2026) blocks the whole year. Here an
unmonitored station is ``None``: it is reported, its reach says so, and everything that does not
need it is still computed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from statistics import fmean
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import RemediatedDataset, StreamChemistryRecord

FIRST_YEAR = 2013
DAYS = 365

# The workbook's own rounded unit factors, kept so that results agree with it.
LB_PER_CFS_UG_L_DAY = 0.0053935
OUTFLOW_LB_PER_CFS_UG_L_DAY = 0.0053953  # B29 only; looks like a digit swap (0.03 % high)
CFS_PER_MGD = 1.547
M3_PER_DAY_PER_CFS = 2447
MG_PER_LB = 453_592
LAKE_AREA_M2 = 10_220_000
KG_PER_LB = 0.45359237
MIN_SAMPLES_PER_YEAR = 6  # fewer do not cover the seasons, so the annual mean is provisional
STORM_TP_UG_L = 25.0  # a wet-weather sample counts as a storm value only above this

DUPLICATE_FLAG = "quarantined_cross_site_duplicate"

StormGroup = Literal["stone", "brundage", "usgs"]


class Station(NamedTuple):
    rating: str | None  # site name in Trib Flow Corr; None: no rating exists
    annual_tp: str | None  # column in Annual Averages; None: averaged from Stream Chemistry
    storm_group: StormGroup


# Storm TP is pooled over groups of stations. M 665, Reynolds and Burnt Mill have no storm samples
# of their own and borrow the pool of Stone, the next station downstream.
STATIONS: dict[str, Station] = {
    "M 665": Station("M 665", None, "stone"),
    "Reynolds": Station("Reynolds", None, "stone"),
    "Burnt Mill": Station("Burnt Mill", None, "stone"),
    "Stone": Station("Stone", "Stone", "stone"),
    "Vet's": Station("Vet's", "Vet's", "usgs"),
    "Haze": Station(None, "Haze", "usgs"),
    "Carter": Station("Carter", "Carter", "brundage"),
    "Pioneer": Station("Pioneer", "Pioneer", "usgs"),
    "Collison": Station("Collison", "Collison", "brundage"),
    "USGS": Station(None, "USGS", "usgs"),
    "North Branch": Station("Dead", "NB Dead", "stone"),
}
_SAMPLE_SITES = {"North Branch": "Dead"}  # station name in Stream Chemistry, where it differs
_STORM_GROUP_SITE = {"stone": "Stone", "brundage": "Brundage", "usgs": "USGS"}


# --- Inputs ------------------------------------------------------------------------------------


class Rating(NamedTuple):
    slope: float
    intercept: float

    def flow(self, usgs_cfs: float) -> float:
        """Never negative: a line fitted at normal flow says nothing below its zero crossing."""
        return max(0.0, self.slope * usgs_cfs + self.intercept)


class MassBalanceCoefficients(BaseModel):
    """What is shared by all years: flow ratings, storm TP and the direct-shoreline load line."""

    model_config = ConfigDict(frozen=True)

    ratings: dict[str, Rating]
    storm_tp_ug_l: dict[StormGroup, float]
    direct_load: Rating

    @classmethod
    def from_dataset(
        cls, dataset: RemediatedDataset, wet_weather_through: date | None = None
    ) -> MassBalanceCoefficients:
        """``wet_weather_through`` limits the storm samples, to reproduce an earlier workbook."""
        extract = dataset.extract
        storm = {}
        for group, site in _STORM_GROUP_SITE.items():
            values = [
                r.tp_ug_l
                for r in extract.wet_weather
                if site in getattr(r, "site_candidates", [r.site])
                and r.tp_ug_l is not None
                and r.tp_ug_l > STORM_TP_UG_L
                and (wet_weather_through is None or r.sample_date <= wet_weather_through)
            ]
            if not values:
                raise ValueError(f"no wet-weather TP above {STORM_TP_UG_L:g} ug/L for {site}")
            storm[group] = fmean(values)
        direct = extract.metadata["miscellaneous"]["direct_load_vs_flow"]
        return cls(
            ratings={
                r.site: Rating(r.slope, r.intercept)
                for r in extract.trib_regressions
                if r.slope is not None and r.intercept is not None
            },
            storm_tp_ug_l=storm,
            direct_load=Rating(direct["slope"], direct["intercept"]),
        )


class MassBalanceInputs(BaseModel):
    """One year. ``None`` means not measured or not entered yet. Loads are lb/yr."""

    model_config = ConfigDict(extra="forbid")

    year: int
    usgs_flow_cfs: float | None = None
    storm_days: float | None = None
    storm_flow_cfs: float | None = None
    base_flow_cfs: float | None = None
    station_tp_ug_l: dict[str, float | None] = Field(default_factory=dict)
    backfilled_stations: list[str] = Field(
        default_factory=list, description="TP is the average of other years, not a measurement."
    )
    sparse_stations: list[str] = Field(
        default_factory=list, description="TP is a mean of very few samples."
    )
    brundage_intake_cfs: float | None = None
    brundage_tp_ug_l: float | None = None
    brundage_intake_load_lb: float | None = None
    hatchery_flow_cfs: float | None = None
    hatchery_tp_ug_l: float | None = None
    hatchery_load_lb: float | None = None
    lost_fish_load_lb: float | None = None
    atmospheric_load_lb: float | None = None
    sediment_release_lb: float | None = None
    lake_tp_ug_l: float | None = None

    @classmethod
    def from_dataset(
        cls,
        dataset: RemediatedDataset,
        year: int,
        station_tp_source: Literal["annual_averages", "samples"] = "annual_averages",
    ) -> MassBalanceInputs:
        """Collect a year's inputs.

        ``annual_averages`` is what the workbook uses. Those cells are pasted by a macro and are not
        refreshed when samples change; ``samples`` averages the Stream Chemistry records instead,
        leaving out values quarantined as cross-site copies.
        """
        extract = dataset.extract
        record = next((r for r in extract.annual_averages if r.year == year), None)
        if record is None:
            raise ValueError(f"no Annual Averages row for {year}")
        events = next(
            (
                e
                for e in extract.metadata["flow_rain_tp_comparison"]["event_summary"]
                if e["year"] == year
            ),
            {},
        )
        sampled = _samples_by_site(extract.stream_chemistry, year)
        station_tp, backfilled, sparse = {}, [], []
        for name, station in STATIONS.items():
            if station_tp_source == "samples" or station.annual_tp is None:
                samples = sampled.get(_SAMPLE_SITES.get(name, name), [])
                station_tp[name] = fmean(samples) if samples else None
                if 0 < len(samples) < MIN_SAMPLES_PER_YEAR:
                    sparse.append(name)
            else:
                # 0 is the sheet's "not monitored"; remediation nulls it, a raw extract may not.
                station_tp[name] = record.stream_tp_by_site.get(station.annual_tp) or None
                if f"stream_tp_by_site.{station.annual_tp}" in record.modeled_fill_fields:
                    backfilled.append(name)

        hatchery = record.hatchery_metrics

        def cfs(mgd: float | None) -> float | None:
            return None if mgd is None else mgd * CFS_PER_MGD

        return cls(
            year=year,
            usgs_flow_cfs=events.get("average_flow_cfs"),
            storm_days=events.get("events"),
            storm_flow_cfs=events.get("event_flow_cfs"),
            base_flow_cfs=events.get("base_flow_cfs"),
            station_tp_ug_l=station_tp,
            backfilled_stations=backfilled,
            sparse_stations=sparse,
            brundage_intake_cfs=cfs(hatchery.get("bc_inflow_mgd")),
            brundage_tp_ug_l=hatchery.get("bc_tp_ug_l"),
            brundage_intake_load_lb=hatchery.get("bc_load_lb"),
            hatchery_flow_cfs=cfs(hatchery.get("prsfh_outflow_mgd")),
            hatchery_tp_ug_l=hatchery.get("prsfh_tp_ug_l"),
            hatchery_load_lb=hatchery.get("prsfh_load_lb"),
            lost_fish_load_lb=hatchery.get("lost_fish_lb"),
            atmospheric_load_lb=getattr(record, "rain_load_lb", None),
            sediment_release_lb=record.sediment_release,
            lake_tp_ug_l=record.lake_tp,
        )


def _samples_by_site(records: Iterable[StreamChemistryRecord], year: int) -> dict[str, list[float]]:
    values: dict[str, list[float]] = {}
    for r in records:
        if r.sample_date and r.sample_date.year == year and r.tp_ug_l is not None:
            if DUPLICATE_FLAG not in r.flags:
                values.setdefault(r.site, []).append(r.tp_ug_l)
    return values


# --- Results -----------------------------------------------------------------------------------


class StationLoad(BaseModel):
    station: str
    flow_cfs: float | None = None
    base_tp_ug_l: float | None = None
    base_load_lb: float | None = None
    storm_load_lb: float | None = None
    load_lb: float | None = None
    status: Literal["computed", "backfilled_tp", "sparse_tp", "not_monitored", "no_flow"] = (
        "computed"
    )


class ReachLoad(BaseModel):
    """Load gained between two stations after subtracting known tributaries and point sources."""

    upstream: str
    downstream: str
    flow_cfs: float | None = None
    nonpoint_load_lb: float | None = None
    nonpoint_tp_ug_l: float | None = None
    note: str = ""


class LakeBudget(BaseModel):
    lake_tp_ug_l: float | None = None
    direct_shoreline_load_lb: float | None = None
    atmospheric_load_lb: float | None = None
    sediment_release_lb: float | None = None
    lost_fish_load_lb: float | None = None
    north_branch_load_lb: float | None = None
    platte_river_load_lb: float | None = None
    total_load_lb: float | None = None
    total_load_kg: float | None = None
    outflow_cfs: float | None = None
    net_groundwater_flow_cfs: float | None = None
    outflow_load_lb: float | None = None
    retained_fraction: float | None = None
    loss_rate_m_yr: float | None = None


class MassBalanceResult(BaseModel):
    year: int
    status: Literal["complete", "partial"]
    missing_inputs: list[str] = Field(
        default_factory=list, description="Inputs without which the lake budget is incomplete."
    )
    unmonitored_stations: list[str] = Field(default_factory=list)
    stations: dict[str, StationLoad]
    brundage_load_lb: float | None = None
    hatchery_flow_cfs: float | None = None
    hatchery_load_lb: float | None = None
    reaches: list[ReachLoad]
    lake: LakeBudget
    # The workbook's year table, Watershed Mass Bal!AF:AH: gain between Stone and the USGS gauge.
    total_tp_inputs_lb: float | None = None
    nps_inputs_lb: float | None = None
    measured_load_lb: float | None = Field(
        default=None, description="Tributary and hatchery part of the gain: inputs minus nonpoint."
    )


def _add(*values: float | None) -> float | None:
    """Sum that is unknown if any part is unknown."""
    return None if None in values else sum(values)


def _minus(total: float | None, *parts: float | None) -> float | None:
    return None if total is None or None in parts else total - sum(parts)


def compute_mass_balance(
    inputs: MassBalanceInputs, coefficients: MassBalanceCoefficients
) -> MassBalanceResult:
    """Balance one year. Never raises for a missing measurement; the gap is reported instead."""
    c, usgs = coefficients, inputs.usgs_flow_cfs
    seasons = (inputs.storm_days, inputs.storm_flow_cfs, inputs.base_flow_cfs)
    flow_known = bool(usgs) and None not in seasons

    def split_load(
        flow: float | None, base_tp: float | None, group: StormGroup
    ) -> tuple[float | None, float | None]:
        if flow is None or base_tp is None or not flow_known:
            return None, None
        days, storm_flow, base_flow = seasons
        unit = flow / usgs * LB_PER_CFS_UG_L_DAY
        return (
            unit * base_flow * base_tp * (DAYS - days),
            unit * storm_flow * c.storm_tp_ug_l[group] * days,
        )

    def rated_flow(site: str | None) -> float | None:
        if usgs is None or site not in c.ratings:
            return None
        return c.ratings[site].flow(usgs)

    stations = {}
    for name, station in STATIONS.items():
        tp = inputs.station_tp_ug_l.get(name)
        flow = usgs if name == "USGS" else rated_flow(station.rating)
        base, storm = split_load(flow, tp, station.storm_group)
        status = "computed"
        if tp is None:
            status = "not_monitored"
        elif base is None:
            status = "no_flow"
        elif name in inputs.backfilled_stations:
            status = "backfilled_tp"
        elif name in inputs.sparse_stations:
            status = "sparse_tp"
        stations[name] = StationLoad(
            station=name,
            flow_cfs=flow,
            base_tp_ug_l=tp,
            base_load_lb=base,
            storm_load_lb=storm,
            load_lb=_add(base, storm),
            status=status,
        )

    brundage_flow = rated_flow("BC Old Res")
    brundage_load = _add(*split_load(brundage_flow, inputs.brundage_tp_ug_l, "brundage"))
    # Brundage Creek reaches the river less what the hatchery takes in; the hatchery returns its own.
    brundage_net_flow = _minus(brundage_flow, inputs.brundage_intake_cfs)
    brundage_net_load = _minus(brundage_load, inputs.brundage_intake_load_lb)

    def reach(
        upstream: str,
        downstream: str,
        lateral: Mapping[str, tuple[float | None, float | None]] | None = None,
    ) -> ReachLoad:
        """``lateral``: side inflows as (flow, load). An unmonitored station's stays in the gain."""
        above, below, lateral = stations[upstream], stations[downstream], lateral or {}
        unknown = [n for n in lateral if n in stations and stations[n].status == "not_monitored"]
        known = [part for name, part in lateral.items() if name not in unknown]
        flow = _minus(below.flow_cfs, above.flow_cfs, *(part[0] for part in known))
        load = _minus(below.load_lb, above.load_lb, *(part[1] for part in known))
        tp = load / (flow * DAYS * LB_PER_CFS_UG_L_DAY) if load is not None and flow else None
        return ReachLoad(
            upstream=upstream,
            downstream=downstream,
            flow_cfs=flow,
            nonpoint_load_lb=load,
            nonpoint_tp_ug_l=tp,
            note=f"includes unmonitored {', '.join(unknown)}" if unknown else "",
        )

    def lateral(name: str) -> tuple[float | None, float | None]:
        return stations[name].flow_cfs, stations[name].load_lb

    reaches = [
        reach("M 665", "Reynolds"),
        reach("Reynolds", "Burnt Mill"),
        reach("Burnt Mill", "Stone"),
        reach(
            "Stone",
            "Vet's",
            {
                "Hatchery": (inputs.hatchery_flow_cfs, inputs.hatchery_load_lb),
                "Brundage Creek": (brundage_net_flow, brundage_net_load),
            },
        ),
        reach("Vet's", "Pioneer", {"Carter": lateral("Carter")}),
        reach("Pioneer", "USGS", {"Collison": lateral("Collison")}),
    ]

    river, branch = stations["USGS"].load_lb, stations["North Branch"].load_lb
    direct = None if usgs is None else c.direct_load.flow(usgs)
    needed = {
        "lost_fish_load_lb": inputs.lost_fish_load_lb,
        "atmospheric_load_lb": inputs.atmospheric_load_lb,
        "sediment_release_lb": inputs.sediment_release_lb,
        "lake_tp_ug_l": inputs.lake_tp_ug_l,
        "usgs_flow_cfs": usgs,
        "storm_days": inputs.storm_days,
        "storm_flow_cfs": inputs.storm_flow_cfs,
        "base_flow_cfs": inputs.base_flow_cfs,
        "station_tp_ug_l.USGS": inputs.station_tp_ug_l.get("USGS"),
        "station_tp_ug_l.North Branch": inputs.station_tp_ug_l.get("North Branch"),
    }
    missing = [name for name, value in needed.items() if value is None]
    total = _add(
        inputs.lost_fish_load_lb,
        direct,
        inputs.atmospheric_load_lb,
        inputs.sediment_release_lb,
        branch,
        river,
    )
    outflow, lake_tp = rated_flow("M22"), inputs.lake_tp_ug_l
    lake = LakeBudget(
        lake_tp_ug_l=lake_tp,
        direct_shoreline_load_lb=direct,
        atmospheric_load_lb=inputs.atmospheric_load_lb,
        sediment_release_lb=inputs.sediment_release_lb,
        lost_fish_load_lb=inputs.lost_fish_load_lb,
        north_branch_load_lb=branch,
        platte_river_load_lb=river,
        total_load_lb=total,
        total_load_kg=None if total is None else total * KG_PER_LB,
        outflow_cfs=outflow,
        net_groundwater_flow_cfs=_minus(outflow, stations["North Branch"].flow_cfs, usgs),
    )
    if outflow is not None and lake_tp:
        lake.outflow_load_lb = outflow * lake_tp * DAYS * OUTFLOW_LB_PER_CFS_UG_L_DAY
        if total is not None:
            lake.retained_fraction = (total - lake.outflow_load_lb) / total
            flushed_mg = lake_tp * outflow * M3_PER_DAY_PER_CFS * DAYS
            lake.loss_rate_m_yr = (total * MG_PER_LB - flushed_mg) / (lake_tp * LAKE_AREA_M2)

    gain = _minus(river, stations["Stone"].load_lb)
    nonpoint = _add(*(r.nonpoint_load_lb for r in reaches[3:]))
    return MassBalanceResult(
        year=inputs.year,
        status="partial" if missing else "complete",
        missing_inputs=missing,
        unmonitored_stations=[n for n, s in stations.items() if s.status == "not_monitored"],
        stations=stations,
        brundage_load_lb=brundage_load,
        hatchery_flow_cfs=inputs.hatchery_flow_cfs,
        hatchery_load_lb=inputs.hatchery_load_lb,
        reaches=reaches,
        lake=lake,
        total_tp_inputs_lb=gain,
        nps_inputs_lb=nonpoint,
        measured_load_lb=_minus(gain, nonpoint),
    )


def run_mass_balance(
    dataset: RemediatedDataset,
    years: Iterable[int] | None = None,
    station_tp_source: Literal["annual_averages", "samples"] = "annual_averages",
    coefficients: MassBalanceCoefficients | None = None,
) -> list[MassBalanceResult]:
    """Balance every year from 2013 on that has an Annual Averages row, or just ``years``."""
    c = coefficients or MassBalanceCoefficients.from_dataset(dataset)
    if years is None:
        years = (r.year for r in dataset.extract.annual_averages if r.year >= FIRST_YEAR)
    return [
        compute_mass_balance(MassBalanceInputs.from_dataset(dataset, year, station_tp_source), c)
        for year in sorted(years)
    ]


# --- Schematic ---------------------------------------------------------------------------------

LAKE, OUTLET = "Platte Lake", "M22"

# The order in which the portal lists the stations, headwater to outlet.
STATION_ORDER = (
    "M 665", "Reynolds", "Burnt Mill", "Stone", "Vet's", "Haze", "Carter", "Pioneer", "USGS",
    LAKE, OUTLET,
)  # fmt: skip

# Drawing position on a 1000 x 400 canvas: the river runs left to right at y = 200.
_LAYOUT: dict[str, tuple[int, int]] = {
    "M 665": (40, 200), "Reynolds": (130, 200), "Burnt Mill": (220, 200), "Stone": (310, 200),
    "Hatchery": (355, 320), "Vet's": (400, 200), "Haze": (490, 200), "Carter": (535, 320),
    "Pioneer": (580, 200), "Collison": (625, 320), "USGS": (670, 200), "North Branch": (760, 80),
    "Direct shoreline": (760, 320), "Atmosphere": (840, 60), "Lost fish": (840, 340),
    "Lake sediment": (900, 340), LAKE: (840, 200), OUTLET: (960, 200),
}  # fmt: skip


def build_subbasin_schematic(result: MassBalanceResult) -> dict[str, Any]:
    """Node and edge JSON for the interactive sub-basin drawing.

    Carter and Collison are drawn as side branches, because the balance treats them as tributaries
    that join the river above Pioneer and above the USGS gauge. Haze is on the river but has no flow
    rating, so it carries TP and no load. An edge's ``load_lb`` is what its upstream node delivers.
    """
    s, lake = result.stations, result.lake
    point_sources = {
        "Hatchery": result.hatchery_load_lb,
        "Direct shoreline": lake.direct_shoreline_load_lb,
        "Atmosphere": lake.atmospheric_load_lb,
        "Lost fish": lake.lost_fish_load_lb,
        "Lake sediment": lake.sediment_release_lb,
    }
    nodes = []
    for name, (x, y) in _LAYOUT.items():
        node: dict[str, Any] = {"id": name, "label": name, "x": x, "y": y}
        if name in s:
            station = s[name]
            node |= {
                "kind": "station",
                "status": station.status,
                "flow_cfs": station.flow_cfs,
                "tp_ug_l": station.base_tp_ug_l,
                "load_lb": station.load_lb,
            }
        elif name in point_sources:
            load = point_sources[name]
            node |= {
                "kind": "source",
                "status": "no_data" if load is None else "computed",
                "flow_cfs": result.hatchery_flow_cfs if name == "Hatchery" else None,
                "tp_ug_l": None,
                "load_lb": load,
            }
        else:
            load = lake.total_load_lb if name == LAKE else lake.outflow_load_lb
            node |= {
                "kind": "lake" if name == LAKE else "outlet",
                "status": "no_data" if load is None else "computed",
                "flow_cfs": lake.outflow_cfs,
                "tp_ug_l": lake.lake_tp_ug_l,
                "load_lb": load,
            }
        nodes.append(node)

    loads = {node["id"]: node["load_lb"] for node in nodes}
    links = [
        ("M 665", "Reynolds", "river"),
        ("Reynolds", "Burnt Mill", "river"),
        ("Burnt Mill", "Stone", "river"),
        ("Stone", "Vet's", "river"),
        ("Hatchery", "Vet's", "point_source"),
        ("Vet's", "Haze", "river"),
        ("Haze", "Pioneer", "river"),
        ("Carter", "Pioneer", "tributary"),
        ("Pioneer", "USGS", "river"),
        ("Collison", "USGS", "tributary"),
        ("USGS", LAKE, "river"),
        ("North Branch", LAKE, "tributary"),
        ("Direct shoreline", LAKE, "nonpoint"),
        ("Atmosphere", LAKE, "atmospheric"),
        ("Lost fish", LAKE, "point_source"),
        ("Lake sediment", LAKE, "internal"),
        (LAKE, OUTLET, "outflow"),
    ]
    return {
        "year": result.year,
        "status": result.status,
        "missing_inputs": result.missing_inputs,
        "load_unit": "lb/yr",
        "view_box": [0, 0, 1000, 400],
        "station_order": list(STATION_ORDER),
        "nodes": nodes,
        "edges": [
            {
                "id": f"{source}->{target}",
                "source": source,
                "target": target,
                "kind": kind,
                "load_lb": lake.outflow_load_lb if source == LAKE else loads[source],
            }
            for source, target, kind in links
        ],
        "reaches": [reach.model_dump(mode="json") for reach in result.reaches],
        "lake": lake.model_dump(mode="json"),
    }
