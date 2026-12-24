"""The monitoring stations as every output shows them: names, river order and positions.

Names and order come from the registry in ``db.seed``. Positions come from the workbook, which types
them on the Miscellaneous sheet in three styles and does not say who took them, how, or in which
datum. That is good enough to put a pin on a map. It is not a survey, so the database, whose
coordinates are surveyed or published, does not take them in.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from .contracts import RemediatedDataset
from .db.seed import LAKE_ALIAS, MAIN_RIVER, STATIONS
from .trends.series import stream_tp_series

#: EPA's codes for the horizontal datum of a position.
NAD83 = "NAD83"
UNKNOWN_DATUM = "UNKWN"

#: The workbook's name for the spot where the lake is sampled.
_LAKE_POSITION = "Lake Deep"
_SITE_IDS = {alias: s.identifier for s in STATIONS for alias in s.aliases}
_SITE_IDS[_LAKE_POSITION] = _SITE_IDS[LAKE_ALIAS]

_DEGREES = re.compile(r"\d{2}\.\d+")
_DEGREES_MINUTES = re.compile(r"(\d{2})[ .](\d{2}\.\d+)")
#: Degrees north and west that enclose the watershed. A position outside them is a typing error.
_LATITUDES = (44.5, 44.9)
_LONGITUDES = (85.7, 86.3)


class StationPosition(NamedTuple):
    latitude: float
    longitude: float
    datum: str
    source: str  # the USGS site, or the workbook cells
    typed: str | None = None  # as written in the workbook; None for a published position
    #: Why the position cannot be right; it still marks where the workbook puts the station.
    doubt: str | None = None


def station_positions(dataset: RemediatedDataset) -> dict[str, StationPosition]:
    """Best known position by station identifier. A station nobody has placed is absent."""
    found = {
        s.identifier: StationPosition(s.latitude, s.longitude, NAD83, s.name)
        for s in STATIONS
        if s.latitude is not None and s.longitude is not None
    }
    typed = dataset.extract.metadata.get("miscellaneous", {}).get("site_coordinates", [])
    for row in typed:
        identifier = _SITE_IDS.get(row["site"])
        latitude = _degrees(row["latitude_raw"], _LATITUDES)
        longitude = _degrees(row["longitude_raw"], _LONGITUDES)
        if identifier is None or identifier in found or latitude is None or longitude is None:
            continue
        found[identifier] = StationPosition(
            latitude,
            -longitude,
            UNKNOWN_DATUM,
            row["source_ref"],
            f"{_as_typed(row['latitude_raw'])}, {_as_typed(row['longitude_raw'])}",
        )
    return _with_doubts(found)


def station_list(dataset: RemediatedDataset) -> list[dict[str, Any]]:
    """Every sampled station, the lake first and then downstream, as plain JSON types.

    ``site`` is the key the data uses, ``label`` the short name for a chart and ``name`` the full one.
    A site the registry does not know is listed last under its own name, never dropped.
    """
    sampled = set(stream_tp_series(dataset))
    positions = station_positions(dataset)
    listed = [
        {
            "site": s.site,
            "identifier": s.identifier,
            "label": s.label,
            "name": s.name,
            "aliases": list(s.aliases),
            "waterbody": s.slug,
            "reach": s.reach,
            "position": p._asdict() if (p := positions.get(s.identifier)) else None,
        }
        for s in STATIONS
        if s.site in sampled or s.site == LAKE_ALIAS
    ]
    unknown = sorted(sampled - {s.site for s in STATIONS})
    return listed + [
        {
            "site": site,
            "identifier": None,
            "label": site,
            "name": site,
            "aliases": [site],
            "waterbody": None,
            "reach": None,
            "position": None,
        }
        for site in unknown
    ]


def _degrees(text: str | None, limits: tuple[float, float]) -> float | None:
    """``44.75``, ``44 45.000`` or ``44.45.000`` as degrees; ``None`` for anything else."""
    if text is None:
        return None
    if match := _DEGREES_MINUTES.fullmatch(text):
        value = int(match[1]) + float(match[2]) / 60
    elif _DEGREES.fullmatch(text):
        value = float(text)
    else:
        return None
    return value if limits[0] <= value <= limits[1] else None


def _as_typed(text: str) -> str:
    """Excel stores 44.6 as 44.600000000000001; the cell shows what was typed."""
    return repr(float(text)) if _DEGREES.fullmatch(text) else text


def _with_doubts(positions: dict[str, StationPosition]) -> dict[str, StationPosition]:
    """Mark main-river stations placed upstream of one they lie below.

    The Platte River runs west past all of them, so each has to be west of the one before.
    """
    checked = dict(positions)
    furthest = None
    for station in STATIONS:
        position = positions.get(station.identifier)
        if station.reach != MAIN_RIVER or position is None:
            continue
        if furthest is not None and position.longitude > positions[furthest.identifier].longitude:
            checked[station.identifier] = position._replace(
                doubt=f"this puts it upstream of {furthest.name}, which lies above it on the river"
            )
        else:
            furthest = station
    return checked
