"""Annual averages, attainment, moving averages and long-term trends.

Synthetic cases carry expected values worked out by hand. The real-workbook cases compare against
figures the workbook computed itself, and skip where the file is not available.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from plia_engine.contracts import (
    AnnualAverageRecord,
    FlowRainRecord,
    LakeChemistryRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    WorkbookExtract,
)
from plia_engine.extract import extract_workbook
from plia_engine.remediate import remediate_workbook
from plia_engine.trends import (
    compute_annual_averages,
    compute_long_term_trends,
    compute_moving_averages,
    interpolated_attainment,
    summarize_annual_averages,
)
from plia_engine.trends.series import Observation, lake_series

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"


def make_dataset(**fields: Any) -> RemediatedDataset:
    return remediate_workbook(
        WorkbookExtract(
            source_filename=WORKBOOK_NAME,
            source_sha256="0" * 64,
            extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
            **fields,
        )
    )


def stream(site: str, day: str, tp: float, row: int = 40) -> StreamChemistryRecord:
    return StreamChemistryRecord(
        site=site, sample_date=day, tp_ug_l=tp, raw_value=repr(tp), row_num=row
    )


def annual(year: int, sites: dict[str, float | None], **fields: Any) -> AnnualAverageRecord:
    return AnnualAverageRecord(year=year, stream_tp_by_site=sites, row_num=year - 1962, **fields)


@pytest.fixture(scope="module")
def dataset() -> RemediatedDataset:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    default = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else default
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run against it")
    return remediate_workbook(extract_workbook(path))


# --- Attainment ----------------------------------------------------------------------------------


def test_attainment_interpolates_between_samples() -> None:
    # 10.0 falling to 6.0 over 365 days is 10 - 4k/365 on day k, so days 183..365 are at or below 8.
    points = [Observation(date(2025, 12, 4), 10.0), Observation(date(2026, 12, 4), 6.0)]
    result = interpolated_attainment(points, date(2025, 12, 5), date(2026, 12, 4))
    assert (result["window_days"], result["days_attaining"], result["days_exceeding"]) == (
        365,
        183,
        182,
    )
    assert result["pct_days_attaining"] == pytest.approx(100 * 183 / 365)


def test_a_day_exactly_at_the_limit_attains() -> None:
    points = [Observation(date(2026, 1, 1), 8.0), Observation(date(2026, 1, 3), 10.0)]
    result = interpolated_attainment(points, date(2026, 1, 1), date(2026, 1, 3))
    assert result["days_attaining"] == 1


def test_attainment_is_not_extrapolated_past_the_samples() -> None:
    points = [Observation(date(2026, 3, 1), 7.0), Observation(date(2026, 3, 11), 7.0)]
    result = interpolated_attainment(points, date(2026, 1, 1), date(2026, 12, 31))
    assert (result["window_start"], result["window_end"]) == ("2026-03-01", "2026-03-11")
    assert result["window_days"] == 11
    assert interpolated_attainment(points, date(2027, 1, 1), date(2027, 12, 31)) is None
    assert interpolated_attainment([], date(2026, 1, 1), date(2026, 12, 31)) is None


# --- Annual averages -----------------------------------------------------------------------------


def test_unmonitored_years_are_null_and_fills_are_kept_apart() -> None:
    fill = ["stream_tp_by_site.NB Ind Hill"]
    rows = compute_annual_averages(
        make_dataset(
            annual_averages=[
                annual(2014, {"NB Ind Hill": 14.0}, modeled_fill_fields=fill),
                annual(2015, {"NB Ind Hill": 16.0}),
                annual(2016, {"NB Ind Hill": 18.0}),
                annual(2017, {"NB Ind Hill": 0.0}),
            ],
            stream_chemistry=[stream("Ind Hill", "2015-09-16", 16.0)],
        )
    )
    assert [r["stream_tp_by_site"]["NB Ind Hill"] for r in rows] == [None, 16.0, 18.0, None]
    assert rows[0]["stream_tp_modeled_fill"] == {"NB Ind Hill": 14.0}
    (flag,) = rows[0]["flags"]
    assert (flag["kind"], flag["first_monitored_year"]) == ("modeled_pre_monitoring", 2015)
    assert flag["bias_ug_l"] == pytest.approx(14.0 - (16.0 + 18.0) / 2)
    assert rows[1]["flags"] == []
    assert rows[3]["flags"] == [{"kind": "not_monitored", "site": "NB Ind Hill", "n_samples": 0}]


def test_mean_that_disagrees_with_its_samples_is_flagged_not_replaced() -> None:
    (row,) = compute_annual_averages(
        make_dataset(
            annual_averages=[annual(2023, {"NB Dead": 12.75})],
            stream_chemistry=[
                stream("Dead", "2023-05-01", 10.0),
                stream("Dead", "2023-06-01", 12.0),
            ],
        )
    )
    assert row["stream_tp_by_site"]["NB Dead"] == 12.75
    assert row["stream_sample_means"]["NB Dead"] == {"mean": 11.0, "n_samples": 2}
    assert [f["kind"] for f in row["flags"]] == ["workbook_mean_differs_from_samples"]


def test_annual_flow_ignores_a_zero_in_an_empty_slot() -> None:
    (row,) = compute_annual_averages(
        make_dataset(
            annual_averages=[annual(2025, {}, usgs_flow_cfs=80.0)],
            flow_rain=[
                FlowRainRecord(record_date=f"2025-01-0{n}", usgs_flow_cfs=q, row_num=n)
                for n, q in ((1, 100.0), (2, 140.0), (3, 0.0))
            ],
        )
    )
    assert (row["usgs_flow_cfs"], row["usgs_flow_days"]) == (120.0, 2)
    assert row["usgs_flow_complete"] is False
    assert row["flags"][0]["kind"] == "usgs_flow_corrected"


def test_the_running_year_counts_only_the_days_it_has() -> None:
    def lake(day: str, value: float) -> LakeChemistryRecord:
        return LakeChemistryRecord(sample_date=day, parameter="vol_wt_tp", value=value, row_num=39)

    dataset = make_dataset(
        annual_averages=[
            annual(2025, {}, pct_attainment=100.0, rain_in=30.0),
            annual(2026, {}, pct_attainment=1.4),
        ],
        lake_chemistry=[lake("2025-01-01", 6.0), lake("2025-12-31", 7.0), lake("2026-01-10", 9.0)],
        flow_rain=[
            FlowRainRecord(record_date=day, usgs_flow_cfs=q, rain_avg_in=rain, row_num=40)
            for day, q, rain in (
                ("2025-12-31", 100.0, 0.7),
                ("2026-01-01", 200.0, 0.25),
                ("2026-01-02", 220.0, None),
                ("2026-01-03", 240.0, 0.5),
            )
        ],
    )
    finished, running = compute_annual_averages(dataset)
    assert (finished["partial_year"], running["partial_year"]) == (False, True)
    # 7 + 0.2k is at or below 8 up to day 5 of the 10 the samples cover, not of 365.
    assert (running["attainment"]["days_attaining"], running["attainment"]["window_days"]) == (
        5,
        10,
    )
    assert running["pct_attainment"] == 1.4  # the workbook's own figure is kept beside it
    assert (finished["attainment"]["window_days"], finished["rain_in"]) == (365, 30.0)
    assert (running["rain_in"], running["rain_days"]) == (0.75, 2)
    # Two January days are neither the year's flow nor its rain.
    summary = summarize_annual_averages(dataset)
    assert (summary["usgs_flow_cfs"]["max"], summary["rain_in"]["min"]) == (100.0, 30.0)


def test_summary_mean_follows_the_annual_column() -> None:
    summary = summarize_annual_averages(
        make_dataset(
            annual_averages=[
                annual(y, {}, sediment_release=v)
                for y, v in ((2020, 100.0), (2021, None), (2022, 160.0))
            ],
            annual_summary_cells={"E43": {"value": 204.6}},
        )
    )
    assert summary["sediment_release"]["mean"] == 130.0
    assert summary["sediment_release"]["n_years"] == 2
    assert summary["sediment_release"]["workbook_mean"] == 204.6


# --- Moving average ------------------------------------------------------------------------------


def test_moving_average_and_bands() -> None:
    rows = compute_moving_averages({2020: 6.0, 2021: 8.0, 2022: 10.0, 2023: 12.0})
    assert [r["moving_average"] for r in rows] == [None, None, 8.0, 10.0]
    # SD of 6, 8, 10 is 2.
    third = rows[2]
    bands = [third[k] for k in ("lower_2sd", "lower_1sd", "upper_1sd", "upper_2sd")]
    assert bands == pytest.approx([4.0, 6.0, 10.0, 12.0])


def test_moving_average_window_is_configurable_and_shows_gaps() -> None:
    rows = compute_moving_averages([(2020, 6.0), (2021, None), (2023, 8.0), (2024, 10.0)], 2)
    assert [r["year"] for r in rows] == [2020, 2021, 2022, 2023, 2024]
    assert [r["moving_average"] for r in rows] == [None, None, None, None, 9.0]
    assert [r["value"] for r in rows] == [6.0, None, None, 8.0, 10.0]
    single = compute_moving_averages({2020: 6.0}, 1)[0]
    assert (single["moving_average"], single["upper_1sd"]) == (6.0, None)


def test_moving_average_pools_dated_samples() -> None:
    samples = [(date(2020, 1, 1), 1.0), (date(2020, 6, 1), 3.0), (date(2021, 1, 1), 8.0)]
    rows = compute_moving_averages(samples, 2)
    assert rows[1]["moving_average"] == 4.0  # (1 + 3 + 8) / 3, not the mean of the annual means
    assert rows[1]["n_values"] == 3


def test_moving_average_edge_input() -> None:
    assert compute_moving_averages({}) == []
    with pytest.raises(ValueError, match="window_years"):
        compute_moving_averages({2020: 1.0}, 0)


# --- Long-term trends ----------------------------------------------------------------------------


def yearly_samples(site: str, value_by_year: dict[int, float]) -> list[StreamChemistryRecord]:
    return [
        stream(site, f"{year}-{month:02d}-15", value)
        for year, value in value_by_year.items()
        for month in (2, 5, 8, 11)
    ]


def test_trend_recovers_a_known_slope_despite_an_outlier() -> None:
    values = {year: 10 + 0.5 * (year - 2010) for year in range(2010, 2020)}
    values[2015] = 40.0
    (row,) = compute_long_term_trends(
        make_dataset(stream_chemistry=yearly_samples("Stone", values))
    )
    assert row["theil_sen_slope_per_year"] == pytest.approx(0.5)
    # 45 pairs. 2015 is out of order with the 4 later years only: tau = (41 - 4) / 45.
    assert row["mann_kendall_tau"] == pytest.approx(37 / 45)
    assert (row["trend"], row["improving"]) == ("increasing", False)


def test_constant_series_has_no_trend() -> None:
    samples = yearly_samples("Stone", dict.fromkeys(range(2010, 2020), 9.0))
    (row,) = compute_long_term_trends(make_dataset(stream_chemistry=samples))
    assert (row["mann_kendall_tau"], row["p_value"]) == (0.0, 1.0)
    assert (row["trend"], row["improving"]) == ("no_significant_trend", None)


def test_deeper_secchi_is_an_improvement() -> None:
    lake = [
        LakeChemistryRecord(
            sample_date=date(year, month, 1),
            parameter="secchi_ft",
            value=float(year - 2000),
            row_num=1,
        )
        for year in range(2010, 2020)
        for month in (4, 6, 8, 10)
    ]
    (row,) = compute_long_term_trends(make_dataset(lake_chemistry=lake))
    assert (row["trend"], row["improving"], row["unit"]) == ("increasing", True, "ft")


def test_short_records_and_thin_years_are_not_trended() -> None:
    samples = yearly_samples("Reynolds", {2025: 7.0, 2026: 7.5})
    samples.append(stream("Reynolds", "2024-12-01", 99.0))
    (row,) = compute_long_term_trends(make_dataset(stream_chemistry=samples))
    assert (row["trend"], row["p_value"], row["n_years"]) == ("insufficient_record", None, 2)
    assert row["excluded_years"] == [2024]


def test_quarantined_results_do_not_enter_a_trend() -> None:
    values = dict.fromkeys(range(2010, 2020), 9.0)
    pasted = 88.123456789012345
    samples = yearly_samples("Stone", values)
    samples += [stream("Stone", "2019-12-01", pasted), stream("Dead", "2019-12-01", pasted)]
    rows = {r["site"]: r for r in compute_long_term_trends(make_dataset(stream_chemistry=samples))}
    assert rows["Stone"]["trend"] == "no_significant_trend"
    assert rows["Stone"]["mann_kendall_tau"] == 0.0


# --- Real workbook -------------------------------------------------------------------------------


def test_attainment_reproduces_the_workbook_column(dataset: RemediatedDataset) -> None:
    """Annual Averages!D for every complete year, computed independently by the workbook's macro.

    The macro adds up daily increments and starts each interval with the previous slope, which costs
    at most one day. It also divides leap years by 365.
    """
    lake_tp = lake_series(dataset, "vol_wt_tp")
    compared = 0
    for record in dataset.extract.annual_averages:
        if record.year == 2026:
            continue  # the workbook extends the last sample to 31 December
        ours = interpolated_attainment(lake_tp, date(record.year, 1, 1), date(record.year, 12, 31))
        workbook_days_above = 365 - record.pct_attainment * 365 / 100
        assert ours["days_exceeding"] == pytest.approx(workbook_days_above, abs=1.01), record.year
        compared += 1
    assert compared == 16


def test_real_annual_table(dataset: RemediatedDataset) -> None:
    rows = {r["year"]: r for r in compute_annual_averages(dataset)}
    assert list(rows) == list(range(2010, 2027))
    json.dumps(rows, allow_nan=False)

    assert rows[2026]["stream_tp_by_site"]["Collison"] is None
    assert rows[2025]["stream_tp_by_site"]["NB Ind Hill"] is None
    assert rows[2026]["stream_tp_by_site"]["NB Ind Hill"] is None
    assert all(v != 0 for r in rows.values() for v in r["stream_tp_by_site"].values())

    attainment = rows[2026]["attainment"]
    assert (attainment["days_attaining"], attainment["window_days"]) == (100, 338)
    assert rows[2026]["pct_attainment"] == pytest.approx(27.7, abs=0.05)
    assert [y for y, r in rows.items() if r["partial_year"]] == [2026]
    assert (rows[2026]["rain_in"], rows[2026]["rain_days"]) == (None, 0)

    assert rows[2025]["usgs_flow_cfs"] == pytest.approx(112.36, abs=0.005)
    (flow_flag,) = (f for f in rows[2025]["flags"] if f["kind"] == "usgs_flow_corrected")
    assert flow_flag["workbook_mean_cfs"] == pytest.approx(112.05, abs=0.005)
    assert flow_flag["workbook_mean_cfs"] * 366 == pytest.approx(rows[2025]["usgs_flow_cfs"] * 365)
    others = [y for y, r in rows.items() for f in r["flags"] if f["kind"] == "usgs_flow_corrected"]
    assert others == [2025]

    pre_monitoring = {
        year: f["bias_ug_l"]
        for year, r in rows.items()
        for f in r["flags"]
        if f["kind"] == "modeled_pre_monitoring" and f["site"] == "NB Ind Hill"
    }
    assert list(pre_monitoring) == [2010, 2011, 2012, 2013, 2014]
    assert pre_monitoring[2010] == pytest.approx(-2.82, abs=0.005)


def test_real_sediment_release_mean(dataset: RemediatedDataset) -> None:
    summary = summarize_annual_averages(dataset)["sediment_release"]
    assert summary["mean"] == pytest.approx(172.13, abs=0.005)
    assert (summary["workbook_mean"], summary["n_years"]) == (204.6, 17)


def test_real_trends_cover_the_lake_and_every_site(dataset: RemediatedDataset) -> None:
    rows = compute_long_term_trends(dataset)
    json.dumps(rows, allow_nan=False)
    by_key = {(r["site"], r["parameter"]): r for r in rows}
    assert len(by_key) == len(rows) == 2 + 13
    lake_tp, secchi = by_key["Platte Lake", "vol_wt_tp"], by_key["Platte Lake", "secchi_ft"]
    assert (lake_tp["first_year"], lake_tp["last_year"], lake_tp["n_years"]) == (1990, 2026, 37)
    assert lake_tp["trend"] == "no_significant_trend"
    assert (secchi["trend"], secchi["improving"]) == ("increasing", True)
    assert by_key["USGS", "tp"]["record_start"] == "1989-11-30"
    assert by_key["USGS", "tp"]["trend"] == "increasing"
    for row in rows:
        if row["p_value"] is not None:
            assert (
                row["slope_ci95_low"] <= row["theil_sen_slope_per_year"] <= row["slope_ci95_high"]
            )
    short = {r["site"] for r in rows if r["trend"] == "insufficient_record"}
    assert short == {"Collison", "M 665", "Reynolds", "Burnt Mill", "Bilxer Creek"}
