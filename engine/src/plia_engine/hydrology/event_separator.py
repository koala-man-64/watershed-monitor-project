"""Split river flow into storm and base flow, and route storm phosphorus samples.

Two interchangeable separators share one result type:

* ``canale``: the Flow-Rain-TP Comparison macro. A day is a storm day when its flow exceeds the mean
  of the preceding four days by a sensitivity percentage.
* ``eckhardt``: the recursive digital filter, which splits every day's flow instead of labelling it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, timedelta
from math import fsum
from statistics import fmean
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field, computed_field

from ..contracts import StreamChemistryRecord

#: One flow series: values in day order, or keyed by date. ``None`` marks a day without a reading.
Flows = Sequence[float | None] | Mapping[date, float | None]
Samples = Iterable[tuple[date, float]]

#: Last storm sample transcribed by hand into the Wet Weather TP sheet.
WET_WEATHER_SHEET_CUTOFF = date(2025, 6, 27)

#: The committee's storm rule: river flow more than this far above the mean of the four days before.
STORM_RISE_PCT = 14.0


class FlowRise(NamedTuple):
    """River flow on one day against the mean of the four days before it."""

    flow_cfs: float
    before_cfs: float

    @property
    def change_pct(self) -> float:
        return 100 * (self.flow_cfs / self.before_cfs - 1)

    @property
    def is_storm(self) -> bool:
        return self.flow_cfs > self.before_cfs * (1 + STORM_RISE_PCT / 100)


def flow_rise(flows: Mapping[date, float | None], day: date) -> FlowRise | None:
    """``None`` when the gauge has no reading for ``day``, or none for the four days before it.

    Without either there is no telling. ``separate_hydrograph_canale`` has to label every day, as the
    macro does, so it calls a day with nothing before it dry.
    """
    flow = flows.get(day)
    before = [q for i in range(1, 5) if (q := flows.get(day - timedelta(days=i))) is not None]
    return FlowRise(flow, fmean(before)) if flow is not None and before else None


class SeparatedDay(BaseModel):
    index: int  # 0-based position in the series
    day: date | None = None
    flow_cfs: float | None = None
    reference_cfs: float | None = None  # Canale: mean of the preceding days
    baseflow_cfs: float | None = None
    quickflow_cfs: float | None = None
    is_event: bool | None = None  # None: no flow reading, or a method that does not label days


class SeparatedSample(BaseModel):
    sample_date: date
    tp_ug_l: float
    flow_cfs: float | None = None
    quickflow_cfs: float | None = None
    is_event: bool | None = None  # None: the flow record does not cover this day


class HydrographSeparation(BaseModel):
    method: Literal["canale", "eckhardt"]
    parameters: dict[str, float]
    days: list[SeparatedDay]
    samples: list[SeparatedSample] = Field(default_factory=list)

    @computed_field
    @property
    def event_days(self) -> int | None:
        """Storm days, the macro's "Events" count."""
        labels = [d.is_event for d in self.days if d.is_event is not None]
        return sum(labels) if labels else None

    @computed_field
    @property
    def mean_event_flow_cfs(self) -> float | None:
        return _mean(d.flow_cfs for d in self.days if d.is_event)

    @computed_field
    @property
    def mean_base_flow_cfs(self) -> float | None:
        """Mean flow of the days that are not storm days, as the macro defines base flow."""
        return _mean(d.flow_cfs for d in self.days if d.is_event is False)

    @computed_field
    @property
    def baseflow_index(self) -> float | None:
        """Base flow volume over total flow volume."""
        total = fsum(d.flow_cfs for d in self.days if d.flow_cfs is not None)
        return (
            fsum(d.baseflow_cfs for d in self.days if d.baseflow_cfs is not None) / total
            if total
            else None
        )

    @computed_field
    @property
    def mean_event_tp_ug_l(self) -> float | None:
        return _mean(s.tp_ug_l for s in self.samples if s.is_event)

    @computed_field
    @property
    def mean_base_tp_ug_l(self) -> float | None:
        return _mean(s.tp_ug_l for s in self.samples if s.is_event is False)


