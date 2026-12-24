"""Every figure a release brief may state, computed from the remediated dataset.

``release_facts.json`` is the only input of the brief generator and the only reference of the
citation verifier. Rows are keyed, not listed, so a dotted path such as
``warning_table.haze_tp.last_value`` keeps meaning the same thing from one release to the next.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from statistics import fmean, stdev
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from ..contracts import RemediatedDataset, WarningEntry
from ..db.seed import MAIN_RIVER, STATIONS, site_label
from ..hydrology import STORM_RISE_PCT, FlowRise, flow_rise
from ..remediate.rules import FLAG_CROSS_SITE_DUPLICATE
from ..trends.analytics import interpolated_attainment
from ..trends.series import SAMPLING_SITE, Observation, lake_menu_series, stream_tp_series

SCHEMA_VERSION = "1.1.0"
ATTAINMENT_TARGET_PCT = 95.0
ATTAINMENT_WINDOW_DAYS = 365

#: Sites are visited about monthly, so this is roughly two missed visits.
STALE_AFTER_DAYS = 60

#: Where the workbook's own threshold ranges for Stone, Vet's, Haze, Secchi and the lake probe start.
#: Rows inserted since then have moved some of its mean ranges away from its SD ranges; here every
#: metric uses this one start date for both.
BASELINE_START = date(2016, 1, 1)
MIN_BASELINE_VALUES = 3
LIMITED_BASELINE_VALUES = 10

#: The main river from upstream to downstream, then the North Branch.
MAIN_RIVER_SITES = tuple(s.site for s in STATIONS if s.reach == MAIN_RIVER)
RIVER_PATH = (*MAIN_RIVER_SITES, "Dead")
NOTABLE_CHANGES = 5

Status = Literal["normal", "yellow", "red", "stale", "unknown"]
_SEVERITY = {"red": 0, "yellow": 1}


class Metric(NamedTuple):
    key: str
    label: str  # how the brief names it; unique, and what the verifier ties figures to
    parameter: str
    unit: str
    lower_is_worse: bool = False
    site: str | None = None  # stream stations only: the key in the data


LAKE_METRICS = (
    Metric("lake_tp", "Lake TP", "vol_wt_tp", "ug/L"),
    Metric("secchi", "Secchi depth", "secchi_ft", "ft", lower_is_worse=True),
    Metric("surface_temp", "Surface temperature", "sur_temp_f", "F"),
    Metric("bottom_temp", "Bottom temperature", "bot_temp_f", "F"),
    Metric("bottom_oxygen", "Bottom oxygen", "bot_do_mg_l", "mg/L", lower_is_worse=True),
)
#: The eight Main Menu streams in menu order, the upper watershed, then sites the menu leaves out.
STREAM_SITES = (
    "Stone",
    "Vet's",
    "Haze",
    "Carter",
    "Pioneer",
    "USGS",
    "Collison",
    "Dead",
    "M 665",
    "Reynolds",
    "Burnt Mill",
    "Ind Hill",
    "Bilxer Creek",
)


# --- Typed layout of release_facts.json --------------------------------------------------------


class Facts(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ThresholdBand(Facts):
    """Mean plus 1 SD (yellow) and 2 SD (red); minus where a lower value is worse."""

    months: list[int] | None = None  # None: all year
    n_values: int
    limited_baseline: bool
    mean: float | None = None
    sd: float | None = None
    yellow: float | None = None  # None: too few values, or a limit no reading could reach
    red: float | None = None
    status: Status = "unknown"


class LakeReading(Facts):
    label: str
    value: float
    unit: str
    sample_date: date


class MainMenuThresholds(Facts):
    yellow: float | None
    red: float | None
    status: Status


class RiverFlow(Facts):
    """The Platte River at the USGS gauge on the day of a sample."""

    flow_cfs: float
    before_cfs: float  # mean of the four days before
    change_pct: float
    storm_rise_pct: float = STORM_RISE_PCT  # more than this makes it a storm day
    is_storm: bool


class WarningRow(Facts):
    label: str
    site: str | None = None  # the stream station's key in the data; None for a lake metric
    parameter: str
    unit: str
    lower_is_worse: bool
    last_value: float
    last_date: date
    previous_value: float | None = None
    previous_date: date | None = None
    change: float | None = None
    status: Status
    status_basis: Literal["main_menu", "all_year"]
    is_stale: bool
    days_since_sample: int  # relative to the release date
    quarantined: bool  # latest value is a cross-site duplicate awaiting review
    baseline_start: date = BASELINE_START
    main_menu: MainMenuThresholds | None = None
    all_year: ThresholdBand
    seasonal_quarter: ThresholdBand
    seasonal_month_window: ThresholdBand
    river_flow: RiverFlow | None = None  # None: a lake metric, or a day the gauge cannot judge
    source_ref: str = ""


class PivotalSample(Facts):
    """The one sample that attainment depends on most, and what the figure is without it."""

    sample_date: date
    value: float
    days_attaining_without: int
    pct_days_attaining_without: float


class Attainment(Facts):
    window_start: date
    window_end: date
    window_days: int
    days_attaining: int
    days_exceeding: int
    pct_days_attaining: float
    limit_ug_l: float
    n_samples: int
    n_samples_attaining: int
    target_pct: float
    meets_target: bool
    shortfall_pct_points: float
    pivotal_sample: PivotalSample | None = None  # None: leaving any one out changes nothing


class RiverStation(Facts):
    label: str
    site: str
    #: False for Dead, on the North Branch: the mass balance adds its load to that of USGS.
    on_main_river: bool
    sampled: bool
    tp_ug_l: float | None = None
    quarantined: bool = False
    identical_to: list[str] = Field(default_factory=list)
    upstream: str | None = None
    #: None when either end is missing or quarantined: the difference would not be real.
    change_from_upstream: float | None = None


class RiverSnapshot(Facts):
    sample_date: date
    flow: RiverFlow | None = None
    path: list[str]
    stations: dict[str, RiverStation]
    largest_rise_at: str | None = None  # key into stations


class NotableChange(Facts):
    label: str
    metric: str  # key into warning_table
    previous_value: float
    previous_date: date
    last_value: float
    last_date: date
    change: float
    change_in_sd: float


class Correction(Facts):
    defect_id: str
    title: str
    action: str
    affected_count: int
    requires_bcd_review: bool


class QuarantineGroup(Facts):
    sample_date: date
    sites: list[str]
    tp_ug_l: float


class Corrections(Facts):
    total_defects: int
    total_affected_records: int
    quarantined_count: int  # groups of identical results
    quarantined_record_count: int
    count_by_action: dict[str, int]
    entries: dict[str, Correction]
    quarantined: list[QuarantineGroup]


class ReleaseFacts(Facts):
    schema_version: str = SCHEMA_VERSION
    dataset_version: str
    source_filename: str
    source_sha256: str
    generated_at: datetime
    release_date: date  # latest lake or stream sample
    stale_after_days: int = STALE_AFTER_DAYS
    attainment: Attainment | None
    latest_lake: dict[str, LakeReading]
    warning_table: dict[str, WarningRow]
    warning_order: list[str]
    exceedances: list[str]  # keys into warning_table with status yellow or red, worst first
    seasonal_only_exceedances: list[str]  # normal by status, but high for this quarter of the year
    stale: list[str]  # keys into warning_table
    river: RiverSnapshot
    notable_changes: list[NotableChange]
    corrections: Corrections


# --- Builder -----------------------------------------------------------------------------------


def build_release_facts(dataset: RemediatedDataset) -> dict[str, Any]:
    """``release_facts.json`` as plain JSON types. Same dataset in, same facts out."""
    streams, menu_series = stream_tp_series(dataset), lake_menu_series(dataset)
    lake = {metric.key: menu_series[metric.parameter] for metric in LAKE_METRICS}
    sampled = [*lake["lake_tp"], *lake["secchi"], *(o for site in streams.values() for o in site)]
    if not sampled:
        raise ValueError("The dataset has no dated lake or stream samples to report on")
    release_date = max(o.day for o in sampled)

    flows = {r.record_date: r.usgs_flow_cfs for r in dataset.extract.flow_rain}
    menu = {_menu_key(w): w for w in dataset.extract.warnings}
    metrics = [(m, lake[m.key]) for m in LAKE_METRICS]
    unlisted = sorted(streams.keys() - set(STREAM_SITES))  # a new site must not go unreported
    metrics += [(_stream_metric(s), streams.get(s, [])) for s in (*STREAM_SITES, *unlisted)]
    table = {
        metric.key: _warning_row(metric, series, menu.get(metric.key), release_date, flows)
        for metric, series in metrics
        if series
    }
    facts = ReleaseFacts(
        dataset_version=dataset.correction_log.dataset_version,
        source_filename=dataset.correction_log.source_filename,
        source_sha256=dataset.correction_log.source_sha256,
        generated_at=dataset.correction_log.generated_at,
        release_date=release_date,
        attainment=_attainment(lake["lake_tp"]),
        latest_lake={
            m.key: LakeReading(
                label=m.label,
                value=lake[m.key][-1].value,
                unit=m.unit,
                sample_date=lake[m.key][-1].day,
            )
            for m in LAKE_METRICS
            if lake[m.key]
        },
        warning_table=table,
        warning_order=list(table),
        exceedances=sorted(
            (key for key, row in table.items() if row.status in _SEVERITY),
            key=lambda key: _SEVERITY[table[key].status],
        ),
        seasonal_only_exceedances=[
            key
            for key, row in table.items()
            if row.status == "normal" and row.seasonal_quarter.status in _SEVERITY
        ],
        stale=[key for key, row in table.items() if row.is_stale],
        river=_river_snapshot(streams, _river_date(streams, release_date), flows),
        notable_changes=_notable_changes(table),
        corrections=_corrections(dataset),
    )
    return facts.model_dump(mode="json")


def fact_key(name: str) -> str:
    """``"M 665"`` -> ``"m_665"``: safe between the dots of a citation path."""
    return re.sub(r"[^a-z0-9]+", "_", name.replace("'", "").lower()).strip("_")


def _stream_metric(site: str) -> Metric:
    return Metric(f"{fact_key(site)}_tp", site_label(site), "tp", "ug/L", site=site)


def _river_flow(rise: FlowRise | None) -> RiverFlow | None:
    if rise is None:
        return None
    return RiverFlow(**rise._asdict(), change_pct=rise.change_pct, is_storm=rise.is_storm)


def _menu_key(warning: WarningEntry) -> str:
    for metric in LAKE_METRICS:
        if warning.parameter == metric.parameter:
            return metric.key
    return _stream_metric(SAMPLING_SITE.get(warning.site, warning.site)).key


# --- Attainment --------------------------------------------------------------------------------


def _attainment(lake_tp: Sequence[Observation]) -> Attainment | None:
    """The year that ends on the latest lake sample."""
    if not lake_tp:
        return None
    end = lake_tp[-1].day
    start = end - timedelta(days=ATTAINMENT_WINDOW_DAYS - 1)
    result = interpolated_attainment(lake_tp, start, end)
    pct, limit = result["pct_days_attaining"], result["limit_ug_l"]
    return Attainment(
        **result,
        n_samples_attaining=sum(start <= o.day and o.value <= limit for o in lake_tp),
        target_pct=ATTAINMENT_TARGET_PCT,
        meets_target=pct >= ATTAINMENT_TARGET_PCT,
        shortfall_pct_points=max(0.0, ATTAINMENT_TARGET_PCT - pct),
        pivotal_sample=_pivotal_sample(lake_tp, start, end, result),
    )


def _pivotal_sample(
    lake_tp: Sequence[Observation], start: date, end: date, result: dict[str, Any]
) -> PivotalSample | None:
    """Leave each sample out in turn and keep the one that moves attainment furthest.

    Most days are interpolated, so one sample taken alone in a long gap can decide months of them.
    The latest sample is not tried: the period is defined by it.
    """
    pivotal, furthest = None, 0
    for index, sample in enumerate(lake_tp[:-1]):
        # A sample can only reach days next to it, so older ones than the last before ``start`` do
        # not matter.
        if lake_tp[index + 1].day < start:
            continue
        without = interpolated_attainment([*lake_tp[:index], *lake_tp[index + 1 :]], start, end)
        if without["window_days"] != result["window_days"]:
            continue  # the record would start later, which is a different period
        moved = abs(without["days_attaining"] - result["days_attaining"])
        if moved > furthest:
            furthest = moved
            pivotal = PivotalSample(
                sample_date=sample.day,
                value=sample.value,
                days_attaining_without=without["days_attaining"],
                pct_days_attaining_without=without["pct_days_attaining"],
            )
    return pivotal


# --- Warning table -----------------------------------------------------------------------------


def _warning_row(
    metric: Metric,
    series: list[Observation],
    menu: WarningEntry | None,
    release_date: date,
    flows: Mapping[date, float | None],
) -> WarningRow:
    last = series[-1]
    previous = series[-2] if len(series) > 1 else None
    baseline = [o for o in series if o.day >= BASELINE_START and not o.quarantined]

    def band(months: list[int] | None) -> ThresholdBand:
        values = [o.value for o in baseline if months is None or o.day.month in months]
        return _threshold_band(values, months, last.value, metric.lower_is_worse)

    month = last.day.month
    first_of_quarter = 3 * ((month - 1) // 3) + 1
    all_year = band(None)
    main_menu = None
    if menu is not None:
        limits = (menu.yellow_threshold, menu.red_threshold)
        main_menu = MainMenuThresholds(
            yellow=limits[0],
            red=limits[1],
            status=_status(last.value, *limits, metric.lower_is_worse),
        )
    days_since = (release_date - last.day).days
    is_stale = days_since > STALE_AFTER_DAYS
    # The committee's own limits decide where they exist; the rest use the same rule, all year.
    current = main_menu or all_year
    return WarningRow(
        label=metric.label,
        site=metric.site,
        parameter=metric.parameter,
        unit=metric.unit,
        lower_is_worse=metric.lower_is_worse,
        last_value=last.value,
        last_date=last.day,
        previous_value=previous.value if previous else None,
        previous_date=previous.day if previous else None,
        change=last.value - previous.value if previous else None,
        status="stale" if is_stale else current.status,
        status_basis="main_menu" if main_menu else "all_year",
        is_stale=is_stale,
        days_since_sample=days_since,
        quarantined=last.quarantined,
        main_menu=main_menu,
        all_year=all_year,
        seasonal_quarter=band([first_of_quarter + i for i in range(3)]),
        seasonal_month_window=band([(month - 2 + i) % 12 + 1 for i in range(3)]),
        river_flow=_river_flow(flow_rise(flows, last.day)) if metric.site else None,
        source_ref=last.source_ref,
    )


def _threshold_band(
    values: list[float], months: list[int] | None, latest: float, lower_is_worse: bool
) -> ThresholdBand:
    limited = len(values) < LIMITED_BASELINE_VALUES
    if len(values) < MIN_BASELINE_VALUES:
        return ThresholdBand(months=months, n_values=len(values), limited_baseline=limited)
    mean, sd = fmean(values), stdev(values)
    sign = -1 if lower_is_worse else 1
    # Depth and oxygen cannot fall below 0, so a limit there would never be crossed.
    yellow, red = (
        limit if limit > 0 else None for limit in (mean + sign * sd, mean + sign * 2 * sd)
    )
    return ThresholdBand(
        months=months,
        n_values=len(values),
        limited_baseline=limited,
        mean=mean,
        sd=sd,
        yellow=yellow,
        red=red,
        status=_status(latest, yellow, red, lower_is_worse),
    )


def _status(value: float, yellow: float | None, red: float | None, lower_is_worse: bool) -> Status:
    """The Main Menu's colours. A value exactly on a limit has reached it."""
    if yellow is None:
        return "unknown"

    def reached(limit: float | None) -> bool:
        return limit is not None and (value <= limit if lower_is_worse else value >= limit)

    return "red" if reached(red) else "yellow" if reached(yellow) else "normal"


