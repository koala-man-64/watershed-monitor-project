"""Dated observation series read from a remediated dataset. Shared by the trend and brief engines."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import NamedTuple

from ..contracts import RemediatedDataset
from ..remediate.rules import FLAG_CROSS_SITE_DUPLICATE


class Observation(NamedTuple):
    day: date
    value: float
    #: One lab result recorded at two sites; which site it belongs to is still open (DEF-06).
    quarantined: bool = False
    source_ref: str = ""


#: Annual Averages and Main Menu say "NB Dead"; Stream Chemistry says "Dead".
SAMPLING_SITE = {"NB Dead": "Dead", "NB Ind Hill": "Ind Hill"}


def stream_tp_series(dataset: RemediatedDataset) -> dict[str, list[Observation]]:
    """Total phosphorus (ug/L) by site, oldest first. Undated and empty rows carry no information."""
    series: dict[str, list[Observation]] = defaultdict(list)
    for r in dataset.extract.stream_chemistry:
        if r.sample_date is not None and r.tp_ug_l is not None:
            quarantined = FLAG_CROSS_SITE_DUPLICATE in r.flags
            series[r.site].append(Observation(r.sample_date, r.tp_ug_l, quarantined, r.source_ref))
    return {site: sorted(points, key=_day) for site, points in series.items()}


def lake_series(dataset: RemediatedDataset, parameter: str) -> list[Observation]:
    """One Lake Chemistry parameter, oldest first."""
    return sorted(
        (
            Observation(r.sample_date, r.value, source_ref=r.source_ref)
            for r in dataset.extract.lake_chemistry
            if r.parameter == parameter and r.value is not None
        ),
        key=_day,
    )


def lake_probe_series(dataset: RemediatedDataset, field: str, depth_ft: float) -> list[Observation]:
    """One Lake Probe measurement at one depth, oldest first."""
    return sorted(
        (
            Observation(r.sample_date, value, source_ref=r.source_ref)
            for r in dataset.extract.lake_probe
            if r.depth_ft == depth_ft and (value := getattr(r, field)) is not None
        ),
        key=_day,
    )


def lake_menu_series(dataset: RemediatedDataset) -> dict[str, list[Observation]]:
    """The lake readings behind the workbook's Main Menu, by the names it gives them."""
    return {
        "vol_wt_tp": lake_series(dataset, "vol_wt_tp"),
        "secchi_ft": lake_series(dataset, "secchi_ft"),
        "sur_temp_f": lake_probe_series(dataset, "temp_f", 0),
        "bot_temp_f": lake_probe_series(dataset, "temp_f", 90),
        "bot_do_mg_l": lake_probe_series(dataset, "do_mg_l", 90),
    }


def _day(point: Observation) -> date:
    return point.day