def separate_hydrograph_canale(
    flows: Flows, sensitivity_pct: float = STORM_RISE_PCT, samples: Samples = ()
) -> HydrographSeparation:
    """Canale's 4-day backward moving average separator (Sheet19, "Find Events").

    ``flows`` is one run of days; the workbook runs one calendar year at a time. As in the macro, the
    first two days are their own reference and so can never be storm days, and the third and fourth
    use the two or three days available. ``quickflow_cfs`` is a storm day's flow above its reference.

    Every sample in ``samples`` comes back labelled. The macro stores stream samples from ``k = 0``
    but prints them from 1, so it loses the first stream sample of every year.
    """
    if sensitivity_pct <= 0:
        raise ValueError(f"sensitivity_pct must be greater than 0, got {sensitivity_pct}")
    series = _daily(flows)
    values = [flow for _, flow in series]
    days = []
    for i, (day, flow) in enumerate(series):
        if flow is None:
            days.append(SeparatedDay(index=i, day=day))
            continue
        preceding = [q for q in values[max(0, i - 4) : i] if q is not None] if i >= 2 else []
        reference = fmean(preceding) if preceding else flow
        is_event = flow > reference * (1 + sensitivity_pct / 100)
        quickflow = flow - reference if is_event else 0.0
        days.append(
            SeparatedDay(
                index=i,
                day=day,
                flow_cfs=flow,
                reference_cfs=reference,
                baseflow_cfs=flow - quickflow,
                quickflow_cfs=quickflow,
                is_event=is_event,
            )
        )
    return HydrographSeparation(
        method="canale",
        parameters={"sensitivity_pct": sensitivity_pct},
        days=days,
        samples=_label_samples(days, samples),
    )


def separate_hydrograph_eckhardt(
    flows: Flows, alpha: float = 0.925, bfi_max: float = 0.80, samples: Samples = ()
) -> HydrographSeparation:
    """Eckhardt (2005) recursive baseflow filter.

    ``b[t] = ((1 - bfi_max) * alpha * b[t-1] + (1 - alpha) * bfi_max * q[t]) / (1 - alpha * bfi_max)``
    capped at ``q[t]``. ``bfi_max = 0.80`` is Eckhardt's value for perennial streams on porous
    aquifers. The filter starts, and restarts after a gap, at its steady state ``bfi_max * q``.
    """
    if not (0 < alpha < 1 and 0 < bfi_max < 1):
        raise ValueError(f"alpha and bfi_max must be in (0, 1), got {alpha} and {bfi_max}")
    days, previous = [], None
    for i, (day, flow) in enumerate(_daily(flows)):
        if flow is None:
            previous = None
            days.append(SeparatedDay(index=i, day=day))
            continue
        if previous is None:
            base = bfi_max * flow
        else:
            numerator = (1 - bfi_max) * alpha * previous + (1 - alpha) * bfi_max * flow
            base = min(flow, numerator / (1 - alpha * bfi_max))
        previous = base
        days.append(
            SeparatedDay(
                index=i, day=day, flow_cfs=flow, baseflow_cfs=base, quickflow_cfs=flow - base
            )
        )
    return HydrographSeparation(
        method="eckhardt",
        parameters={"alpha": alpha, "bfi_max": bfi_max},
        days=days,
        samples=_label_samples(days, samples),
    )


_SEPARATORS: dict[str, Callable[..., HydrographSeparation]] = {
    "canale": separate_hydrograph_canale,
    "eckhardt": separate_hydrograph_eckhardt,
}


def separate_hydrograph(
    flows: Flows, method: Literal["canale", "eckhardt"] = "canale", **options: Any
) -> HydrographSeparation:
    """Run the separator called ``method``: the switch behind a method toggle."""
    try:
        separator = _SEPARATORS[method]
    except KeyError:
        raise ValueError(f"method must be one of {sorted(_SEPARATORS)}, got {method!r}") from None
    return separator(flows, **options)


def _daily(flows: Flows) -> list[tuple[date | None, float | None]]:
    """The series as consecutive days; dated input gets a ``None`` for each day it skips."""
    if not isinstance(flows, Mapping):
        series = [(None, flow) for flow in flows]
    elif flows:
        first, last = min(flows), max(flows)
        span = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        series = [(day, flows.get(day)) for day in span]
    else:
        series = []
    if any(flow is not None and flow < 0 for _, flow in series):
        raise ValueError("flows must not be negative")
    return series


