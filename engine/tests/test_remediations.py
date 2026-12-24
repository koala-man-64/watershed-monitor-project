"""Remediation rules DEF-01..DEF-14 and the pipeline around them.

Input values are the audited cells of ``12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm``. Expected
values come from that workbook or from arithmetic written out here, never from the rules themselves.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from openpyxl.utils.datetime import from_excel

from plia_engine.contracts import (
    AnnualAverageRecord,
    ChartSpec,
    CorrectionLog,
    DefectEntry,
    FlowRainRecord,
    LakeChemistryRecord,
    LakeProbeRecord,
    LakeTpModelRecord,
    ReferenceConstants,
    SheetSummary,
    StreamChemistryRecord,
    StreamProbeRecord,
    TribRegressionRecord,
    WetWeatherRecord,
    WorkbookExtract,
)
from plia_engine.remediate import (
    remediate_workbook,
    render_correction_log_json,
    render_correction_log_markdown,
)
from plia_engine.remediate import rules as r

EXTRACTED_AT = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
ALL_DEFECTS = [f"DEF-{n:02d}" for n in range(1, 15)]


# --- Builders ----------------------------------------------------------------------------------


def make_extract(**fields: Any) -> WorkbookExtract:
    return WorkbookExtract(
        source_filename="12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm",
        source_sha256="4df2f419" * 8,
        extracted_at=EXTRACTED_AT,
        **fields,
    )


def lake(day: str, value: float | None, row: int, parameter: str = "vol_wt_tp", **extra: Any):
    column = {"vol_wt_tp": "F", "secchi_ft": "O", "chl": "L"}[parameter]
    return LakeChemistryRecord(
        sample_date=day,
        parameter=parameter,
        depth_label="Sur" if parameter != "vol_wt_tp" else "Vol Wt TP",
        value=value,
        raw_value=None if value is None else repr(value),
        row_num=row,
        source_ref=f"Lake Chemistry!{column}{row}",
        **extra,
    )


def stream(site: str, day: str | None, value: float | None, ref: str, **extra: Any):
    return StreamChemistryRecord(
        site=site,
        sample_date=day,
        tp_ug_l=value,
        raw_value=None if value is None else repr(value),
        row_num=int(ref.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")),
        source_ref=f"Stream Chemistry!{ref}",
        **extra,
    )


def probe(site: str, day: str, row: int, **values: Any):
    values.setdefault("do_mg_l", 10.0)
    return StreamProbeRecord(
        site=site, sample_date=day, row_num=row, source_ref=f"Stream Probe!B{row}:F{row}", **values
    )


def error_cells(sheet: str, token: str, refs: list[str]) -> list[dict[str, Any]]:
    return [{"sheet": sheet, "cell": ref, "error": token, "formula": None} for ref in refs]


def flow_days(*flows: float, start: date = date(2025, 1, 1)) -> list[FlowRainRecord]:
    return [
        FlowRainRecord(record_date=start + timedelta(days=i), usgs_flow_cfs=q, row_num=383 + i)
        for i, q in enumerate(flows)
    ]


def summary(sheet: str, **fields: Any) -> SheetSummary:
    return SheetSummary(
        **{"name": sheet, "index": 1, "max_row": 100, "max_col": 20, "non_empty_cells": 50} | fields
    )


# --- Audited defects, one builder each, so tests can combine them ------------------------------

# Reynolds BK40:BK59 as Excel displays them, against the numbers the cells hold.
REYNOLDS_DO = [
    ("2025-12-02", "1900-01-11T13:26:24", 11.56),
    ("2025-12-23", "1900-01-12T19:55:12", 12.83),
    ("2026-01-08", "1900-01-13T00:00:00", 13.0),
    ("2026-02-04", "1900-01-12T15:21:36", 12.64),
    ("2026-03-12", "1900-01-11T23:16:48", 11.97),
    ("2026-03-26", "1900-01-11T19:40:48", 11.82),
    ("2026-04-15", "1900-01-10T19:12:00", 10.8),
    ("2026-05-06", "1900-01-11T01:55:12", 11.08),
    ("2026-05-28", "1900-01-10T07:55:12", 10.33),
    ("2026-06-10", "1900-01-09T08:52:48", 9.37),
    ("2026-06-30", "1900-01-08T20:24:00", 8.85),
    ("2026-07-17", "1900-01-07T21:50:24", 7.91),
    ("2026-07-29", "1900-01-08T23:31:12", 8.98),
    ("2026-08-13", "1900-01-08T18:43:12", 8.78),
    ("2026-09-04", "1900-01-08T14:52:48", 8.62),
    ("2026-09-16", "1900-01-08T12:14:24", 8.51),
    ("2026-10-07", "1900-01-09T06:28:48", 9.27),
    ("2026-10-22", "1900-01-09T21:21:36", 9.89),
    ("2026-11-04", "1900-01-09T16:33:36", 9.69),
    ("2026-12-04", "1900-01-09T13:40:48", 9.57),
]
SEDIMENT_RELEASE = [
    146.2, 135.6, 142.1, 152.9, 57.3, 131.5, 228.5, 222.0, 167.7,
    198.1, 100.9, 237.9, 214.1, 86.9, 257.6, 208.2, 238.7,
]  # fmt: skip
SEDIMENT_MEAN = 2926.2 / 17  # 172.129..., the audit's "true mean 172.1"

CROSS_SITE_PAIRS = [
    ("2023-05-31", "Stone", "C451", 10.419578161693236, "Dead", "X826", 10.419578161693236),
    ("2023-05-31", "Carter", "L159", 14.11706838012042, "Pioneer", "O183", 14.11706838012042),
    ("2024-01-05", "Vet's", "F266", 9.282874934777746, "Carter", "L171", 9.282874934777745),
    ("2024-05-17", "Stone", "C470", 10.703033538737325, "Carter", "L178", 10.703033538737323),
    ("2026-12-04", "Stone", "C521", 11.471160190911505, "Burnt Mill", "AJ60", 11.471160190911505),
]

# year, Avg Model (column O), Measured TP (column T); rows 47-65
LAKE_MODEL = [
    (2008, 7.6710282339610645, 7.94),
    (2009, 7.682125391344556, 7.78),
    (2010, 7.693181361237191, 8.28),
    (2011, 7.7041925362303925, 7.86),
    (2012, 7.715155617609046, 8.04),
    (2013, 7.726067517011973, 8.37),
    (2014, 7.736925271139964, 7.3),
    (2015, 7.747725969362358, 8.34),
    (2016, 7.758466693829938, 8.95),
    (2017, 7.769144471507973, 7.59),
    (2018, 7.779756237393762, 7.66),
    (2019, 7.790298808073483, 7.78),
    (2020, 7.800768864698225, 7.58),
    (2021, 7.81116294441464, 7.92),
    (2022, 7.821477439266843, 7.84),
    (2023, 7.831708601589132, 7.19),
    (2024, 7.841852554929915, 7.15),
    (2025, 7.8519053095824285, 7.95),
    (2026, 7.864007547605891, 8.52),
]
LEGACY_SSE = 3.451431859982987  # Q46
FULL_SSE = LEGACY_SSE + 0.4786599577630502 + 0.00962256828811923 + 0.43032609759803647  # + Q63:Q65

MOVING_AVERAGE_CELLS = [
    ("K134", "1900-01-16T12:00:00", 16.5),
    ("K135", "1900-01-13T00:00:00", 13.0),
    ("K136", "1900-01-18T00:00:00", 18.0),
    ("K137", "1900-01-17T12:00:00", 17.5),
    ("K138", "1900-01-20T00:00:00", 20.0),
    ("K139", "1900-01-21T12:00:00", 21.5),
    ("K140", "1900-01-23T12:00:00", 23.5),
    ("K141", "1900-01-16T12:00:00", 16.5),
    ("K142", "1900-01-19T12:00:00", 19.5),
    ("K143", "1900-01-13T12:00:00", 13.5),
    ("K144", "1900-01-14T00:00:00", 14.0),
]


def reynolds_do_as_dates() -> list[StreamProbeRecord]:
    return [
        StreamProbeRecord(
            site="Reynolds",
            sample_date=day,
            raw_do=shown,
            row_num=row,
            source_ref=f"Stream Probe!BK{row}",
        )
        for row, (day, shown, _) in enumerate(REYNOLDS_DO, start=40)
    ]


def bilxer_creek_sample() -> StreamChemistryRecord:
    return stream("NewSite4", None, 21.787112386072863, "AM40", raw_date="46127")


def annual_averages(*, defective: bool) -> list[AnnualAverageRecord]:
    records = []
    for row, (year, release) in enumerate(
        zip(range(2010, 2027), SEDIMENT_RELEASE, strict=True), start=48
    ):
        by_site = {"Stone": 11.6, "Collison": 14.2, "NB Ind Hill": 16.9}
        if year == 2026:
            by_site["Collison"] = 0.0 if defective else None
        if year >= 2025:
            by_site["NB Ind Hill"] = 0.0 if defective else None
        records.append(
            AnnualAverageRecord(
                year=year, sediment_release=release, stream_tp_by_site=by_site, row_num=row
            )
        )
    return records


def secchi_duplicates() -> list[LakeChemistryRecord]:
    """39 repeated rows, as in the workbook: 37 in 2004 and 2 in 2022."""
    days = [date(2004, 5, 5) + timedelta(days=4 * i) for i in range(37)]
    days += [date(2022, 6, 1), date(2022, 6, 8)]
    records = []
    for i, day in enumerate(days):
        for row in (658 + 2 * i, 659 + 2 * i):
            records.append(lake(day.isoformat(), 16.0 + i % 7, row, "secchi_ft"))
    return records


def cross_site_records() -> list[StreamChemistryRecord]:
    records = []
    for day, site_a, ref_a, value_a, site_b, ref_b, value_b in CROSS_SITE_PAIRS:
        records += [stream(site_a, day, value_a, ref_a), stream(site_b, day, value_b, ref_b)]
    return records


def lake_probe_profile(day: str, first_row: int) -> list[LakeProbeRecord]:
    depths = (0, 7.5, 15, 30, 45, 60, 75, 90)
    return [
        LakeProbeRecord(
            sample_date=day,
            depth_ft=depth,
            temp_f=40.0,
            row_num=first_row + i,
            source_ref=f"Lake Probe!B{first_row + i}:H{first_row + i}",
        )
        for i, depth in enumerate(depths)
    ]


def stone_and_haze_probes(*, outlier: bool, haze_missing: bool) -> list[StreamProbeRecord]:
    conds = [328.2, 331.0, 327.5, 330.1, 329.4, 333.2, 326.0, 329.0]
    stone = [
        probe("Stone", f"2026-{m:02d}-01", 38 + m, cond_us_cm=c) for m, c in enumerate(conds, 1)
    ]
    stone.append(probe("Stone", "2026-09-10", 270, cond_us_cm=174.8 if outlier else 328.8))
    stone.append(probe("Stone", "2026-12-04", 280, cond_us_cm=330.0))
    haze = [probe("Haze", "2026-11-04", 255, cond_us_cm=339.0)]
    if not haze_missing:
        haze.append(probe("Haze", "2026-12-04", 256, cond_us_cm=340.0))
    return stone + haze


def m665_regression() -> TribRegressionRecord:
    return TribRegressionRecord(
        site="M 665",
        slope=0.24995645863570393,
        intercept=-27.88243638122884,
        r_squared=0.7284448716486377,
        n_points=21,
        x_min_cfs=102.0,
        source_ref="Trib Flow Corr!AJ41:AJ43",
    )


def empty_slot_regressions() -> list[TribRegressionRecord]:
    return [
        TribRegressionRecord(
            site=site,
            formula_errors=[f"{column}{row}=#DIV/0!" for row in (41, 42, 43)],
            source_ref=f"Trib Flow Corr!{column}41:{column}43",
        )
        for site, column in (("NewSite5", "AZ"), ("NewSite6", "BD"))
    ]


def lake_tp_model() -> list[LakeTpModelRecord]:
    rows = [
        LakeTpModelRecord(year=year, modeled_tp=modeled, observed_tp=observed, row_num=row)
        for row, (year, modeled, observed) in enumerate(LAKE_MODEL, start=47)
    ]
    rows.append(LakeTpModelRecord(year=2027, modeled_tp=7.876, row_num=66))  # forecast only
    rows.append(LakeTpModelRecord(year=1940, septic_load=0.1, row_num=317))  # plume only
    return rows


def broken_reference_constants() -> ReferenceConstants:
    broken = [f"Import Data!name{i}" for i in range(24)]
    valid = [f"valid{i}" for i in range(5)]
    return ReferenceConstants(
        defined_names_total=29,
        broken_defined_names=broken,
        raw_constants={
            "defined_names": [{"name": n, "refers_to": "#REF!"} for n in broken]
            + [{"name": n, "refers_to": "Support!$A$1"} for n in valid],
            "hypsography": [{"depth_ft": 0, "area_m2": 1.0}],
        },
    )


LAKE_MODEL_REF_ERRORS = (
    [f"T{row}" for row in range(102, 110)]
    + [f"Q{row}" for row in range(102, 110)]
    + [f"JQ{row}" for row in range(195, 203)]
)
TREND_NA_CELLS = [f"{column}{row}" for column in "OPQR" for row in range(41, 132)]  # 4 x 91 = 364


def all_defects_extract() -> WorkbookExtract:
    trend_errors = {"AI16": "#DIV/0!", "G281": "#DIV/0!"} | dict.fromkeys(TREND_NA_CELLS, "#N/A")
    flow_ref_cells = [f"DS{row}" for row in range(8, 105)]
    regression_cells = [f"{column}{row}" for column in ("AZ", "BD") for row in (41, 42, 43)]
    return make_extract(
        sheet_summaries=[
            summary("Lake Chemistry", error_cells={"#DIV/0!": 1}),
            summary("Lake Probe", max_row=56161, max_col=2562),
            summary("Flow-Rain-TP Comparison", error_cells={"#REF!": 97}),
            summary("Trib Flow Corr", error_cells={"#DIV/0!": 6}),
            summary("Long-Term Trends", error_cells={"#DIV/0!": 2, "#N/A": 364}),
            summary("Lake TP Model", error_cells={"#REF!": 24}),
        ],
        charts=[
            ChartSpec(
                sheet="Long-Term Trends", chart_index=1, chart_type="scatter", title="#DIV/0!"
            ),
            ChartSpec(
                sheet="Long-Term Trends", chart_index=2, chart_type="scatter", title="Lake TP"
            ),
        ],
        lake_chemistry=[
            lake("2026-04-15", 8.1, 767),
            lake("2026-05-06", 7.7, 768),
            *secchi_duplicates(),
        ],
        lake_probe=[
            *lake_probe_profile("2026-04-16", 3735),
            *lake_probe_profile("2026-05-06", 3743),
        ],
        stream_chemistry=[
            *cross_site_records(),
            bilxer_creek_sample(),
            stream("Haze", "2026-12-04", 29.635329861840063, "I309"),
        ],
        stream_probe=[
            *stone_and_haze_probes(outlier=True, haze_missing=True),
            *reynolds_do_as_dates(),
        ],
        flow_rain=flow_days(113.0, 109.0, 83.7),
        trib_regressions=[m665_regression(), *empty_slot_regressions()],
        annual_averages=annual_averages(defective=True),
        annual_summary_cells={
            "E38": {"value": 172.5, "error": None, "formula": None, "hardcoded": True},
            "E43": {"value": 204.6, "error": None, "formula": None, "hardcoded": True},
        },
        moving_average_anomalies=[
            {"cell": cell, "raw_value": repr(value), "displayed_as": shown}
            for cell, shown, value in MOVING_AVERAGE_CELLS
        ],
        long_term_trend_errors=[
            {"cell": cell, "error": token, "is_chart_title": cell == "AI16"}
            for cell, token in trend_errors.items()
        ],
        lake_tp_model=lake_tp_model(),
        lake_tp_calibration_meta={
            "cell": "Q46",
            "formula": "=SUM(Q47:Q62)",
            "value": LEGACY_SSE,
            "ref_error_cells": list(LAKE_MODEL_REF_ERRORS),
        },
        reference_constants=broken_reference_constants(),
        raw_error_cells=[
            *error_cells("Lake Chemistry", "#DIV/0!", ["BS1"]),
            *error_cells("Flow-Rain-TP Comparison", "#REF!", flow_ref_cells),
            *error_cells("Trib Flow Corr", "#DIV/0!", regression_cells),
            *(e for c, t in trend_errors.items() for e in error_cells("Long-Term Trends", t, [c])),
            *error_cells("Lake TP Model", "#REF!", LAKE_MODEL_REF_ERRORS),
        ],
        metadata={
            "lake_chemistry_summary": {
                "BM1": {"value": 8.509387769367768, "error": None},
                "BS1": {"value": None, "error": "#DIV/0!"},
                "BX3": {"value": 8.523712528656322, "error": None},
            },
            "lake_probe_bloat": {
                "orphan_cells": 119596,
                "bounded_cells": 39008,
                "total_cells": 158604,
            },
        },
    )


def clean_extract() -> WorkbookExtract:
    """Every section populated, several of them close to what the rules look for."""
    stone_line = TribRegressionRecord(
        site="Stone", slope=0.5164, intercept=-3.7307, x_min_cfs=99.0, x_zero_intercept_cfs=7.2244
    )
    return make_extract(
        sheet_summaries=[
            summary("Lake Probe", max_row=5000, max_col=30),
            summary("Long-Term Trends"),
        ],
        charts=[
            ChartSpec(
                sheet="Long-Term Trends", chart_index=1, chart_type="scatter", title="Lake TP"
            )
        ],
        lake_chemistry=[
            lake("2026-04-15", 8.1, 767),
            lake("2026-05-06", 7.7, 768),
            lake("2026-05-06", 16.0, 900, "secchi_ft"),
            lake("2026-05-06", 17.0, 901, "secchi_ft"),  # same day, different reading
            lake("2026-05-07", 16.0, 902, "secchi_ft"),  # same reading, different day
        ],
        lake_probe=[
            *lake_probe_profile("2026-04-15", 3735),
            *lake_probe_profile("2026-05-06", 3743),
        ],
        stream_chemistry=[
            stream("Stone", "2026-12-04", 11.471160190911505, "C521"),
            stream("Burnt Mill", "2026-12-04", 11.602217845530127, "AJ60"),
            stream("Haze", "2026-12-04", 14.2, "I309"),
            stream("Dead", "2026-12-04", 14.2, "X900"),  # short decimals coincide all the time
            stream("Stone", "2014-10-23", 26.42 / 3, "C273"),  # equal means of three replicates
            stream("USGS", "2014-10-23", 26.42 / 3, "R680"),
        ],
        stream_probe=[
            *stone_and_haze_probes(outlier=False, haze_missing=False),
            probe("Reynolds", "2026-12-04", 59, do_mg_l=9.57, raw_do="9.57"),
            probe("M 665", "2026-12-04", 59, cond_us_cm=133.1),  # normal for this site
        ],
        flow_rain=flow_days(113.0, 109.0, 83.7),
        wet_weather=[WetWeatherRecord(site="Stone", sample_date="2025-06-27", row_num=41)],
        trib_regressions=[stone_line],
        annual_averages=annual_averages(defective=False),
        annual_summary_cells={"E43": SEDIMENT_MEAN, "E38": None},
        lake_tp_model=lake_tp_model(),
        lake_tp_calibration_meta={"formula": "=SUM(Q47:Q65)", "value": FULL_SSE},
        reference_constants=ReferenceConstants(defined_names_total=5),
        metadata={
            "lake_chemistry_summary": {"BM1": 7.9, "BX3": 7.9},
            "lake_probe_bloat": {"orphan_cells": 0, "bounded_cells": 100, "total_cells": 100},
        },
    )


def entry_of(result: r.RuleResult | None) -> DefectEntry:
    assert result is not None
    return result.entry


# --- Helpers -----------------------------------------------------------------------------------


@pytest.mark.parametrize("serial", [1.0, 7.91, 10.0, 11.56, 23.5, 59.25, 61.0, 366.5, 46127.0])
def test_excel_serial_inverts_the_conversion_that_produced_the_date(serial: float) -> None:
    assert r.excel_1900_serial(from_excel(serial)) == pytest.approx(serial, abs=1e-6)


def test_compress_refs_joins_columns_and_rows_and_keeps_other_labels() -> None:
    grid = [f"{column}{row}" for row in (41, 42) for column in ("Z", "AA", "AB")]
    refs = ["DS10", "DS8", "DS9", "DS9", *grid, "BJ40:BN40", "BJ41:BN41", "Collison (row 64)"]
    assert r.compress_refs(refs) == ["Z41:AB42", "BJ40:BN41", "DS8:DS10", "Collison (row 64)"]


# --- DEF-01 ------------------------------------------------------------------------------------


def test_def_01_recovers_all_twenty_reynolds_readings() -> None:
    extract = make_extract(stream_probe=reynolds_do_as_dates())
    entry = entry_of(r.remediate_def_01(extract))
    assert [p.do_mg_l for p in extract.stream_probe] == [value for *_, value in REYNOLDS_DO]
    assert all(p.flags == ["repaired_1900_date_do"] for p in extract.stream_probe)
    assert extract.stream_probe[0].raw_do == "1900-01-11T13:26:24"
    assert (entry.action, entry.affected_count) == ("repaired", 20)
    assert entry.cell_refs == ["BK40:BK59"]


@pytest.mark.parametrize(
    ("raw_do", "read_as", "expected"),
    [
        ("1900-01-10", None, 10.0),
        ("1900-01-12 00:00:00", None, 12.0),
        ("11.56", None, 11.56),  # the bare serial
        ("1900-01-11T13:26:24", 12.56, 11.56),  # already converted, from the wrong epoch
    ],
)
def test_def_01_accepts_each_raw_form(raw_do: str, read_as: float | None, expected: float) -> None:
    extract = make_extract(
        stream_probe=[probe("Stone", "2026-01-08", 40, do_mg_l=read_as, raw_do=raw_do)]
    )
    assert r.remediate_def_01(extract) is not None
    assert extract.stream_probe[0].do_mg_l == expected


@pytest.mark.parametrize(
    ("raw_do", "read_as"),
    [
        ("9.08", 9.08),  # ordinary reading
        (None, None),  # not measured
        ("n/a", None),
        ("1900-02-20", None),  # 51 mg/L is not a possible reading
        ("2026-04-15", None),  # a real date typed in the wrong column
    ],
)
def test_def_01_leaves_everything_else_alone(raw_do: str | None, read_as: float | None) -> None:
    extract = make_extract(
        stream_probe=[probe("Stone", "2026-01-08", 40, do_mg_l=read_as, raw_do=raw_do)]
    )
    assert r.remediate_def_01(extract) is None
    assert extract.stream_probe[0].do_mg_l == read_as
    assert extract.stream_probe[0].flags == []


# --- DEF-02 ------------------------------------------------------------------------------------


def test_def_02_dates_and_renames_the_bilxer_creek_sample() -> None:
    extract = make_extract(stream_chemistry=[bilxer_creek_sample()])
    entry = entry_of(r.remediate_def_02(extract))
    record = extract.stream_chemistry[0]
    assert (record.site, record.sample_date) == ("Bilxer Creek", date(2026, 4, 15))
    assert (record.raw_site, record.raw_date) == ("NewSite4", "46127")
    assert record.flags == ["site_alias_normalized", "repaired_serial_date"]
    assert extract.metadata["site_aliases_applied"] == {"NewSite4": "Bilxer Creek"}
    assert (entry.affected_count, entry.cell_refs) == (1, ["AM40"])
    assert entry.raw_sample == "NewSite4, date 46127"
    assert entry.remediated_sample == "Bilxer Creek, date 2026-04-15"


def test_def_02_renames_the_site_wherever_records_are_joined_by_site() -> None:
    extract = make_extract(
        stream_chemistry=[bilxer_creek_sample()],
        trib_regressions=[TribRegressionRecord(site="New Site 4", slope=0.83, intercept=16.4)],
    )
    r.remediate_def_02(extract)
    assert extract.trib_regressions[0].site == "Bilxer Creek"
    assert extract.trib_regressions[0].raw_site == "New Site 4"


@pytest.mark.parametrize("raw_date", ["2026", "n/a", None])
def test_def_02_does_not_invent_dates(raw_date: str | None) -> None:
    extract = make_extract(stream_chemistry=[stream("Stone", None, 9.1, "C40", raw_date=raw_date)])
    assert r.remediate_def_02(extract) is None
    assert extract.stream_chemistry[0].sample_date is None


# --- DEF-03 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("as_cell", [lambda v: v, lambda v: {"value": v, "hardcoded": True}])
def test_def_03_recomputes_the_sediment_average(as_cell: Any) -> None:
    extract = make_extract(
        annual_averages=annual_averages(defective=False),
        annual_summary_cells={"E43": as_cell(204.6), "E38": as_cell(172.5)},
    )
    entry = entry_of(r.remediate_def_03(extract))
    cells = extract.annual_summary_cells
    assert cells["remediated_sediment_release_avg"] == pytest.approx(SEDIMENT_MEAN, abs=1e-9)
    assert round(cells["remediated_sediment_release_avg"], 1) == 172.1
    assert "E38" not in cells
    assert entry.cell_refs == ["E43", "E38"]
    assert "204.6" in entry.raw_sample and "172.5" in entry.raw_sample
    assert "172.1294" in entry.remediated_sample


def test_def_03_ignores_missing_years_in_the_mean() -> None:
    records = [
        AnnualAverageRecord(year=2024, sediment_release=100.0, row_num=62),
        AnnualAverageRecord(year=2025, sediment_release=None, row_num=63),
        AnnualAverageRecord(year=2026, sediment_release=200.0, row_num=64),
    ]
    extract = make_extract(annual_averages=records, annual_summary_cells={"E43": 204.6})
    r.remediate_def_03(extract)
    assert extract.annual_summary_cells["remediated_sediment_release_avg"] == 150.0


# --- DEF-04 ------------------------------------------------------------------------------------


def test_def_04_nullifies_exactly_the_unmonitored_site_years() -> None:
    extract = make_extract(annual_averages=annual_averages(defective=True))
    entry = entry_of(r.remediate_def_04(extract))
    assert extract.annual_averages == annual_averages(defective=False)
    assert (entry.action, entry.affected_count) == ("nullified", 3)
    assert entry.details["nullified_site_years"] == [
        {"site": "Collison", "year": 2026, "row_num": 64},
        {"site": "NB Ind Hill", "year": 2025, "row_num": 63},
        {"site": "NB Ind Hill", "year": 2026, "row_num": 64},
    ]


# --- DEF-05 ------------------------------------------------------------------------------------


def test_def_05_keeps_the_first_row_of_each_duplicate() -> None:
    records = secchi_duplicates()
    extract = make_extract(lake_chemistry=records[::-1])  # order of arrival must not matter
    entry = entry_of(r.remediate_def_05(extract))
    assert sorted(x.row_num for x in extract.lake_chemistry) == list(range(658, 736, 2))
    assert entry.affected_count == 39
    assert entry.details["removed_by_year"] == {"2004": 37, "2022": 2}
    assert entry.details["sample_dates"][0] == "2004-05-05"
    assert len(entry.details["sample_dates"]) == 39


def test_def_05_only_removes_identical_secchi_readings() -> None:
    records = [
        lake("2004-05-05", 16.0, 658, "secchi_ft"),
        lake("2004-05-05", 16.5, 659, "secchi_ft"),
        lake("2004-05-09", 16.0, 660, "secchi_ft"),
        lake("2004-05-12", None, 661, "secchi_ft"),
        lake("2004-05-12", None, 662, "secchi_ft"),
        lake("2004-05-05", 1.46, 70, "chl"),
        lake("2004-05-05", 1.46, 71, "chl"),
    ]
    extract = make_extract(lake_chemistry=records)
    assert r.remediate_def_05(extract) is None
    assert len(extract.lake_chemistry) == 7


# --- DEF-06 ------------------------------------------------------------------------------------


def test_def_06_quarantines_the_five_audited_pairs_without_deleting() -> None:
    extract = make_extract(stream_chemistry=cross_site_records())
    result = r.remediate_def_06(extract)
    entry = entry_of(result)
    assert [(x.site, x.tp_ug_l) for x in extract.stream_chemistry] == [
        (x.site, x.tp_ug_l) for x in cross_site_records()
    ]
    assert all(x.flags == ["quarantined_cross_site_duplicate"] for x in extract.stream_chemistry)
    assert (entry.action, entry.requires_bcd_review, entry.affected_count) == ("flagged", True, 10)
    found = {(q["sample_date"], frozenset(q["sites"])) for q in result.quarantined}
    assert found == {(p[0], frozenset({p[1], p[4]})) for p in CROSS_SITE_PAIRS}
    latest = result.quarantined[-1]
    assert latest["tp_ug_l"] == 11.471160190911505
    assert [(x["site"], x["source_ref"]) for x in latest["records"]] == [
        ("Burnt Mill", "Stream Chemistry!AJ60"),
        ("Stone", "Stream Chemistry!C521"),
    ]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("Stone", "2026-12-04", 9.51), ("Haze", "2026-12-04", 9.51)),  # normal lab precision
        (("Stone", "2026-12-04", 11.4711601909), ("Haze", "2026-11-04", 11.4711601909)),  # dates
        (("Stone", "2026-12-04", 11.4711601909), ("Stone", "2026-12-04", 11.4711601909)),  # sites
        (("Stone", "2026-12-04", 11.4711601909), ("Haze", "2026-12-04", 11.4711601919)),  # values
        # 1996-04-30 and 2014-10-23 in the workbook: equal means of three two-decimal replicates
        (("USGS", "1996-04-30", 15.533333333333331), ("Dead", "1996-04-30", 15.533333333333333)),
        (("Stone", "2014-10-23", 8.806666666666667), ("USGS", "2014-10-23", 8.806666666666667)),
    ],
)
def test_def_06_ignores_coincidences(first: tuple, second: tuple) -> None:
    records = [stream(*first, "C40"), stream(*second, "F41")]
    extract = make_extract(stream_chemistry=records)
    assert r.remediate_def_06(extract) is None
    assert all(x.flags == [] for x in extract.stream_chemistry)


def test_def_06_discloses_the_coincidences_it_left_out() -> None:
    mean = 26.42 / 3
    extract = make_extract(
        stream_chemistry=[
            *cross_site_records(),
            stream("Stone", "2014-10-23", mean, "C273"),
            stream("USGS", "2014-10-23", mean, "R680"),
        ]
    )
    entry = entry_of(r.remediate_def_06(extract))
    assert entry.details["replicate_mean_coincidences"] == [
        {"sample_date": "2014-10-23", "sites": ["Stone", "USGS"], "tp_ug_l": mean}
    ]


# --- DEF-07 ------------------------------------------------------------------------------------


def test_def_07_computes_annual_statistics_from_samples_only() -> None:
    extract = make_extract(
        lake_chemistry=[
            lake("2025-05-01", 7.0, 740),
            lake("2025-07-01", 8.0, 741),  # exactly at the standard counts as attained
            lake("2025-09-01", 9.0, 742),
            lake("2025-10-01", None, 743),
            lake("2025-07-01", 20.0, 900, "secchi_ft"),
            lake("2026-05-01", 8.5, 744),
        ],
        raw_error_cells=error_cells("Lake Chemistry", "#DIV/0!", ["BS1"]),
        metadata={
            "lake_chemistry_summary": {
                "BM1": {"value": 8.509387769367768},
                "BS1": {"value": None, "error": "#DIV/0!"},
                "BX3": {"value": 8.523712528656322},
            }
        },
    )
    entry = entry_of(r.remediate_def_07(extract))
    stats = extract.metadata["lake_chemistry_remediated_stats"]
    assert list(stats) == ["2025", "2026"]
    assert (stats["2025"]["n_samples"], stats["2025"]["mean_ug_l"]) == (3, 8.0)
    assert stats["2025"]["sample_sd_ug_l"] == 1.0  # n - 1; the population SD would be 0.816
    assert stats["2025"]["pct_attainment"] == pytest.approx(200 / 3)
    assert stats["2026"]["sample_sd_ug_l"] is None
    assert extract.raw_error_cells == []
    assert extract.metadata["lake_chemistry_summary"]["BS1"]["error"] is None
    assert entry.cell_refs == ["BS1", "BM1", "BX3"]
    assert entry.affected_count == 3


def test_def_07_detects_the_mismatch_without_the_error_cell() -> None:
    extract = make_extract(
        lake_chemistry=[lake("2026-05-01", 8.5, 744)],
        metadata={"lake_chemistry_summary": {"BM1": 8.5094, "BX3": 8.5237}},
    )
    assert entry_of(r.remediate_def_07(extract)).cell_refs == ["BM1", "BX3"]


# --- DEF-08 ------------------------------------------------------------------------------------


def test_def_08_reports_bloat_and_flags_the_offset_profile() -> None:
    extract = make_extract(
        lake_chemistry=[lake("2026-04-15", 8.1, 767), lake("2026-05-06", 7.7, 768)],
        lake_probe=[
            *lake_probe_profile("2026-04-16", 3735),
            *lake_probe_profile("2026-05-06", 3743),
        ],
        metadata={
            "lake_probe_bloat": {
                "orphan_cells": 119596,
                "bounded_cells": 39008,
                "total_cells": 158604,
            }
        },
    )
    entry = entry_of(r.remediate_def_08(extract))
    assert len(extract.lake_probe) == 16
    flagged = {p.sample_date for p in extract.lake_probe if p.flags}
    assert flagged == {date(2026, 4, 16)}  # the recorded date itself is not altered
    result = extract.metadata["lake_probe_remediation"]
    assert result["bloat"]["counts_reconcile"] is True
    assert result["records_retained"] == 16
    assert result["date_offsets"] == [
        {"probe_date": "2026-04-16", "chemistry_date": "2026-04-15", "record_count": 8}
    ]
    assert (entry.action, entry.affected_count) == ("stripped", 8)
    assert entry.cell_refs == ["B3735:H3742"]


def test_def_08_recognises_bloat_from_the_sheet_extent_alone() -> None:
    extract = make_extract(sheet_summaries=[summary("Lake Probe", max_row=56161, max_col=2562)])
    assert entry_of(r.remediate_def_08(extract)).action == "stripped"


@pytest.mark.parametrize(
    ("probe_days", "chemistry_days", "flagged"),
    [
        (["2024-03-13"], ["2024-03-14"], True),  # probe a day early; also in the workbook
        (["2026-04-17"], ["2026-04-15"], False),  # two days apart
        (["2026-04-15", "2026-04-16"], ["2026-04-15"], False),  # that sample has its own profile
        (["2026-04-15"], ["2026-04-15"], False),
    ],
)
def test_def_08_pairs_only_unmatched_neighbouring_days(
    probe_days: list[str], chemistry_days: list[str], flagged: bool
) -> None:
    extract = make_extract(
        lake_chemistry=[lake(day, 8.0, 700 + i) for i, day in enumerate(chemistry_days)],
        lake_probe=[p for i, day in enumerate(probe_days) for p in lake_probe_profile(day, 40 * i)],
    )
    result = r.remediate_def_08(extract)
    assert (result is not None) is flagged
    if flagged:
        assert result.entry.action == "flagged"


# --- DEF-09 ------------------------------------------------------------------------------------


def test_def_09_flags_the_outlier_and_adds_the_missing_haze_visit() -> None:
    extract = make_extract(
        stream_probe=[
            *stone_and_haze_probes(outlier=True, haze_missing=True),
            probe("Reynolds", "2026-12-04", 59),
        ],
        stream_chemistry=[stream("Haze", "2026-12-04", 29.635329861840063, "I309")],
    )
    entry = entry_of(r.remediate_def_09(extract))
    flagged = [p for p in extract.stream_probe if "cond_outlier_review" in p.flags]
    assert [(p.site, p.cond_us_cm) for p in flagged] == [("Stone", 174.8)]
    [missing] = [p for p in extract.stream_probe if "missing_probe" in p.flags]
    assert (missing.site, missing.sample_date) == ("Haze", date(2026, 12, 4))
    assert (missing.do_mg_l, missing.temp_f, missing.ph, missing.cond_us_cm) == (None,) * 4
    assert [p.site for p in extract.stream_probe[-3:]] == ["Haze", "Haze", "Reynolds"]
    assert (entry.action, entry.affected_count) == ("flagged", 2)


def test_def_09_uses_three_sd_below_the_median_above_the_floor() -> None:
    steady = [
        probe("Stone", f"2020-01-{day:02d}", 40 + day, cond_us_cm=329.0 + day % 3)
        for day in range(1, 29)
    ]
    extract = make_extract(
        stream_probe=[*steady, probe("Stone", "2020-06-26", 146, cond_us_cm=273.5)]
    )
    r.remediate_def_09(extract)
    assert [p.cond_us_cm for p in extract.stream_probe if p.flags] == [273.5]


def test_def_09_does_not_apply_the_stone_screen_to_other_sites() -> None:
    extract = make_extract(
        stream_probe=[
            probe("M 665", "2026-04-15", 46, cond_us_cm=133.1),
            probe("Dead", "2015-04-08", 44, cond_us_cm=150.0),
        ]
    )
    assert r.remediate_def_09(extract) is None


def test_def_09_does_not_expect_a_probe_where_nobody_sampled() -> None:
    extract = make_extract(
        stream_probe=[probe("Collison", "2026-02-04", 119), probe("Haze", "2026-12-04", 256)]
    )
    assert r.remediate_def_09(extract) is None
    assert len(extract.stream_probe) == 2


def test_def_09_flags_an_existing_blank_row_instead_of_adding_one() -> None:
    extract = make_extract(stream_probe=[probe("Haze", "2026-12-04", 256, do_mg_l=None)])
    assert r.remediate_def_09(extract) is not None
    assert [p.flags for p in extract.stream_probe] == [["missing_probe"]]


# --- DEF-10 ------------------------------------------------------------------------------------


def test_def_10_strips_ref_errors_and_records_the_separator_contract() -> None:
    refs = [f"DS{row}" for row in range(8, 105)]
    unrelated = error_cells("Main Menu", "#REF!", ["W9"])
    extract = make_extract(
        raw_error_cells=error_cells("Flow-Rain-TP Comparison", "#REF!", refs) + unrelated,
        sheet_summaries=[summary("Flow-Rain-TP Comparison", error_cells={"#REF!": 97, "#N/A": 1})],
        flow_rain=flow_days(113.0, 109.0, 0.0, start=date(2025, 12, 30)),
    )
    entry = entry_of(r.remediate_def_10(extract))
    assert extract.raw_error_cells == unrelated
    assert extract.sheet_summaries[0].error_cells == {"#N/A": 1}
    assert (entry.affected_count, entry.cell_refs) == (97, ["DS8:DS104"])
    contract = extract.metadata["flow_rain_tp_remediation"]
    separator = contract["event_separator"]
    assert separator["index_base"] == 0
    assert separator["start_inclusive"] is True and separator["end_inclusive"] is True
    # The 0 cfs on 2026-01-01 is an empty day-366 slot, not a reading.
    assert contract["date_axis"]["last_date"] == "2025-12-31"


def test_def_10_works_from_the_sheet_tally_alone() -> None:
    extract = make_extract(
        sheet_summaries=[summary("Flow-Rain-TP Comparison", error_cells={"#REF!": 97})]
    )
    assert entry_of(r.remediate_def_10(extract)).affected_count == 97


# --- DEF-11 ------------------------------------------------------------------------------------


def test_def_11_strips_errors_and_floors_the_m665_rating() -> None:
    cells = [f"{column}{row}" for column in ("AZ", "BD") for row in (41, 42, 43)]
    extract = make_extract(
        trib_regressions=[m665_regression(), *empty_slot_regressions()],
        raw_error_cells=error_cells("Trib Flow Corr", "#DIV/0!", cells),
        flow_rain=flow_days(130.0, 111.0, 83.7),
    )
    entry = entry_of(r.remediate_def_11(extract))
    assert extract.raw_error_cells == []
    assert all(record.formula_errors == [] for record in extract.trib_regressions)
    m665 = extract.trib_regressions[0]
    # 27.88243638 / 0.24995646 from the workbook's own fit (the audit note says 110.26)
    assert m665.x_zero_intercept_cfs == pytest.approx(111.549, abs=1e-3)
    assert m665.slope * m665.x_zero_intercept_cfs + m665.intercept == pytest.approx(0, abs=1e-9)
    constraint = m665.rating_constraint
    assert constraint["floor_cfs"] == 0.0
    assert constraint["valid_above_usgs_cfs"] == m665.x_zero_intercept_cfs
    assert (constraint["lowest_usgs_cfs"], constraint["days_below_zero_flow"]) == (83.7, 2)
    assert (entry.action, entry.affected_count) == ("repaired", 7)


@pytest.mark.parametrize(
    ("slope", "intercept", "x_min", "flows", "constrained"),
    [
        (0.25, -27.9, None, [], True),  # nothing known about flow: constrain
        (0.25, -27.9, 102.0, [], True),  # crossing at 111.6 lies inside the fitted range
        (0.5164, -3.7307, 99.0, [113.0, 83.7], False),  # river never gets down to 7.2 cfs
        (0.5164, -3.7307, 99.0, [113.0, 0.0], False),  # an empty slot is not a dry river
        (0.1822, 1.0976, 107.0, [83.7], False),  # positive intercept
        (-0.2, -1.0, None, [], False),  # falling line has no positive crossing
    ],
)
def test_def_11_constrains_only_reachable_negative_flow(
    slope: float, intercept: float, x_min: float | None, flows: list[float], constrained: bool
) -> None:
    record = TribRegressionRecord(site="X", slope=slope, intercept=intercept, x_min_cfs=x_min)
    extract = make_extract(trib_regressions=[record], flow_rain=flow_days(*flows))
    assert (r.remediate_def_11(extract) is not None) is constrained
    assert hasattr(extract.trib_regressions[0], "rating_constraint") is constrained


# --- DEF-12 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("use_serial_text", [True, False])
def test_def_12_restores_the_eleven_numbers(use_serial_text: bool) -> None:
    extract = make_extract(
        moving_average_anomalies=[
            {"cell": cell, "raw_value": repr(value) if use_serial_text else shown}
            for cell, shown, value in MOVING_AVERAGE_CELLS
        ]
    )
    entry = entry_of(r.remediate_def_12(extract))
    repaired = extract.metadata["moving_average_remediated"]
    assert {item["cell"]: item["value"] for item in repaired} == {
        cell: value for cell, _, value in MOVING_AVERAGE_CELLS
    }
    assert extract.moving_average_anomalies == []
    assert (entry.affected_count, entry.cell_refs) == (11, ["K134:K144"])


def test_def_12_keeps_what_it_cannot_read_on_the_anomaly_list() -> None:
    unreadable = {"cell": "K150", "raw_value": "see note"}
    extract = make_extract(
        moving_average_anomalies=[{"cell": "K134", "raw_value": "16.5"}, unreadable]
    )
    assert entry_of(r.remediate_def_12(extract)).affected_count == 1
    assert extract.moving_average_anomalies == [unreadable]


# --- DEF-13 ------------------------------------------------------------------------------------


def test_def_13_nullifies_tokens_and_clears_the_broken_title() -> None:
    source = all_defects_extract()
    extract = make_extract(
        charts=source.charts,
        long_term_trend_errors=source.long_term_trend_errors,
        raw_error_cells=[c for c in source.raw_error_cells if c["sheet"] == "Long-Term Trends"],
        sheet_summaries=[s for s in source.sheet_summaries if s.name == "Long-Term Trends"],
    )
    entry = entry_of(r.remediate_def_13(extract))
    # The same 366 cells arrive through three fields and must be counted once.
    assert (entry.action, entry.affected_count) == ("nullified", 366)
    assert entry.raw_sample == "2 #DIV/0!, 364 #N/A"
    assert extract.raw_error_cells == []
    assert all(e["error"] is None and e["value"] is None for e in extract.long_term_trend_errors)
    assert extract.long_term_trend_errors[0]["original_error"] == "#DIV/0!"
    assert [chart.title for chart in extract.charts] == [None, "Lake TP"]


def test_def_13_clears_a_title_with_an_error_inside_it() -> None:
    title = "Average USGS Flow = #DIV/0!     Range = Min & Max"
    chart = ChartSpec(sheet="Long-Term Trends", chart_index=3, chart_type="line", title=title)
    extract = make_extract(charts=[chart])
    assert entry_of(r.remediate_def_13(extract)).raw_sample == title
    assert extract.charts[0].title is None


# --- DEF-14 ------------------------------------------------------------------------------------


def test_def_14_extends_the_calibration_through_2026_and_strips_broken_references() -> None:
    extract = make_extract(
        lake_tp_model=lake_tp_model(),
        lake_tp_calibration_meta={"formula": "=SUM(Q47:Q62)", "value": LEGACY_SSE},
        reference_constants=broken_reference_constants(),
        raw_error_cells=error_cells("Lake TP Model", "#REF!", LAKE_MODEL_REF_ERRORS),
    )
    entry = entry_of(r.remediate_def_14(extract))
    meta = extract.lake_tp_calibration_meta
    assert meta["remediated_sse"] == pytest.approx(FULL_SSE, rel=1e-12)
    assert meta["remediated_year_range"] == [2008, 2026]
    assert meta["remediated_n_years"] == 19
    assert meta["value"] == LEGACY_SSE
    assert extract.raw_error_cells == []
    constants = extract.reference_constants
    assert constants.broken_defined_names == []
    assert (constants.defined_names_total, constants.defined_names_valid) == (29, 5)
    assert [n["name"] for n in constants.raw_constants["defined_names"]] == [
        f"valid{i}" for i in range(5)
    ]
    assert constants.raw_constants["hypsography"] == [{"depth_ft": 0, "area_m2": 1.0}]
    assert entry.details["years_missing_from_legacy_sum"] == [2024, 2025, 2026]
    assert (entry.action, entry.affected_count) == ("extended", 1 + 24 + 24)
    assert entry.cell_refs == ["Q46", "Q102:Q109", "T102:T109", "JQ195:JQ202"]


@pytest.mark.parametrize("meta", [{"formula": "=SUM(Q47:Q62)"}, {"value": LEGACY_SSE}])
def test_def_14_detects_a_short_window_from_either_clue(meta: dict[str, Any]) -> None:
    extract = make_extract(lake_tp_model=lake_tp_model(), lake_tp_calibration_meta=meta)
    assert r.remediate_def_14(extract) is not None
    assert extract.lake_tp_calibration_meta["remediated_sse"] == pytest.approx(FULL_SSE)


# --- Pipeline and reports ----------------------------------------------------------------------


def test_pipeline_logs_all_fourteen_defects_in_order() -> None:
    dataset = remediate_workbook(all_defects_extract())
    log = dataset.correction_log
    assert log.total_defects == 14
    assert [entry.defect_id for entry in log.entries] == ALL_DEFECTS
    assert log.total_affected_records == sum(entry.affected_count for entry in log.entries)
    assert {e.defect_id for e in log.entries if e.requires_bcd_review} == {"DEF-06"}
    assert len(dataset.quarantined_records) == 5
    assert {q["defect_id"] for q in dataset.quarantined_records} == {"DEF-06"}
    assert dataset.extract.raw_error_cells == []
    assert all(s.error_cells == {} for s in dataset.extract.sheet_summaries)
    assert log.dataset_version == "2026.12.04-p0"


def test_pipeline_never_changes_the_callers_extract() -> None:
    extract = all_defects_extract()
    dataset = remediate_workbook(extract)
    assert extract == all_defects_extract()
    dataset.extract.metadata["lake_probe_bloat"]["orphan_cells"] = -1
    dataset.extract.stream_chemistry[0].flags.append("later edit")
    assert extract == all_defects_extract()


def test_pipeline_is_deterministic_and_survives_a_json_round_trip() -> None:
    first = remediate_workbook(all_defects_extract())
    reloaded = WorkbookExtract.model_validate_json(all_defects_extract().model_dump_json())
    second = remediate_workbook(reloaded)
    assert first.correction_log.generated_at == EXTRACTED_AT
    assert first.model_dump_json() == second.model_dump_json()
    for render in (render_correction_log_json, render_correction_log_markdown):
        assert render(first.correction_log) == render(second.correction_log)


def test_pipeline_is_idempotent() -> None:
    once = remediate_workbook(all_defects_extract())
    twice = remediate_workbook(once.extract)
    assert twice.extract == once.extract
    assert twice.correction_log.entries == []
    assert twice.quarantined_records == []


def test_pipeline_logs_only_the_defects_that_are_present() -> None:
    extract = clean_extract()
    extract.annual_averages = annual_averages(defective=True)
    extract.moving_average_anomalies = [{"cell": "K134", "raw_value": "16.5"}]
    log = remediate_workbook(extract).correction_log
    assert [entry.defect_id for entry in log.entries] == ["DEF-04", "DEF-12"]
    assert (log.total_defects, log.total_affected_records) == (2, 4)


@pytest.mark.parametrize("build", [clean_extract, make_extract])
def test_clean_input_passes_through_unchanged(build: Any) -> None:
    dataset = remediate_workbook(build())
    assert dataset.correction_log.entries == []
    assert dataset.correction_log.total_defects == 0
    assert dataset.correction_log.total_affected_records == 0
    assert dataset.quarantined_records == []
    assert dataset.extract == build()
    markdown = render_correction_log_markdown(dataset.correction_log)
    assert "No defects were found" in markdown


def test_pipeline_stamps_the_given_version_and_time() -> None:
    stamp = datetime(2027, 1, 2, 3, 4, tzinfo=UTC)
    log = remediate_workbook(make_extract(), "2027.01-p1", stamp).correction_log
    assert (log.dataset_version, log.generated_at) == ("2027.01-p1", stamp)


def test_json_report_is_complete_and_loads_back() -> None:
    log = remediate_workbook(all_defects_extract()).correction_log
    text = render_correction_log_json(log)
    assert CorrectionLog.model_validate(json.loads(text)) == log
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_markdown_report_has_one_row_and_one_section_per_defect() -> None:
    lines = render_correction_log_markdown(
        remediate_workbook(all_defects_extract()).correction_log
    ).splitlines()
    assert [line[2:8] for line in lines if line.startswith("| DEF-")] == ALL_DEFECTS
    assert [line[3:9] for line in lines if line.startswith("## ")] == ALL_DEFECTS
    assert [line for line in lines if line.endswith("| Required |")][0].startswith("| DEF-06")


def test_markdown_report_escapes_workbook_text_and_shortens_long_cell_lists() -> None:
    entry = DefectEntry(
        defect_id="DEF-99",
        title="a | b\n<script>",
        sheet="S",
        cell_refs=[f"A{n}" for n in range(1, 40, 2)],
        severity="low",
        action="flagged",
        affected_count=1,
        raw_sample="*x*",
        remediated_sample="y",
        rationale="z",
    )
    log = remediate_workbook(make_extract()).correction_log.model_copy(update={"entries": [entry]})
    text = render_correction_log_markdown(log)
    assert "| DEF-99 | a \\| b &lt;script> | S |" in text
    assert "\\*x\\*" in text
    assert "A23 and 8 more" in text