def _notable_changes(table: dict[str, WarningRow]) -> list[NotableChange]:
    """Largest moves since the previous sample, each measured against that metric's own spread."""
    changes = [
        NotableChange(
            label=row.label,
            metric=key,
            previous_value=row.previous_value,
            previous_date=row.previous_date,
            last_value=row.last_value,
            last_date=row.last_date,
            change=row.change,
            change_in_sd=row.change / row.all_year.sd,
        )
        for key, row in table.items()
        if row.change is not None and row.all_year.sd and not row.is_stale and not row.quarantined
    ]
    return sorted(changes, key=lambda c: -abs(c.change_in_sd))[:NOTABLE_CHANGES]


# --- River profile -----------------------------------------------------------------------------


def _river_date(streams: dict[str, list[Observation]], release_date: date) -> date:
    """The latest day the river was sampled. The lake is sometimes visited on another day."""
    return max(
        (series[-1].day for site in RIVER_PATH if (series := streams.get(site))),
        default=release_date,
    )


def _river_snapshot(
    streams: dict[str, list[Observation]],
    day: date,
    flows: Mapping[date, float | None],
) -> RiverSnapshot:
    """Total phosphorus along the river on one day."""
    on_date = {
        site: next((o for o in streams.get(site, []) if o.day == day), None) for site in RIVER_PATH
    }
    # Ask every site, not just the river path: the twin of a duplicate may sit on a tributary.
    twins = {
        site: [o.value for o in series if o.day == day and o.quarantined]
        for site, series in streams.items()
    }
    stations: dict[str, RiverStation] = {}
    upstream: str | None = None
    for site in RIVER_PATH:
        found = on_date[site]
        upstream = upstream if site in MAIN_RIVER_SITES else None
        above = on_date[upstream] if upstream else None
        comparable = found and above and not found.quarantined and not above.quarantined
        quarantined = found is not None and found.quarantined
        stations[fact_key(site)] = RiverStation(
            label=site_label(site),
            site=site,
            on_main_river=site in MAIN_RIVER_SITES,
            sampled=found is not None,
            tp_ug_l=found.value if found else None,
            quarantined=quarantined,
            identical_to=[
                site_label(other)
                for other, values in twins.items()
                if quarantined
                and other != site
                and any(abs(v - found.value) < 1e-9 for v in values)
            ],
            upstream=site_label(upstream) if upstream else None,
            change_from_upstream=found.value - above.value if comparable else None,
        )
        upstream = site
    rises = {
        key: s.change_from_upstream
        for key, s in stations.items()
        if (s.change_from_upstream or 0) > 0
    }
    return RiverSnapshot(
        sample_date=day,
        flow=_river_flow(flow_rise(flows, day)),
        path=[site_label(site) for site in RIVER_PATH],
        stations=stations,
        largest_rise_at=max(rises, key=rises.__getitem__) if rises else None,
    )


# --- Corrections -------------------------------------------------------------------------------


def _corrections(dataset: RemediatedDataset) -> Corrections:
    log = dataset.correction_log
    return Corrections(
        total_defects=log.total_defects,
        total_affected_records=log.total_affected_records,
        quarantined_count=len(dataset.quarantined_records),
        quarantined_record_count=sum(
            FLAG_CROSS_SITE_DUPLICATE in r.flags for r in dataset.extract.stream_chemistry
        ),
        count_by_action=dict(sorted(Counter(e.action for e in log.entries).items())),
        entries={
            fact_key(e.defect_id): Correction(
                defect_id=e.defect_id,
                title=e.title,
                action=e.action,
                affected_count=e.affected_count,
                requires_bcd_review=e.requires_bcd_review,
            )
            for e in log.entries
        },
        quarantined=[
            QuarantineGroup(
                sample_date=q["sample_date"],
                sites=[site_label(site) for site in q["sites"]],
                tp_ug_l=q["tp_ug_l"],
            )
            for q in dataset.quarantined_records
        ],
    )