def _label_samples(days: list[SeparatedDay], samples: Samples) -> list[SeparatedSample]:
    samples = list(samples)
    by_date = {d.day: d for d in days if d.day is not None}
    if samples and days and not by_date:
        raise ValueError("samples can only be matched to flows that are keyed by date")
    uncovered = SeparatedDay(index=-1)
    return [
        SeparatedSample(
            sample_date=day,
            tp_ug_l=tp,
            **by_date.get(day, uncovered).model_dump(
                include={"flow_cfs", "quickflow_cfs", "is_event"}
            ),
        )
        for day, tp in samples
    ]


# --- Storm samples -----------------------------------------------------------------------------


class StormSample(BaseModel):
    site: str
    sample_date: date
    tp_ug_l: float
    flow_cfs: float | None = None
    #: Whether the river was in storm flow that day. A high result without one needs another cause.
    is_event: bool | None = None  # None: the flow record cannot tell
    source_ref: str = ""


class SiteEventMean(BaseModel):
    site: str
    n_samples: int
    event_mean_ug_l: float
    peak_ug_l: float
    basis: Literal["flow_weighted", "arithmetic"]


class StormEvent(BaseModel):
    start_date: date
    end_date: date
    sites: list[SiteEventMean]


class StormRouting(BaseModel):
    threshold_ug_l: float
    samples: list[StormSample]
    events: list[StormEvent]
    routine_samples: int  # dated results at or below the threshold
    samples_after_sheet_cutoff: int
    sheet_cutoff: date = WET_WEATHER_SHEET_CUTOFF


def route_storm_samples(
    stream_chemistry: Iterable[StreamChemistryRecord],
    threshold_ug_l: float = 25.0,
    *,
    flows: Mapping[date, float | None] | None = None,
    max_gap_days: int = 2,
) -> StormRouting:
    """Pick out stream samples above ``threshold_ug_l`` and summarize them by storm.

    This replaces copying samples into Wet Weather TP by hand, which stopped at 2025-06-27. Samples
    no more than ``max_gap_days`` apart, at any site, belong to one event. A site's event mean
    concentration is flow-weighted when ``flows`` has a daily mean for all of its samples in that
    event, and otherwise the plain mean; ``basis`` says which.
    """
    flows = flows or {}
    storm, routine = [], 0
    for r in stream_chemistry:
        if r.sample_date is None or r.tp_ug_l is None:
            continue
        if r.tp_ug_l <= threshold_ug_l:
            routine += 1
            continue
        rise = flow_rise(flows, r.sample_date)
        storm.append(
            StormSample(
                site=r.site,
                sample_date=r.sample_date,
                tp_ug_l=r.tp_ug_l,
                flow_cfs=flows.get(r.sample_date),
                is_event=rise.is_storm if rise else None,
                source_ref=r.source_ref,
            )
        )
    storm.sort(key=lambda s: (s.sample_date, s.site))
    groups: list[list[StormSample]] = []
    for sample in storm:
        if groups and (sample.sample_date - groups[-1][-1].sample_date).days <= max_gap_days:
            groups[-1].append(sample)
        else:
            groups.append([sample])
    return StormRouting(
        threshold_ug_l=threshold_ug_l,
        samples=storm,
        events=[_storm_event(group) for group in groups],
        routine_samples=routine,
        samples_after_sheet_cutoff=sum(s.sample_date > WET_WEATHER_SHEET_CUTOFF for s in storm),
    )


def _storm_event(samples: list[StormSample]) -> StormEvent:
    by_site: dict[str, list[StormSample]] = {}
    for sample in samples:
        by_site.setdefault(sample.site, []).append(sample)
    means = []
    for site, taken in sorted(by_site.items()):
        weighted = all(s.flow_cfs for s in taken)
        weights = [s.flow_cfs if weighted else 1.0 for s in taken]
        load = fsum(s.tp_ug_l * w for s, w in zip(taken, weights, strict=True))
        means.append(
            SiteEventMean(
                site=site,
                n_samples=len(taken),
                event_mean_ug_l=load / fsum(weights),
                peak_ug_l=max(s.tp_ug_l for s in taken),
                basis="flow_weighted" if weighted else "arithmetic",
            )
        )
    return StormEvent(
        start_date=samples[0].sample_date, end_date=samples[-1].sample_date, sites=means
    )


def _mean(values: Iterable[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return fmean(present) if present else None
