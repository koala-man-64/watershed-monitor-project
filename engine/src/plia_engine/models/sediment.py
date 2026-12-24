"""Annual phosphorus release from low-oxygen lake sediment (Lake Probe macro, Support!L12:Q24).

Release happens only while the water at the sediment holds less than 2 mg/L oxygen. The workbook's
two rates are therefore both *low-oxygen* rates that differ by depth: 0.411 mg/m2/day on the 37.5 to
82.5 ft bottom and 1.547 below it. ``ReferenceConstants`` calls them "oxic" and "anoxic"; the key
names are kept for lookup, but the 0.411 rate is never applied to oxygenated days.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import NamedTuple

import numpy as np
from pydantic import BaseModel, ConfigDict

from ..contracts import LakeProbeRecord, ReferenceConstants

LOW_DO_MG_L = 2.0
LB_PER_MG = 0.000002204  # the macro's own rounding; the Support example uses 2.205 lb/kg


class SedimentZone(NamedTuple):
    probe_depth_ft: float
    area_m2: float
    rate_mg_m2_day: float


_RATES = ReferenceConstants().sediment_release_rates_mg_m2_day

# Bottom area each probe depth stands for: Support!N15, N17, N19, N21, rounded as in the macro.
SEDIMENT_ZONES = (
    SedimentZone(45, 1_149_270, _RATES["oxic"]),
    SedimentZone(60, 1_023_821, _RATES["oxic"]),
    SedimentZone(75, 473_467, _RATES["oxic"]),
    SedimentZone(90, 105_215, _RATES["anoxic"]),
)


class SedimentRelease(BaseModel):
    model_config = ConfigDict(frozen=True)

    year: int
    profiles: int
    low_do_days: dict[float, int]
    release_lb: float


def release_from_days(low_do_days: Mapping[float, float]) -> float:
    """Pounds per year released, given the days below 2 mg/L at each probe depth."""
    return LB_PER_MG * sum(
        low_do_days.get(zone.probe_depth_ft, 0) * zone.rate_mg_m2_day * zone.area_m2
        for zone in SEDIMENT_ZONES
    )


def annual_sediment_release(probes: Iterable[LakeProbeRecord]) -> dict[int, SedimentRelease]:
    """Sediment release for every year with at least two oxygen profiles at all four depths.

    Oxygen is interpolated linearly between sampling days, as the macro does. Days before the first
    and after the last profile of a year are not counted.
    """
    depths = {zone.probe_depth_ft for zone in SEDIMENT_ZONES}
    readings: dict[int, dict[float, dict[int, float]]] = defaultdict(lambda: defaultdict(dict))
    for record in probes:
        if record.do_mg_l is not None and record.depth_ft in depths:
            day = record.sample_date
            readings[day.year][record.depth_ft][day.timetuple().tm_yday] = record.do_mg_l

    releases = {}
    for year, by_depth in sorted(readings.items()):
        if by_depth.keys() != depths or min(map(len, by_depth.values())) < 2:
            continue
        low_do_days = {}
        for depth, series in sorted(by_depth.items()):
            days, oxygen = zip(*sorted(series.items()), strict=True)
            every_day = np.arange(days[0] + 1, days[-1] + 1)
            daily = np.interp(every_day, days, oxygen)
            low_do_days[depth] = int(np.count_nonzero(daily < LOW_DO_MG_L))
        releases[year] = SedimentRelease(
            year=year,
            profiles=min(map(len, by_depth.values())),
            low_do_days=low_do_days,
            release_lb=round(release_from_days(low_do_days), 1),
        )
    return releases
