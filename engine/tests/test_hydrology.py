"""Live feeds, storm separation and tributary ratings. No test touches the network.

Feed payloads are trimmed copies of real responses. Expected values are worked out by hand, or, for
the real workbook, taken from tables the workbook computed itself.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from plia_engine.contracts import (
    FlowRainRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    TribRegressionRecord,
    WorkbookExtract,
)
from plia_engine.extract import extract_workbook
from plia_engine.hydrology import (
    FeedError,
    build_tributary_ratings,
    compute_api,
    fetch_noaa_precip,
    fetch_usgs_04126740,
    predict_constrained,
    predict_ols,
    route_storm_samples,
    separate_hydrograph,
    separate_hydrograph_canale,
    separate_hydrograph_eckhardt,
)
from plia_engine.remediate import remediate_workbook
from plia_engine.trends.series import stream_tp_series

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
START, END = date(2025, 12, 30), date(2026, 1, 2)


@pytest.fixture(scope="module")
def dataset() -> RemediatedDataset:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    default = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else default
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run against it")
    return remediate_workbook(extract_workbook(path))


# --- USGS ----------------------------------------------------------------------------------------


def nwis_payload(points: list[tuple[str, str, list[str]]], **changes: Any) -> dict[str, Any]:
    series = {
        "variable": {"unit": {"unitCode": "ft3/s"}, "noDataValue": -999999.0},
        "values": [
            {
                "value": [
                    {"value": value, "qualifiers": codes, "dateTime": f"{day}T00:00:00.000"}
                    for day, value, codes in points
                ]
            }
        ],
        "name": "USGS:04126740:00060:00003",
    }
    return {"value": {"timeSeries": [series | changes]}}


def ogc_payload(points: list[tuple[str, str | None]], **links: str) -> dict[str, Any]:
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "properties": {
                    "monitoring_location_id": "USGS-04126740",
                    "parameter_code": "00060",
                    "statistic_id": "00003",
                    "time": day,
                    "value": value,
                    "unit_of_measure": "ft^3/s",
                    "approval_status": "Provisional",
                    "qualifier": ["ESTIMATED"],
                }
            }
            for day, value in points
        ],
        "links": [{"rel": rel, "href": href} for rel, href in links.items()],
    }


class StubTransport:
    """Answers each request with ``respond(url)`` and remembers what was asked."""

    def __init__(self, respond: Callable[[str], Any]) -> None:
        self.respond = respond
        self.calls: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> bytes:
        self.calls.append((url, timeout))
        body = self.respond(url)
        return body if isinstance(body, bytes) else json.dumps(body).encode()


def test_usgs_daily_values_are_parsed_and_sorted() -> None:
    transport = StubTransport(
        lambda url: nwis_payload(
            [
                ("2026-01-01", "116", ["P"]),
                ("2025-12-31", "119", ["A", "e"]),
                ("2026-01-02", "-999999", ["P", "Ice"]),
            ]
        )
    )
    records = fetch_usgs_04126740(START, END, timeout=7, transport=transport)
    assert [(r.record_date, r.usgs_flow_cfs, r.usgs_status) for r in records] == [
        (date(2025, 12, 31), 119.0, "A,e"),
        (date(2026, 1, 1), 116.0, "P"),
    ]
    ((url, timeout),) = transport.calls
    assert url.startswith("https://waterservices.usgs.gov/nwis/dv/?")
    assert parse_qs(urlsplit(url).query) == {
        "format": ["json"],
        "sites": ["04126740"],
        "parameterCd": ["00060"],
        "statCd": ["00003"],
        "startDT": ["2025-12-30"],
        "endDT": ["2026-01-02"],
    }
    assert timeout == 7


def test_usgs_range_without_data_is_empty_and_does_not_fall_back() -> None:
    transport = StubTransport(lambda url: {"value": {"timeSeries": []}})
    assert fetch_usgs_04126740(START, END, transport=transport) == []
    assert len(transport.calls) == 1


@pytest.mark.parametrize("retired", [b"<html>Moved</html>", TimeoutError("timed out")])
def test_usgs_falls_back_to_the_successor_service(retired: bytes | Exception) -> None:
    second_page = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/daily/items?offset=2"

    def respond(url: str) -> Any:
        if "waterservices" in url:
            if isinstance(retired, Exception):
                raise retired
            return retired
        if url == second_page:
            return ogc_payload([("2026-01-02", None)])
        return ogc_payload([("2026-01-01", "116"), ("2025-12-31", "119")], next=second_page)

    transport = StubTransport(respond)
    records = fetch_usgs_04126740(START, END, transport=transport)
    assert [(r.record_date.day, r.usgs_flow_cfs) for r in records] == [(31, 119.0), (1, 116.0)]
    assert records[0].usgs_status == "Provisional,ESTIMATED"
    assert records[0].source_ref.startswith("USGS OGC")
    assert len(transport.calls) == 3


@pytest.mark.parametrize(
    "payload",
    [
        nwis_payload([], name="USGS:04127000:00060:00003"),
        nwis_payload([], variable={"unit": {"unitCode": "m3/s"}, "noDataValue": -999999.0}),
        nwis_payload([("2026-01-01", "Eqp", ["P"])]),
        {"value": {}},
        [],
    ],
    ids=["other site", "other unit", "text value", "no series", "wrong type"],
)
def test_usgs_never_returns_the_wrong_data(payload: Any) -> None:
    with pytest.raises(FeedError, match="USGS daily flow is unavailable"):
        fetch_usgs_04126740(START, END, transport=StubTransport(lambda url: payload))


def test_date_range_is_checked_before_any_request() -> None:
    transport = StubTransport(lambda url: [])
    for fetch in (fetch_usgs_04126740, fetch_noaa_precip):
        with pytest.raises(ValueError, match="is after end_date"):
            fetch(END, START, transport=transport)
    assert transport.calls == []


# --- NOAA ----------------------------------------------------------------------------------------


def test_noaa_average_uses_the_gauges_that_reported() -> None:
    rows = [
        {"DATE": "2026-01-02", "STATION": "USC00200758", "PRCP": "0.30"},
        {"DATE": "2026-01-01", "STATION": "USC00200758", "PRCP": "0.10"},
        {"DATE": "2026-01-01", "STATION": "USC00202984", "PRCP": "0.20"},
        {"DATE": "2026-01-01", "STATION": "USW00014850", "PRCP": "0.60"},
        {"DATE": "2026-01-02", "STATION": "USC00202984", "PRCP": None},
        {"DATE": "2026-01-03", "STATION": "USW00014850"},
    ]
    transport = StubTransport(lambda url: rows)
    first, second = fetch_noaa_precip(START, END, transport=transport)
    assert first.rain_avg_in == pytest.approx(0.30)
    assert (first.rain_beulah_in, first.rain_frankfort_in, first.rain_traverse_city_in) == (
        0.10,
        0.20,
        0.60,
    )
    assert (second.rain_avg_in, second.gauges_reporting) == (0.30, 1)  # not 0.30 / 3
    query = parse_qs(urlsplit(transport.calls[0][0]).query)
    assert query["stations"] == ["USC00200758,USC00202984,USW00014850"]
    assert (query["dataTypes"], query["units"]) == (["PRCP"], ["standard"])


def test_noaa_error_is_reported() -> None:
    error = {"errorCode": 400, "errorMessage": "Bad Request"}
    with pytest.raises(FeedError, match="Bad Request"):
        fetch_noaa_precip(START, END, transport=StubTransport(lambda url: error))


# --- Antecedent precipitation --------------------------------------------------------------------


def test_api_by_hand() -> None:
    rain = {date(2026, 6, 1): 1.0, date(2026, 6, 2): 0.0, date(2026, 6, 3): 2.0}
    rows = compute_api(rain, windows=(1, 3), decay=0.85)
    assert [r["API_1"] for r in rows] == [1.0, 0.0, 2.0]
    assert [r["API_3"] for r in rows] == [None, None, pytest.approx(2.0 + 0.85**2 * 1.0)]


def test_api_does_not_treat_a_missing_day_as_dry() -> None:
    records = [
        FlowRainRecord(record_date=date(2026, 6, day), rain_avg_in=1.0, row_num=0)
        for day in (1, 2, 4, 5, 6)
    ]
    rows = compute_api(records, windows=(1, 3), decay=1.0)
    assert [r["date"][-1] for r in rows] == ["1", "2", "3", "4", "5", "6"]
    assert [r["API_1"] for r in rows] == [1.0, 1.0, None, 1.0, 1.0, 1.0]
    assert [r["API_3"] for r in rows] == [None, None, None, None, None, 3.0]


def test_api_default_windows_and_invalid_options() -> None:
    first = date(2026, 1, 1)
    rows = compute_api({first + timedelta(days=i): 1.0 for i in range(30)})
    for n in (1, 3, 7, 14, 30):
        assert rows[-1][f"API_{n}"] == pytest.approx((1 - 0.85**n) / (1 - 0.85))
    assert compute_api({}) == []
    with pytest.raises(ValueError, match="decay"):
        compute_api({first: 1.0}, decay=0)
    with pytest.raises(ValueError, match="windows"):
        compute_api({first: 1.0}, windows=(0,))


# --- Canale separator ----------------------------------------------------------------------------


def test_canale_references_and_events_by_hand() -> None:
    result = separate_hydrograph_canale([100, 200, 180, 100, 190, 162.4, 160], 14.0)
    assert [d.reference_cfs for d in result.days] == [
        100,
        200,  # the macro uses day 2 as its own reference
        150,
        160,
        145,
        167.5,
        158.1,
    ]
    assert [d.is_event for d in result.days] == [False, False, True, False, True, False, False]
    assert result.event_days == 2
    assert result.mean_event_flow_cfs == 185
    assert result.mean_base_flow_cfs == pytest.approx((100 + 200 + 100 + 162.4 + 160) / 5)
    assert (result.days[2].baseflow_cfs, result.days[2].quickflow_cfs) == (150, 30)
    assert result.days[3].quickflow_cfs == 0


def test_canale_event_must_exceed_the_limit() -> None:
    flows = [100, 100, 100, 100]
    assert not separate_hydrograph_canale([*flows, 125], 25).days[-1].is_event
    assert separate_hydrograph_canale([*flows, 125.01], 25).days[-1].is_event


def test_first_sample_of_the_year_is_kept() -> None:
    """The macro fills PlotDate from k = 0 and prints it from i = 1, so 3 samples become 2."""
    flows = {date(2026, 1, 1) + timedelta(days=i): 100.0 for i in range(10)}
    flows[date(2026, 1, 5)] = 200.0
    samples = [(date(2026, 1, 5), 40.0), (date(2026, 1, 7), 10.0), (date(2026, 1, 9), 12.0)]
    result = separate_hydrograph_canale(flows, samples=samples)
    assert [(s.sample_date.day, s.is_event) for s in result.samples] == [
        (5, True),
        (7, False),
        (9, False),
    ]
    assert result.mean_event_tp_ug_l == 40.0  # the macro would report no storm sample at all
    assert result.mean_base_tp_ug_l == 11.0


def test_samples_outside_the_flow_record_are_kept_unlabelled() -> None:
    flows = {date(2026, 1, 1): 100.0, date(2026, 1, 3): 100.0}
    days = [date(2026, 1, 1), date(2026, 1, 2), date(2026, 2, 1)]
    result = separate_hydrograph_canale(flows, samples=[(day, 10.0) for day in days])
    assert [s.is_event for s in result.samples] == [False, None, None]
    assert [d.flow_cfs for d in result.days] == [100.0, None, 100.0]
    with pytest.raises(ValueError, match="keyed by date"):
        separate_hydrograph_canale([100.0], samples=[(days[0], 10.0)])


# --- Eckhardt separator --------------------------------------------------------------------------


def test_eckhardt_by_hand() -> None:
    result = separate_hydrograph_eckhardt([100, 200, 20])
    rising = (0.2 * 0.925 * 80 + 0.075 * 0.8 * 200) / (1 - 0.925 * 0.8)
    assert [d.baseflow_cfs for d in result.days] == pytest.approx([80, rising, 20])  # capped at q
    assert result.days[1].quickflow_cfs == pytest.approx(200 - rising)
    assert result.event_days is None


def test_eckhardt_steady_flow_and_restart_after_a_gap() -> None:
    steady = separate_hydrograph_eckhardt([100.0] * 50)
    assert steady.baseflow_index == pytest.approx(0.80)
    gap = separate_hydrograph_eckhardt([400.0, None, 100.0])
    assert [d.baseflow_cfs for d in gap.days] == pytest.approx([320.0, None, 80.0])


def test_method_toggle_and_validation() -> None:
    flows = [100.0, 100.0, 150.0]
    assert separate_hydrograph(flows) == separate_hydrograph_canale(flows)
    assert separate_hydrograph(flows, "eckhardt", alpha=0.95) == separate_hydrograph_eckhardt(
        flows, alpha=0.95
    )
    for bad in (
        lambda: separate_hydrograph(flows, "lyne-hollick"),
        lambda: separate_hydrograph_canale(flows, 0),
        lambda: separate_hydrograph_canale([100.0, -5.0]),
        lambda: separate_hydrograph_eckhardt(flows, alpha=1.0),
    ):
        with pytest.raises(ValueError):
            bad()


# --- Storm samples -------------------------------------------------------------------------------


def stream(site: str, day: str | None, tp: float | None) -> StreamChemistryRecord:
    return StreamChemistryRecord(site=site, sample_date=day, tp_ug_l=tp, row_num=40)


def test_storm_routing_and_event_means() -> None:
    records = [
        stream("Haze", "2026-04-02", 60.0),
        stream("Haze", "2026-04-01", 30.0),
        stream("Carter", "2026-04-02", 26.0),
        stream("Haze", "2026-05-01", 40.0),
        stream("Haze", "2026-05-20", 25.0),  # not above the threshold
        stream("Haze", None, 90.0),
        stream("Haze", "2026-05-21", None),
        stream("Haze", "2025-06-27", 47.49),
    ]
    flows = {date(2026, 4, 1): 100.0, date(2026, 4, 2): 300.0}
    result = route_storm_samples(records, flows=flows)
    assert [(e.start_date, e.end_date) for e in result.events] == [
        (date(2025, 6, 27), date(2025, 6, 27)),
        (date(2026, 4, 1), date(2026, 4, 2)),
        (date(2026, 5, 1), date(2026, 5, 1)),
    ]
    carter, haze = result.events[1].sites
    assert (carter.site, carter.event_mean_ug_l, carter.n_samples) == ("Carter", 26.0, 1)
    assert haze.event_mean_ug_l == pytest.approx((30 * 100 + 60 * 300) / 400)
    assert (haze.basis, haze.peak_ug_l) == ("flow_weighted", 60.0)
    assert result.events[2].sites[0].basis == "arithmetic"
    assert (result.routine_samples, result.samples_after_sheet_cutoff) == (1, 4)

    unweighted = route_storm_samples(records).events[1].sites[1]
    assert (unweighted.event_mean_ug_l, unweighted.basis) == (45.0, "arithmetic")
    assert len(route_storm_samples(records, threshold_ug_l=50).samples) == 1


# --- Tributary ratings ---------------------------------------------------------------------------


def rating_dataset(
    points: list[tuple[float, float]], slope: float, intercept: float, lowest_flow: float
) -> RemediatedDataset:
    return remediate_workbook(
        WorkbookExtract(
            source_filename=WORKBOOK_NAME,
            source_sha256="0" * 64,
            extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
            flow_rain=[
                FlowRainRecord(record_date="2026-01-01", usgs_flow_cfs=lowest_flow, row_num=1)
            ],
            trib_regressions=[
                TribRegressionRecord(
                    site="Creek",
                    slope=slope,
                    intercept=intercept,
                    n_points=len(points),
                    points=[{"usgs_cfs": x, "site_cfs": y} for x, y in points],
                )
            ],
        )
    )


def assert_smooth_and_non_negative(rating: dict[str, Any]) -> None:
    curve = [predict_constrained(rating, q / 2) for q in range(0, 1001)]
    assert min(curve) >= 0
    assert all(a <= b for a, b in zip(curve, curve[1:], strict=False)), "must rise with the river"
    q0 = rating["constrained"]["break_cfs"]
    if q0 is not None:
        # The curve and the line meet at the break with one value and one slope.
        assert predict_constrained(rating, q0) == pytest.approx(predict_ols(rating, q0))
        step = 1e-4
        below = (predict_constrained(rating, q0) - predict_constrained(rating, q0 - step)) / step
        assert below == pytest.approx(rating["slope"], rel=1e-3)
        assert predict_constrained(rating, q0 + 50) == pytest.approx(predict_ols(rating, q0 + 50))


def test_line_that_goes_negative_is_bent_above_its_zero_crossing() -> None:
    points = [(90.0, 2.0), (100.0, 3.0), (105.0, 4.0), (120.0, 8.0), (150.0, 14.0), (180.0, 21.0)]
    (rating,) = build_tributary_ratings(rating_dataset(points, 0.25, -25.0, lowest_flow=80.0))
    assert rating["zero_crossing_cfs"] == 100.0
    assert rating["usgs_days_line_is_negative"] == 1
    assert predict_ols(rating, 80.0) == -5.0
    assert predict_constrained(rating, 80.0) > 0
    # Squared error by break, worked out separately: 105 -> 30.1, 120 -> 18.3, 150 -> 6.9, 180 -> 15.6.
    assert rating["constrained"]["break_cfs"] == 150.0
    assert rating["sse_constrained"] < rating["sse_line"]
    assert_smooth_and_non_negative(rating)


def test_sound_line_is_kept_over_its_measured_range() -> None:
    points = [(100.0, 45.0), (140.0, 70.0), (180.0, 85.0)]
    (rating,) = build_tributary_ratings(rating_dataset(points, 0.5, -5.0, lowest_flow=80.0))
    assert rating["constrained"]["break_cfs"] == 100.0
    assert rating["sse_constrained"] == pytest.approx(rating["sse_line"])
    assert_smooth_and_non_negative(rating)


def test_line_with_a_positive_intercept_is_unchanged() -> None:
    points = [(100.0, 25.0), (150.0, 35.0)]
    (rating,) = build_tributary_ratings(rating_dataset(points, 0.2, 5.0, lowest_flow=80.0))
    assert (rating["constrained"]["form"], rating["zero_crossing_cfs"]) == ("line", None)
    assert predict_constrained(rating, 0) == 5.0
    for bad in (-1.0, float("nan")):
        with pytest.raises(ValueError, match="q_usgs"):
            predict_constrained(rating, bad)


# --- Real workbook -------------------------------------------------------------------------------


def daily_flows(dataset: RemediatedDataset, year: int) -> dict[date, float]:
    return {
        r.record_date: r.usgs_flow_cfs
        for r in dataset.extract.flow_rain
        if r.record_date.year == year and r.usgs_flow_cfs is not None
    }


def test_canale_reproduces_the_workbook_event_table(dataset: RemediatedDataset) -> None:
    """Flow-Rain-TP Comparison!N10:P25, written there by the macro itself."""
    table = dataset.extract.metadata["flow_rain_tp_comparison"]["event_summary"]
    assert [row["year"] for row in table] == list(range(2010, 2026))
    for row in table:
        flows = daily_flows(dataset, row["year"])
        result = separate_hydrograph_canale(flows, row["sensitivity_pct"])
        assert result.event_days == row["events"], row["year"]
        assert result.mean_event_flow_cfs == pytest.approx(row["event_flow_cfs"]), row["year"]


def test_every_real_stream_sample_is_labelled(dataset: RemediatedDataset) -> None:
    sampled = labelled = 0
    for points in stream_tp_series(dataset).values():
        for year in range(2010, 2026):
            samples = [(p.day, p.value) for p in points if p.day.year == year]
            if not samples:
                continue
            result = separate_hydrograph_canale(daily_flows(dataset, year), samples=samples)
            assert result.samples[0].sample_date == samples[0][0]
            assert result.samples[0].is_event is not None
            sampled += len(samples)
            labelled += sum(s.is_event is not None for s in result.samples)
    assert sampled == labelled > 1500


def test_real_storm_samples_continue_past_the_sheet(dataset: RemediatedDataset) -> None:
    result = route_storm_samples(dataset.extract.stream_chemistry)
    above = [r for r in dataset.extract.stream_chemistry if (r.tp_ug_l or 0) > 25]
    assert len(result.samples) == len(above) == 103
    assert result.samples_after_sheet_cutoff == 11
    last = result.events[-1]
    assert (last.start_date, [s.site for s in last.sites]) == (
        date(2026, 12, 4),
        ["Carter", "Haze"],
    )
    assert max(r.sample_date for r in dataset.extract.wet_weather) == result.sheet_cutoff


def test_real_ratings(dataset: RemediatedDataset) -> None:
    ratings = {r["site"]: r for r in build_tributary_ratings(dataset)}
    json.dumps(ratings, allow_nan=False)
    assert len(ratings) == 14
    empty = {site for site, r in ratings.items() if r["status"] != "rated"}
    assert empty == {"NewSite5", "NewSite6"}
    with pytest.raises(ValueError, match="no_measurements"):
        predict_constrained(ratings["NewSite5"], 120)

    points = {r.site: r.points for r in dataset.extract.trib_regressions}
    for site in ratings.keys() - empty:
        rating = ratings[site]
        # The transcribed line is the least-squares line of the transcribed points.
        x = [p["usgs_cfs"] for p in points[site]]
        y = [p["site_cfs"] for p in points[site]]
        mx, my = fmean(x), fmean(y)
        slope = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / sum(
            (a - mx) ** 2 for a in x
        )
        assert rating["slope"] == pytest.approx(slope), site
        assert rating["intercept"] == pytest.approx(my - slope * mx), site
        assert rating["sse_constrained"] <= rating["sse_line"] * (1 + 1e-9), site
        assert_smooth_and_non_negative(rating)

    negative = {
        s: r["zero_crossing_cfs"] for s, r in ratings.items() if r["usgs_days_line_is_negative"]
    }
    assert negative == {
        "Collison": pytest.approx(104.58, abs=0.005),
        "M 665": pytest.approx(111.55, abs=0.005),
    }
    assert ratings["M 665"]["constrained"]["break_cfs"] == 128
    assert ratings["Collison"]["constrained"]["break_cfs"] == 131
    # The three M 665 winter readings below the crossing: 0.31 to 0.53 cfs where the line says -2.
    for q, measured in ((102, 0.506), (103, 0.529), (106, 0.31)):
        assert predict_ols(ratings["M 665"], q) < -1
        assert predict_constrained(ratings["M 665"], q) == pytest.approx(measured, abs=0.7)
