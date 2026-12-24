"""Groundwater share of stream water, and dry-weather phosphorus release from low-oxygen wetlands.

**Mixing.** Every probe reading is treated as a blend of two waters, groundwater and surface water,
and the groundwater fraction ``f`` is the weighted least-squares fit to two tracers::

    tracer = f * groundwater + (1 - f) * surface

* Groundwater comes from the station whose temperature changes least over the year, the mark of a
  spring-fed creek (Carter in this record): its 90th-percentile conductivity and mean temperature.
* Surface water is what the upstream lakes send down the river: the median conductivity at M 665,
  the headwater station, with Platte Lake's surface temperature around the sampling day.
  ``surface_source="platte_lake"`` uses Platte Lake's conductivity instead. That end-member is
  saltier than M 665, Reynolds and most North Branch readings, so it cannot explain them.

Conductivity is nearly conservative. Temperature is not: a stream trades heat with the air, so it
gets a wider error and mostly acts as a check (``tracer_gap``). In spring and autumn both waters
have the same temperature and it carries no information at all.

**Redox.** Iron-bound phosphorus dissolves where oxygen runs out. In a stream that shows as low
oxygen and high phosphorus together, without the dilution or runoff of a storm. A record needs all
four signs; days without a gauge reading are kept but marked ``flow_unverified``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from math import exp, sqrt
from statistics import fmean, median, stdev
from typing import Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from ..contracts import FlowRainRecord, RemediatedDataset, StreamProbeRecord
from ..db.seed import site_label
from .fdr import CONDUCTIVITY_OUTLIER_FLAG, DUPLICATE_FLAG

HEADWATER_STATION = "M 665"
MIN_READINGS = 10


class MixingSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    surface_source: Literal["headwater", "platte_lake"] = "headwater"
    # One-sigma uncertainty of the mixing line for each tracer.
    conductivity_sigma_us_cm: float = Field(default=15.0, gt=0)
    temperature_sigma_f: float = Field(default=8.0, gt=0)
    min_groundwater_readings: int = 50
    lake_profile_max_gap_days: int = 21
    valid_range: tuple[float, float] = (-0.1, 1.1)
    disagreement_limit: float = 0.5


class RedoxSettings(BaseModel):
    """Oxygen limits are absolute; phosphorus and conductivity are judged against the station."""

    model_config = ConfigDict(frozen=True)

    low_do_mg_l: float = 7.0  # Michigan minimum for coldwater streams
    low_saturation_pct: float = 80.0
    tp_quantile: float = 0.75
    stable_cond_quantile: float = 0.25
    high_cond_quantile: float = 0.75
    storm_rise_pct: float = 13.0  # the workbook's event sensitivity
    storm_lookback_days: int = 1


class EndMember(BaseModel):
    conductivity_us_cm: float
    temperature_f: float | None = Field(
        default=None, description="None: varies by day; see each record."
    )
    source: str


class MixingRecord(BaseModel):
    site: str
    sample_date: date
    conductivity_us_cm: float
    temperature_f: float | None
    surface_temperature_f: float | None
    groundwater_fraction: float = Field(description="Fitted value, limited to 0-1.")
    surface_fraction: float
    raw_groundwater_fraction: float
    standard_error: float
    fraction_from_conductivity: float
    fraction_from_temperature: float | None = None
    tracer_gap: float | None = Field(
        default=None, description="Conductivity fraction minus temperature fraction."
    )
    flags: list[str] = Field(default_factory=list)


class SiteMixing(BaseModel):
    site: str
    n: int
    median_groundwater_fraction: float
    outside_mixing_line: int = Field(description="Readings that no blend of the two can explain.")


class RedoxAnomaly(BaseModel):
    site: str
    sample_date: date
    do_mg_l: float
    do_saturation_pct: float | None
    tp_ug_l: float
    site_tp_threshold_ug_l: float
    conductivity_us_cm: float
    conductivity_state: Literal["stable", "high"]
    temperature_f: float | None
    usgs_flow_cfs: float | None
    status: Literal["confirmed_dry_weather", "flow_unverified"]
    groundwater_fraction: float | None = None
    source_refs: list[str] = Field(default_factory=list)
    summary: str


class MixingRedoxAnalysis(BaseModel):
    groundwater: EndMember
    surface: EndMember
    mixing_settings: MixingSettings
    redox_settings: RedoxSettings
    mixing: list[MixingRecord]
    mixing_by_site: list[SiteMixing]
    readings_screened: int = Field(description="Days with oxygen, TP and conductivity.")
    anomalies: list[RedoxAnomaly]


def oxygen_saturation_mg_l(temperature_f: float) -> float:
    """Oxygen in fresh water at sea level (Benson and Krause 1984, APHA 4500-O).

    Platte Lake lies near 180 m, where saturation is about 2 % lower, so percentages are slightly
    low.
    """
    kelvin = (temperature_f - 32) / 1.8 + 273.15
    return exp(
        -139.34411
        + 1.575701e5 / kelvin
        - 6.642308e7 / kelvin**2
        + 1.243800e10 / kelvin**3
        - 8.621949e11 / kelvin**4
    )


def storm_days(
    flow_rain: Iterable[FlowRainRecord], rise_pct: float = RedoxSettings().storm_rise_pct
) -> dict[date, bool]:
    """Whether each gauged day is a storm day; days without a gauge reading are absent.

    The workbook's rule: flow exceeds the mean of the four days before it by the sensitivity.
    """
    flows = {r.record_date: r.usgs_flow_cfs for r in flow_rain if r.usgs_flow_cfs}
    storms = {}
    for day, flow in flows.items():
        before = [
            flows[earlier] for i in range(1, 5) if (earlier := day - timedelta(days=i)) in flows
        ]
        storms[day] = bool(before) and flow > fmean(before) * (1 + rise_pct / 100)
    return storms


def _usable_conductivity(record: StreamProbeRecord) -> float | None:
    value = record.cond_us_cm
    if value is None or value <= 0 or CONDUCTIVITY_OUTLIER_FLAG in record.flags:
        return None
    return value


def groundwater_end_member(
    probes: Iterable[StreamProbeRecord],
    min_readings: int = MixingSettings().min_groundwater_readings,
) -> EndMember:
    """Conductivity and temperature of the station with the steadiest temperature."""
    by_site = defaultdict(list)
    for r in probes:
        if r.temp_f is not None and (conductivity := _usable_conductivity(r)) is not None:
            by_site[r.site].append((r.temp_f, conductivity))
    spreads = {
        site: stdev(temp for temp, _ in rows)
        for site, rows in by_site.items()
        if len(rows) >= max(2, min_readings)
    }
    if not spreads:
        raise ValueError(f"no station has {min_readings} readings of temperature and conductivity")
    site = min(spreads, key=lambda name: (spreads[name], name))
    temperatures, conductivities = zip(*by_site[site], strict=True)
    return EndMember(
        conductivity_us_cm=float(np.quantile(conductivities, 0.9)),
        temperature_f=fmean(temperatures),
        source=f"{site}: 90th-percentile conductivity, mean temperature ({len(temperatures)} days)",
    )


def _lake_surface(dataset: RemediatedDataset) -> dict[date, tuple[float | None, float | None]]:
    """Surface temperature and conductivity of Platte Lake per profile."""
    return {
        r.sample_date: (r.temp_f, r.cond_us_cm if r.cond_us_cm and r.cond_us_cm > 0 else None)
        for r in dataset.extract.lake_probe
        if r.depth_ft == 0
    }


def _nearest(day: date, series: Mapping[date, float], max_gap_days: int) -> float | None:
    if not series:
        return None
    closest = min(series, key=lambda other: (abs((other - day).days), other))
    return series[closest] if abs((closest - day).days) <= max_gap_days else None


def _mix(
    record: StreamProbeRecord,
    groundwater: EndMember,
    surface_conductivity: float,
    surface_temperature: float | None,
    settings: MixingSettings,
) -> MixingRecord:
    # Per tracer: (observed - surface, groundwater - surface), both in units of its uncertainty.
    span_c = (
        groundwater.conductivity_us_cm - surface_conductivity
    ) / settings.conductivity_sigma_us_cm
    excess_c = (record.cond_us_cm - surface_conductivity) / settings.conductivity_sigma_us_cm
    tracers = [(excess_c, span_c)]
    flags = []
    from_temperature = None
    if record.temp_f is None or surface_temperature is None:
        flags.append("conductivity_only")
    else:
        span_t = (groundwater.temperature_f - surface_temperature) / settings.temperature_sigma_f
        excess_t = (record.temp_f - surface_temperature) / settings.temperature_sigma_f
        tracers.append((excess_t, span_t))
        if abs(span_t) < 1:
            flags.append("temperature_uninformative")
        else:
            from_temperature = excess_t / span_t
    information = sum(span**2 for _, span in tracers)
    raw = sum(excess * span for excess, span in tracers) / information
    from_conductivity = excess_c / span_c
    gap = None if from_temperature is None else from_conductivity - from_temperature
    low, high = settings.valid_range
    if not low <= raw <= high:
        flags.append("outside_mixing_line")
    if gap is not None and abs(gap) > settings.disagreement_limit:
        flags.append("tracers_disagree")
    fraction = min(1.0, max(0.0, raw))
    return MixingRecord(
        site=record.site,
        sample_date=record.sample_date,
        conductivity_us_cm=record.cond_us_cm,
        temperature_f=record.temp_f,
        surface_temperature_f=surface_temperature,
        groundwater_fraction=fraction,
        surface_fraction=1 - fraction,
        raw_groundwater_fraction=raw,
        standard_error=1 / sqrt(information),
        fraction_from_conductivity=from_conductivity,
        fraction_from_temperature=from_temperature,
        tracer_gap=gap,
        flags=flags,
    )


def _mixing(
    dataset: RemediatedDataset, settings: MixingSettings
) -> tuple[EndMember, EndMember, list[MixingRecord]]:
    probes = dataset.extract.stream_probe
    groundwater = groundwater_end_member(probes, settings.min_groundwater_readings)
    lake = _lake_surface(dataset)
    lake_temperature = {day: temp for day, (temp, _) in lake.items() if temp is not None}
    lake_conductivity = {day: cond for day, (_, cond) in lake.items() if cond is not None}
    gap = settings.lake_profile_max_gap_days

    if settings.surface_source == "headwater":
        headwater = [
            c
            for r in probes
            if r.site == HEADWATER_STATION and (c := _usable_conductivity(r)) is not None
        ]
        if not headwater:
            raise ValueError(
                f"no conductivity at {HEADWATER_STATION}; use surface_source='platte_lake'"
            )
        typical, source = median(headwater), f"{HEADWATER_STATION} median ({len(headwater)} days)"
    else:
        if not lake_conductivity:
            raise ValueError("no surface conductivity for Platte Lake")
        typical = median(lake_conductivity.values())
        source = f"Platte Lake surface on the day, median shown ({len(lake_conductivity)} days)"
    surface = EndMember(
        conductivity_us_cm=typical, source=f"{source}; Platte Lake surface temperature on the day"
    )
    if groundwater.conductivity_us_cm <= typical:
        raise ValueError("groundwater is not saltier than surface water, so mixing is undefined")

    records = []
    for r in probes:
        if r.sample_date is None or _usable_conductivity(r) is None:
            continue
        surface_conductivity = typical
        if settings.surface_source == "platte_lake":
            surface_conductivity = _nearest(r.sample_date, lake_conductivity, gap)
            if (
                surface_conductivity is None
                or surface_conductivity >= groundwater.conductivity_us_cm - 1
            ):
                continue
        surface_temperature = _nearest(r.sample_date, lake_temperature, gap)
        records.append(_mix(r, groundwater, surface_conductivity, surface_temperature, settings))
    return groundwater, surface, records


def _redox_anomalies(
    dataset: RemediatedDataset, settings: RedoxSettings, mixing: Iterable[MixingRecord]
) -> tuple[int, list[RedoxAnomaly]]:
    extract = dataset.extract
    chemistry = defaultdict(list)
    for r in extract.stream_chemistry:
        if r.sample_date and r.tp_ug_l is not None and DUPLICATE_FLAG not in r.flags:
            chemistry[r.site, r.sample_date].append(r)
    site_tp, site_conductivity = defaultdict(list), defaultdict(list)
    for (site, _), records in chemistry.items():
        site_tp[site].append(fmean(r.tp_ug_l for r in records))
    for r in extract.stream_probe:
        if (conductivity := _usable_conductivity(r)) is not None:
            site_conductivity[r.site].append(conductivity)

    flows = {r.record_date: r.usgs_flow_cfs for r in extract.flow_rain}
    storms = storm_days(extract.flow_rain, settings.storm_rise_pct)
    fractions = {(m.site, m.sample_date): m.groundwater_fraction for m in mixing}
    screened, anomalies = 0, []
    for probe in extract.stream_probe:
        site, day = probe.site, probe.sample_date
        samples = chemistry.get((site, day), [])
        conductivity = _usable_conductivity(probe)
        if not samples or probe.do_mg_l is None or conductivity is None:
            continue
        if min(len(site_tp[site]), len(site_conductivity[site])) < MIN_READINGS:
            continue
        screened += 1
        saturation = None
        if probe.temp_f is not None:
            saturation = 100 * probe.do_mg_l / oxygen_saturation_mg_l(probe.temp_f)
        low_oxygen = probe.do_mg_l < settings.low_do_mg_l or (
            saturation is not None and saturation < settings.low_saturation_pct
        )
        tp = fmean(r.tp_ug_l for r in samples)
        tp_limit = float(np.quantile(site_tp[site], settings.tp_quantile))
        stable, high = np.quantile(
            site_conductivity[site], [settings.stable_cond_quantile, settings.high_cond_quantile]
        )
        window = [day - timedelta(days=i) for i in range(settings.storm_lookback_days + 1)]
        stormy = any(r.is_storm for r in samples) or any(storms.get(d, False) for d in window)
        if not low_oxygen or tp < tp_limit or conductivity < stable or stormy:
            continue
        verified = all(d in storms for d in window)
        state = "high" if conductivity >= high else "stable"
        oxygen_text = f"{probe.do_mg_l:.1f} mg/L oxygen"
        if saturation is not None:
            oxygen_text += f" ({saturation:.0f} % of saturation)"
        weather = (
            "no storm flow" if verified else "river flow not yet available to rule out a storm"
        )
        anomalies.append(
            RedoxAnomaly(
                site=site,
                sample_date=day,
                do_mg_l=probe.do_mg_l,
                do_saturation_pct=saturation,
                tp_ug_l=tp,
                site_tp_threshold_ug_l=tp_limit,
                conductivity_us_cm=conductivity,
                conductivity_state=state,
                temperature_f=probe.temp_f,
                usgs_flow_cfs=flows.get(day),
                status="confirmed_dry_weather" if verified else "flow_unverified",
                groundwater_fraction=fractions.get((site, day)),
                source_refs=[ref for r in (probe, *samples) if (ref := r.source_ref)],
                summary=(
                    f"{site_label(site)}, {day.isoformat()}: {oxygen_text} with {tp:.1f} ug/L phosphorus "
                    f"(station's upper quarter starts at {tp_limit:.1f}), {state} conductivity, "
                    f"{weather}."
                ),
            )
        )
    return screened, sorted(anomalies, key=lambda a: (a.sample_date, a.site))


def analyze_two_tracer_mixing_and_redox(
    dataset: RemediatedDataset,
    mixing_settings: MixingSettings | None = None,
    redox_settings: RedoxSettings | None = None,
) -> MixingRedoxAnalysis:
    """Mixing fractions for every usable probe reading, and the redox anomalies among them."""
    mixing_settings = mixing_settings or MixingSettings()
    redox_settings = redox_settings or RedoxSettings()
    groundwater, surface, mixing = _mixing(dataset, mixing_settings)
    by_site = defaultdict(list)
    for record in mixing:
        by_site[record.site].append(record)
    screened, anomalies = _redox_anomalies(dataset, redox_settings, mixing)
    return MixingRedoxAnalysis(
        groundwater=groundwater,
        surface=surface,
        mixing_settings=mixing_settings,
        redox_settings=redox_settings,
        mixing=mixing,
        mixing_by_site=[
            SiteMixing(
                site=site,
                n=len(records),
                median_groundwater_fraction=median(r.groundwater_fraction for r in records),
                outside_mixing_line=sum("outside_mixing_line" in r.flags for r in records),
            )
            for site, records in sorted(by_site.items())
        ],
        readings_screened=screened,
        anomalies=anomalies,
    )
