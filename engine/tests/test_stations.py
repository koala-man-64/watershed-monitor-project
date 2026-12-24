"""One list of stations for every output, and the positions the workbook types in."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from plia_engine.contracts import RemediatedDataset, StreamChemistryRecord, WorkbookExtract
from plia_engine.db.seed import MAIN_RIVER, STATIONS
from plia_engine.remediate import remediate_workbook
from plia_engine.stations import station_list, station_positions
from plia_engine.trends.series import SAMPLING_SITE


def make_dataset(
    typed: dict[str, tuple[str | None, str | None]] | None = None, sites: tuple[str, ...] = ()
) -> RemediatedDataset:
    """``typed`` maps a site to its latitude and longitude as the Miscellaneous sheet has them."""
    coordinates: list[dict[str, Any]] = [
        {
            "site": site,
            "latitude_raw": latitude,
            "longitude_raw": longitude,
            "source_ref": f"Miscellaneous!I{row}:J{row}",
        }
        for row, (site, (latitude, longitude)) in enumerate((typed or {}).items(), start=12)
    ]
    return remediate_workbook(
        WorkbookExtract(
            source_filename="x",
            source_sha256="0",
            extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
            stream_chemistry=[
                StreamChemistryRecord(
                    site=site, sample_date="2026-12-04", tp_ug_l=9.0, raw_value="9.0", row_num=40
                )
                for site in sites
            ],
            metadata={"miscellaneous": {"site_coordinates": coordinates}},
        )
    )


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [("44.75", "86.0125"), ("44 45.000", "86 00.750"), ("44.45.000", "86.00.750")],
    ids=["decimal degrees", "degrees and minutes", "minutes after a dot"],
)
def test_the_three_ways_a_position_is_typed(latitude: str, longitude: str) -> None:
    position = station_positions(make_dataset({"Stone": (latitude, longitude)}))["PLIA-STONE"]
    assert (position.latitude, position.longitude) == pytest.approx((44.75, -86.0125))
    assert (position.datum, position.doubt) == ("UNKWN", None)
    assert position.source == "Miscellaneous!I12:J12"
    assert position.typed == f"{latitude}, {longitude}"


@pytest.mark.parametrize(
    "typed",
    [(None, None), ("44 45.000", None), ("near the bridge", "86.0"), ("4.475", "86.0125")]
    + [("44.75", "8.60125"), ("44.75", "-86.0125"), ("45.75", "86.0125")],
)
def test_a_position_that_cannot_be_read_is_absent(typed: tuple[str | None, str | None]) -> None:
    assert "PLIA-STONE" not in station_positions(make_dataset({"Stone": typed}))


def test_the_published_gauge_position_beats_the_typed_one() -> None:
    position = station_positions(make_dataset({"USGS": ("44.75", "86.0125")}))["PLIA-USGS"]
    assert (position.latitude, position.longitude) == (44.6680551, -86.0348123)
    assert (position.datum, position.typed) == ("NAD83", None)


def test_the_lake_is_placed_where_it_is_sampled() -> None:
    positions = station_positions(make_dataset({"Lake Deep": ("44.69", "86.09")}))
    assert positions["PLIA-LAKE"].longitude == -86.09


def test_a_main_river_station_placed_upstream_of_one_above_it_is_doubted() -> None:
    typed = {
        "Stone": ("44.66", "85.90"),
        "Vet's": ("44.66", "85.94"),
        "Haze": ("44.67", "85.96"),
        "Carter": ("44.67", "85.92"),  # a tributary may join anywhere
        "Pioneer": ("44.67", "85.95"),
    }
    positions = station_positions(make_dataset(typed))
    doubts = {name: p.doubt for name, p in positions.items() if p.doubt}
    assert list(doubts) == ["PLIA-PIONEER"]
    assert "upstream of Haze Road" in doubts["PLIA-PIONEER"]


def test_the_list_runs_downstream_and_drops_nothing() -> None:
    dataset = make_dataset(
        {"Haze": ("44.600000000000001", "85.96")},
        sites=("Dead", "New Creek", "USGS", "Haze", "M 665"),
    )
    stations = station_list(dataset)
    assert [(s["site"], s["label"], s["reach"]) for s in stations] == [
        ("Platte Lake", "Platte Lake", None),
        ("M 665", "M 665", "main river"),
        ("Haze", "Haze", "main river"),
        ("USGS", "USGS", "main river"),
        ("Dead", "Deadstream", "North Branch"),
        ("New Creek", "New Creek", None),  # not in the registry, and still shown
    ]
    haze, unknown = stations[2], stations[-1]
    assert (haze["name"], haze["position"]["typed"]) == ("Haze Road", "44.6, 85.96")
    assert (unknown["identifier"], unknown["position"]) == (None, None)


def test_every_name_leads_to_one_station() -> None:
    names = [name.casefold() for s in STATIONS for name in {*s.aliases, s.label, s.name}]
    assert len(names) == len(set(names))
    assert set(SAMPLING_SITE.values()) <= {s.site for s in STATIONS}
    assert [s.site for s in STATIONS if s.reach == MAIN_RIVER][-1] == "USGS"


def test_the_published_list_holds_the_names_the_lab_writes() -> None:
    """The portal checks an upload's site names against this list before anyone approves it."""
    published = {
        name: station["site"]
        for station in station_list(make_dataset(sites=("M 665", "Reynolds", "Burnt Mill")))
        for name in station["aliases"]
    }
    assert published["Lake Ann Rd"] == "M 665"  # not Reynolds, although that is Lake Ann's outlet
    assert (published["Reynolds Rd"], published["Burnt Mill Rd"]) == ("Reynolds", "Burnt Mill")
    assert published["Platte Lake (Big Platte)"] == "Platte Lake"
