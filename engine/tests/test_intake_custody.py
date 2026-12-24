"""Bi-weekly intake, the QA gate, and the custody archive.

Expected values are copied from the real files or worked out by hand here. The synthetic lab sheet
repeats the layout and numbers of ``PRSFH Lab Data 260825 Lake & Tribs.xls``; tests on the real files
skip where ``.local_ref`` is absent, as in CI.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from plia_engine.contracts import (
    LakeChemistryRecord,
    LakeProbeRecord,
    StreamChemistryRecord,
    StreamProbeRecord,
)
from plia_engine.custody import CustodyArchive, CustodyImmutabilityError
from plia_engine.db.seed import STATIONS
from plia_engine.extract import extract_workbook
from plia_engine.intake import (
    IntakeError,
    evaluate_intake_qa,
    parse_bcd_sonde_csv,
    parse_mdnr_lab_file,
)
from plia_engine.intake.parsers import agree_when_rounded, cell_date, workbook_site
from plia_engine.intake.qa_gate import relative_standard_deviation

LOCAL_REF = Path(__file__).resolve().parents[2] / ".local_ref"
LAB_XLS = LOCAL_REF / "PRSFH Lab Data 260825 Lake & Tribs.xls"
DECEMBER = LOCAL_REF / "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
AUG_13 = date(2026, 8, 13)
RECEIVED = date(2026, 12, 24)


def local(path: Path) -> Path:
    if not path.is_file():
        pytest.skip(f"{path.name} is not in .local_ref")
    return path


# --- Synthetic lab file --------------------------------------------------------------------------

STONE = [(1727, 0.045, 8.019084146211434), (1735, 0.044, 7.845174601051168)]
STONE_OUTLIER = (2009, 0.068, 12.019003684897534)
STONE_AVERAGE = 7.932129373631301
LAKE_ANN = [
    (1677, 0.072, 12.714641865538592),
    (1645, 0.074, 13.062460955859123),
    (1718, 0.073, 12.888551410698858),
]
LAKE_SUR = [
    (1633, 0.041, 7.323445965570373),
    (1785, 0.037, 6.627807784929312),
    (2004, 0.036, 6.453898239769047),
]


def lab_rows(*blocks: tuple[str, Any, list[tuple[Any, ...]], float | None]) -> list[list[Any]]:
    """The lab sheet: metadata, header in row 7, then three bottles per site from row 8."""
    rows: list[list[Any]] = [
        [None] * 8 + ["Lab Repeat Percent ", 15.0, "%"],
        [None, "Jenway Source Directory   ", "S:\\FIS\\PLIA Stuff"],
        [None, "Jenway File Name  ", "260825 Lake & Tribs"],
        [None, "Measure Date  ", datetime(2026, 8, 25)],
        [],
        [],
        [None, "Site Name", "Sample Date", "Bottle", "Abs", "Dilution", "L or H", "TP", None]
        + ["Average", None, "Lake Results", "Values", None, "Tributary Results", "Values"],
    ]
    for site, day, bottles, average in blocks:
        for index, (bottle, absorbance, tp) in enumerate(bottles):
            shown = average if index == 1 else None
            rows.append([None, site, day, bottle, absorbance, 1.0, "L", tp, "", shown])
    return rows


def as_xlsx(rows: list[list[Any]]) -> bytes:
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    book.active.title = "Lake & Trib TP Values"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


STANDARD = (
    ("Lake Sur", datetime(2026, 8, 13), LAKE_SUR, 6.801717330089577),
    ("Stone", datetime(2026, 8, 13), [*STONE, STONE_OUTLIER], STONE_AVERAGE),
    ("Lake Ann Rd", datetime(2026, 8, 13), LAKE_ANN, 12.888551410698858),
)


def test_lab_file_keeps_every_bottle_and_the_average_the_lab_reported() -> None:
    rows = lab_rows(*STANDARD)
    rows[11] += [None, None, "Omitting sample 2009"]  # beside the second Stone bottle
    parsed = parse_mdnr_lab_file(as_xlsx(rows), "lab.xlsx")

    lake, stone, m665 = parsed.records
    assert isinstance(lake, LakeChemistryRecord)
    assert (lake.parameter, lake.value, lake.sample_date) == ("sur_tp", 6.801717330089577, AUG_13)
    assert (stone.site, stone.tp_ug_l, stone.source_ref) == (
        "Stone",
        STONE_AVERAGE,
        "Lake & Trib TP Values!11:13",
    )
    # The lab averaged two bottles and left the third out; both facts have to survive.
    assert [(b["bottle"], b["used"]) for b in stone.replicates] == [
        ("1727", True),
        ("1735", True),
        ("2009", False),
    ]
    assert stone.lab_notes == ["Omitting sample 2009"]
    # Despite its name this site is the workbook's M 665, not Reynolds, the Lake Ann outlet.
    assert m665.site == "M 665"
    assert parsed.metadata == {
        "lab_repeat_limit_pct": 15.0,
        "lab_run": "260825 Lake & Tribs",
        "measured_on": "2026-08-25",
    }
    assert parsed.issues == []


def test_lab_csv_with_rounded_numbers_reads_the_same() -> None:
    text = (
        "Site Name,Sample Date,Bottle,TP,Average\n"
        "Stone,8/13/2026,1727,8.02,\n"
        "Stone,8/13/2026,1735,7.85,7.93\n"
        "Stone,8/13/2026,2009,12.02,\n"
    )
    (stone,) = parse_mdnr_lab_file(text.encode(), "lab.csv").records
    assert (stone.sample_date, stone.tp_ug_l) == (AUG_13, 7.93)
    assert [b["used"] for b in stone.replicates] == [True, True, False]


@pytest.mark.parametrize(
    "text", ["13-Aug-26", "13-AUG-2026", "13 August 2026", "August 13, 2026", "Aug 13, 26"]
)
def test_dates_that_name_the_month_are_read(text: str) -> None:
    """The lab's sheet shows its dates as 13-Aug-26, so that is what Excel writes to a CSV."""
    lab = f'Site Name,Sample Date,Bottle,TP\nStone,"{text}",1727,8.02\n'
    (stone,) = parse_mdnr_lab_file(lab.encode(), "lab.csv").records
    assert stone.sample_date == AUG_13


@pytest.mark.parametrize("text", ["13-Aux-26", "31-Feb-26", "13-Aug", "Aug-26", "Aug 13?"])
def test_text_that_only_resembles_a_date_is_not_one(text: str) -> None:
    assert cell_date(text) is None


def test_rows_that_cannot_be_records_are_listed_not_dropped() -> None:
    day = datetime(2026, 8, 13)
    parsed = parse_mdnr_lab_file(
        as_xlsx(
            lab_rows(
                ("Brundage Creek", day, LAKE_ANN, None),
                ("Lake Mid", None, LAKE_SUR, None),
                ("Haze", day, [(None, None, None)] * 3, None),  # unused template rows
            )
        ),
        "lab.xlsx",
    )
    assert parsed.records == []
    assert [issue["reason"] for issue in parsed.issues] == [
        "unknown site 'Brundage Creek'",
        "no usable sample date",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Site Name,Sample Date,Rep 1 (ug/L),Rep 2 (ug/L),Rep 3 (ug/L)\n"
        "Haze,8/13/2026,9,10,11\nDead,,,,\n",
        "Station\tDate\tTP1\tTP2\tTP3\tAverage (µg/L)\nHaze Road\t2026-8-13 09:30\t9\t10\t11\t10\n",
        "Location,Collection Date,Total Phosphorus (ug/L)\nhaze,08-13-26,10\n",
        "site,replicate,result\nHaze,1,9\nHaze,2,10\nHaze,3,11\n",
        "Site,Date,Bottle A,Bottle B,Bottle C,TP\nHaze,,9,10,11,10\n",
    ],
    ids=["column per bottle", "tabs", "result only", "no date column", "blank date"],
)
def test_lab_results_in_every_layout_the_portal_takes(text: str) -> None:
    (haze,) = parse_mdnr_lab_file(text.encode(), "lab.csv", sample_date=AUG_13).records
    assert (haze.site, haze.sample_date, haze.tp_ug_l) == ("Haze", AUG_13, 10.0)


def test_samples_in_columns_stay_apart_and_keep_the_average_given() -> None:
    text = "Site,Date,Rep 1,Rep 2,Rep 3,TP\nHaze,8/13/2026,9,10,14,9.5\nHaze,8/13/2026,9,10,11,\n"
    first, second = parse_mdnr_lab_file(text.encode(), "lab.csv").records
    assert (first.tp_ug_l, [b["used"] for b in first.replicates]) == (9.5, [True, True, False])
    assert (second.tp_ug_l, second.source_ref) == (10.0, "CSV!3:3")


def test_averaging_adds_no_decimals_that_look_like_lab_precision() -> None:
    """In floating point the mean of 7, 7.1 and 7.2 is 7.1000000000000005."""
    text = b"Site,Date,Rep 1,Rep 2,Rep 3\nHaze,8/13/2026,7,7.1,7.2\nStone,8/13/2026,7,7.1,7.2\n"
    records = parse_mdnr_lab_file(text, "lab.csv").records
    assert [r.tp_ug_l for r in records] == [7.1, 7.1]
    # Two rounded results often agree by chance. Only long decimals are worth a second look.
    decisions = evaluate_intake_qa(records, as_of=RECEIVED).decisions
    assert [f.code for d in decisions for f in d.findings] == []


def test_the_day_of_an_upload_does_not_replace_a_date_that_cannot_be_read() -> None:
    text = b"Site,Date,TP\nHaze,Aug 13?,10\nStone,,11\n"
    haze, stone = parse_mdnr_lab_file(text, "lab.csv", sample_date=AUG_13).records
    assert (haze.sample_date, stone.sample_date) == (None, AUG_13)

    text = b"Date,Site,pH\nAug 13?,Haze,8.1\n,Stone,8.2\n"
    parsed = parse_bcd_sonde_csv(text, "sonde.csv", sample_date=AUG_13)
    assert [(r.site, r.sample_date) for r in parsed.records] == [("Stone", AUG_13)]
    assert [issue["reason"] for issue in parsed.issues] == ["no usable sample date"]


def test_a_lake_result_without_its_layer_is_not_a_stream_sample() -> None:
    parsed = parse_mdnr_lab_file(b"Site,Date,TP\nBig Platte Lake,8/13/2026,8\n", "lab.csv")
    assert parsed.records == []
    assert "write Lake Sur, Lake Mid or Lake Bot" in parsed.issues[0]["reason"]


def test_every_name_of_a_station_is_understood() -> None:
    for station in STATIONS:
        for name in (station.name, station.label, *station.aliases):
            assert workbook_site(name.upper()) == station.site


def test_two_records_of_one_result_agree_whichever_was_rounded() -> None:
    assert agree_when_rounded(11.123456789012345, 11.12)
    assert agree_when_rounded(11.12, 11.123456789012345)
    assert not agree_when_rounded(8.3, 8.34)  # results are typed to 0.01, so 8.3 means 8.30
    assert agree_when_rounded(8.3, 8.34, least_digits=0)


def test_unrelated_file_is_refused() -> None:
    with pytest.raises(IntakeError, match="no sheet has"):
        parse_mdnr_lab_file(b"a,b\n1,2\n", "other.csv")
    with pytest.raises(ValueError, match="filename is required"):
        parse_mdnr_lab_file(b"a,b\n")


# --- Sonde ---------------------------------------------------------------------------------------


def test_sonde_profile_and_stream_readings_in_workbook_units() -> None:
    text = (
        "Kor export\n"
        "Date (MM/DD/YYYY),Time (HH:mm:ss),Site Name,Depth m,Temp °C,ODO % sat,ODO mg/L,"
        "Cond µS/cm,SpCond µS/cm,pH,pH mV,ORP mV\n"
        "08/13/2026,10:01:00,Platte Lake,0,25,110,9.29,297,298,8.49,-80,-161.5\n"
        "08/13/2026,10:05:00,Platte Lake,27.432,10,0,0,250,334.5,7.49,-20,-357\n"
        "08/13/2026,11:30:00,Vet's Park,,18.5,100,9.73,300,336.8,8.23,-70,\n"
        "08/13/2026,11:45:00,Mystery Creek,,18.5,100,9.73,300,336.8,8.23,-70,\n"
    )
    parsed = parse_bcd_sonde_csv(text, "sonde.csv")
    surface, bottom, stream = parsed.records
    assert isinstance(surface, LakeProbeRecord)
    assert (surface.depth_ft, surface.temp_f, surface.do_mg_l) == (0, 77.0, 9.29)
    assert (bottom.depth_ft, bottom.temp_f, bottom.do_mg_l) == (90.0, 50.0, 0.0)
    # Specific conductance, not the raw conductivity in the column before it.
    assert (surface.cond_us_cm, surface.orp_mv, surface.ph) == (298, -161.5, 8.49)
    assert isinstance(stream, StreamProbeRecord)
    assert (stream.site, stream.temp_f, stream.raw_do) == ("Vet's", 65.3, "9.73")
    assert [i["reason"] for i in parsed.issues] == ["unknown site 'Mystery Creek'"]
    assert parsed.metadata["ignored_columns"] == ["ODO % sat", "Cond µS/cm", "pH mV"]
    assert evaluate_intake_qa(parsed.records, as_of=RECEIVED).verdict == "accepted"


def test_unused_rows_of_a_sonde_template_are_skipped() -> None:
    text = (
        "Sample Date,Site Name,Depth (ft),Temp (F),DO (mg/L),ORP (mV),SpCond (uS/cm),pH\n"
        ",Platte Lake,0,39.2,11.5,120,300,8.1\n"
        ",Platte Lake,7.5,,,,,\n"
    )
    parsed = parse_bcd_sonde_csv(text, "sonde.csv", sample_date=AUG_13)
    (surface,) = parsed.records
    assert (surface.sample_date, surface.depth_ft, surface.cond_us_cm) == (AUG_13, 0.0, 300.0)
    assert parsed.issues == []


def test_sonde_export_may_be_utf16_and_use_millisiemens() -> None:
    text = "Date,Site,SPC (mS/cm)\n2026-08-13,Stone,0.3259\n"
    (record,) = parse_bcd_sonde_csv(text.encode("utf-16")).records
    assert record.cond_us_cm == 325.9


@pytest.mark.parametrize("column", ["Temp", "Depth", "DO", "SpCond"])
def test_sonde_column_without_a_unit_is_refused(column: str) -> None:
    with pytest.raises(IntakeError, match=f"do not state a unit: {column}"):
        parse_bcd_sonde_csv(f"Date,Site,pH,{column}\n8/13/2026,Stone,8.1,18\n")


def test_oxygen_turned_into_a_1900_date_is_quarantined_with_the_real_number() -> None:
    # 11.56 mg/L under a date format shows as January 11, 1900, 13:26:24 (audit DEF-01).
    text = "Date,Site,DO (mg/L),pH\n12/2/2025,Reynolds,1/11/1900 13:26:24,8.1\n"
    report = evaluate_intake_qa(parse_bcd_sonde_csv(text).records, as_of=RECEIVED)
    (decision,) = report.decisions
    (finding,) = decision.findings
    assert (decision.status, finding.code) == ("quarantined", "date_formatted_value")
    assert finding.evidence["decoded"] == pytest.approx(11.56)
    assert decision.record.do_mg_l is None  # suggested, not applied


# --- QA gate -------------------------------------------------------------------------------------


def stream(site: str, value: float | None, day: date | None = AUG_13, **extra: Any) -> Any:
    raw = extra.pop("raw_value", None if value is None else repr(value))
    return StreamChemistryRecord(
        site=site, sample_date=day, tp_ug_l=value, raw_value=raw, row_num=1, **extra
    )


def lake(value: float, parameter: str = "mid_tp", **extra: Any) -> LakeChemistryRecord:
    return LakeChemistryRecord(
        sample_date=AUG_13, parameter=parameter, value=value, row_num=1, **extra
    )


def bottles(*values: float, first: int = 1) -> list[dict[str, Any]]:
    return [
        {"bottle": str(number), "tp_ug_l": value, "used": True}
        for number, value in enumerate(values, start=first)
    ]


def codes(*records: Any, **options: Any) -> list[list[str]]:
    report = evaluate_intake_qa(records, as_of=RECEIVED, **options)
    return [[finding.code for finding in d.findings if finding.blocking] for d in report.decisions]


def test_real_stone_triplicate_fails_and_explains_the_bottle_the_lab_left_out() -> None:
    parsed = parse_mdnr_lab_file(as_xlsx(lab_rows(*STANDARD)), "lab.xlsx")
    report = evaluate_intake_qa(parsed.records, as_of=RECEIVED)
    assert [d.status for d in report.decisions] == ["accepted", "quarantined", "accepted"]
    ((_, stone, _),) = (report.decisions,)
    (finding,) = stone.findings
    # Mean 9.2944, sample SD 2.3612.
    assert finding.evidence["rsd"] == pytest.approx(0.25404, abs=1e-5)
    assert finding.evidence["excluded_by_lab"] == ["2009"]
    assert finding.evidence["rsd_of_kept_bottles"] == pytest.approx(0.0155, abs=1e-4)
    assert report.verdict == "quarantined"
    assert stone.record.flags == ["lab_excluded_replicate", "qa:replicate_rsd"]


def test_rsd_limit_uses_the_sample_standard_deviation() -> None:
    # 8.5, 10, 11.5: mean 10, sample SD exactly 1.5. The population SD would be 1.22.
    assert relative_standard_deviation([8.5, 10, 11.5]) == pytest.approx(0.15)
    just_over = [8.4, 10.0, 11.6]
    just_under = [8.6, 10.0, 11.4]
    assert codes(stream("Stone", 10.0, replicates=bottles(*just_over))) == [["replicate_rsd"]]
    assert codes(stream("Stone", 10.0, replicates=bottles(*just_under))) == [[]]


def test_average_that_no_bottles_give_is_quarantined() -> None:
    parsed = parse_mdnr_lab_file(
        as_xlsx(lab_rows(("Haze", datetime(2026, 8, 13), LAKE_ANN, 9.9))), "lab.xlsx"
    )
    assert codes(*parsed.records) == [["average_not_reproduced"]]


def test_summary_that_disagrees_with_the_bottles_is_quarantined() -> None:
    rows = lab_rows(("Haze", datetime(2026, 8, 13), LAKE_ANN, 12.888551410698858))
    rows[7] += [None, None, None, None, "Haze", 13.642159439726674]  # Carter's average
    parsed = parse_mdnr_lab_file(as_xlsx(rows), "lab.xlsx")
    assert codes(*parsed.records) == [["summary_mismatch"]]
    rows[7][-1] = 12.888551410698858
    assert codes(*parse_mdnr_lab_file(as_xlsx(rows), "lab.xlsx").records) == [[]]


DEC_4 = 11.471160190911505


def test_december_stone_and_burnt_mill_duplicate_is_quarantined_at_both_sites() -> None:
    result = codes(stream("Stone", DEC_4), stream("Haze", 29.635329861840063))
    assert result == [[], []]
    result = codes(stream("Stone", DEC_4), stream("Burnt Mill", DEC_4), stream("Haze", 9.123456789))
    assert result == [["cross_site_duplicate"], ["cross_site_duplicate"], []]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (stream("Stone", 11.47), stream("Burnt Mill", 11.47)),  # rounded values often agree
        (stream("Stone", DEC_4), stream("Burnt Mill", DEC_4, date(2026, 8, 14))),
        (stream("Stone", DEC_4), stream("Burnt Mill", DEC_4 * (1 + 1e-11))),
        (lake(DEC_4, "sur_tp"), lake(DEC_4, "mid_tp")),  # one site, two depths
    ],
)
def test_ordinary_agreement_is_not_a_cross_site_duplicate(first: Any, second: Any) -> None:
    assert codes(first, second) == [[], []]


def test_duplicate_is_also_found_against_records_on_file() -> None:
    assert codes(stream("Burnt Mill", DEC_4), existing_records=[stream("Stone", DEC_4)]) == [
        ["cross_site_duplicate"]
    ]


def test_reviewer_is_told_when_each_site_has_its_own_bottles() -> None:
    average = 11.207425807482963
    own = [11.149455959096207, 11.323365504256472, 11.149455959096207]

    def evidence(*records: Any) -> list[bool]:
        report = evaluate_intake_qa(records, as_of=RECEIVED)
        assert all(d.status == "quarantined" for d in report.decisions)
        return [d.findings[0].evidence["independent_replicates"] for d in report.decisions]

    haze = stream("Haze", average, replicates=bottles(*own, first=1))
    vets = stream("Vet's", average, replicates=bottles(*own, first=4))
    same_bottles = stream("Vet's", average, replicates=bottles(*own, first=1))
    assert evidence(haze, vets) == [True, True]
    assert evidence(haze, same_bottles) == [False, False]
    assert evidence(haze, stream("Vet's", average)) == [False, False]


def test_stream_phosphorus_above_25_goes_to_wet_weather() -> None:
    records = [stream("Haze", 29.64), stream("Stone", 25.0), stream("Dead", 25.01), lake(30.0)]
    report = evaluate_intake_qa(records, as_of=RECEIVED)
    assert [d.routed_to_wet_weather for d in report.decisions] == [True, False, True, False]
    assert [d.record.is_storm for d in report.decisions[:3]] == [True, False, True]
    assert report.verdict == "accepted"  # routing is not a fault


@pytest.mark.parametrize(
    ("record", "code"),
    [
        (stream("Stone", 9.0, None), "missing_date"),
        (stream("Stone", 9.0, date(1900, 1, 11)), "implausible_date"),
        (stream("Stone", 9.0, date(2027, 8, 13)), "implausible_date"),
        (stream("Collison", 0.0), "zero_padding"),
        (stream("Stone", 501.0), "out_of_range"),
        (stream("Stone", -0.4), "out_of_range"),
        (stream("Stone", None), "missing_value"),
        (stream("Stone", None, raw_value="ND"), "not_a_number"),
        (StreamProbeRecord(site="Stone", sample_date=AUG_13, ph=0.0, row_num=1), "zero_padding"),
        (StreamProbeRecord(site="Stone", sample_date=AUG_13, do_mg_l=0, row_num=1), "zero_padding"),
        (
            StreamProbeRecord(site="Stone", sample_date=AUG_13, do_mg_l=95, row_num=1),
            "out_of_range",
        ),
        (StreamProbeRecord(site="Stone", sample_date=AUG_13, row_num=1), "no_readings"),
        (LakeProbeRecord(sample_date=AUG_13, depth_ft=300, ph=8, row_num=1), "out_of_range"),
    ],
)
def test_impossible_values_are_quarantined(record: Any, code: str) -> None:
    assert codes(record) == [[code]]


def test_bottom_water_without_oxygen_is_a_real_reading() -> None:
    bottom = LakeProbeRecord(sample_date=AUG_13, depth_ft=90, do_mg_l=0.0, orp_mv=0.0, row_num=1)
    assert codes(bottom) == [[]]


def test_importing_the_same_sample_twice_is_blocked() -> None:
    assert codes(stream("Stone", 7.93), stream("Stone", 8.1)) == [["repeated_in_file"]] * 2
    report = evaluate_intake_qa(
        [stream("Stone", STONE_AVERAGE), stream("Haze", 11.61)],
        existing_records=[stream("Stone", 7.93), stream("Haze", 12.4)],
        as_of=RECEIVED,
    )
    findings = [d.findings[0] for d in report.decisions]
    assert [f.code for f in findings] == ["already_on_file", "already_on_file"]
    # 7.93 is how the workbook writes 7.932129...; 12.4 is a different result.
    assert [f.evidence["agrees"] for f in findings] == [True, False]


def test_gate_leaves_the_submitted_records_alone_and_reports_json() -> None:
    record = stream("Haze", 0.0)
    before = record.model_dump()
    report = evaluate_intake_qa([record], as_of=RECEIVED)
    assert record.model_dump() == before
    assert report.quarantined[0].flags == ["qa:zero_padding"]
    assert json.loads(json.dumps(report.summary()))["findings"] == {"zero_padding": 1}
    assert evaluate_intake_qa([]).verdict == "quarantined"  # an empty file proves nothing


# --- Custody -------------------------------------------------------------------------------------


@pytest.fixture
def raw_file(tmp_path: Path) -> Path:
    path = tmp_path / "PRSFH Lab Data 260825 Lake & Tribs.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0 original lab bytes")
    return path


def make_release(archive: CustodyArchive, raw_file: Path, release_id: str = "2026-08-25") -> Any:
    return archive.create_release(
        release_id,
        [raw_file],
        {"b": 2, "a": [1, None]},
        actor="rdprokes",
        qa_verdict="quarantined",
        qa_summary={"quarantined": 1},
        released_at=datetime(2026, 8, 26, 14, tzinfo=UTC),
    )


def rewrite(path: Path, content: bytes) -> None:
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    path.write_bytes(content)


def test_release_holds_the_original_and_hashes_every_file(tmp_path: Path, raw_file: Path) -> None:
    book = tmp_path / "dist.xlsx"
    book.write_bytes(as_xlsx([["plain"]]))
    archive = CustodyArchive(tmp_path / "custody")
    release = archive.create_release(
        "2026-08-25",
        [raw_file],
        {"value": 1},
        actor="rdprokes",
        qa_verdict="accepted",
        xlsx_path=book,
    )
    assert release.path == tmp_path / "custody" / "releases" / "2026-08-25"
    assert (release.path / "raw" / raw_file.name).read_bytes() == raw_file.read_bytes()

    content = (release.path / "manifest.json").read_bytes()
    manifest = json.loads(content)
    assert release.manifest_sha256 == hashlib.sha256(content).hexdigest()
    assert (manifest["actor"], manifest["qa_verdict"]) == ("rdprokes", "accepted")
    assert datetime.fromisoformat(manifest["released_at"]).tzinfo is not None
    assert {f["path"]: f["sha256"] for f in manifest["files"]} == {
        name: hashlib.sha256((release.path / name).read_bytes()).hexdigest()
        for name in ("canonical_snapshot.json", "dist.xlsx", f"raw/{raw_file.name}")
    }
    assert archive.verify_release_integrity("2026-08-25") is True


def test_existing_release_is_never_overwritten(tmp_path: Path, raw_file: Path) -> None:
    archive = CustodyArchive(tmp_path / "custody")
    release = make_release(archive, raw_file)
    before = (release.path / "manifest.json").read_bytes()
    raw_file.write_bytes(b"a different file")
    with pytest.raises(CustodyImmutabilityError, match="already exists"):
        make_release(archive, raw_file)
    assert (release.path / "manifest.json").read_bytes() == before
    assert archive.verify_release_integrity("2026-08-25")
    assert [p.name for p in archive.releases_dir.iterdir()] == ["2026-08-25"]


@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        (lambda p: rewrite(p / "canonical_snapshot.json", b"{}"), "canonical_snapshot.json was"),
        (lambda p: (p / "raw" / "extra.txt").write_text("x"), "raw/extra.txt was added"),
        (lambda p: rewrite(p / "manifest.json", (p / "manifest.json").read_bytes() + b" "), "man"),
        (lambda p: rewrite(p / "manifest.json", b"not json"), "missing or unreadable"),
    ],
)
def test_any_later_change_is_detected(
    tmp_path: Path, raw_file: Path, damage: Any, problem: str
) -> None:
    archive = CustodyArchive(tmp_path / "custody")
    damage(make_release(archive, raw_file).path)
    assert archive.verify_release_integrity("2026-08-25") is False
    (found,) = archive.integrity_problems("2026-08-25")
    assert problem in found


def test_missing_or_renamed_files_are_detected(tmp_path: Path, raw_file: Path) -> None:
    archive = CustodyArchive(tmp_path / "custody")
    release = make_release(archive, raw_file)
    original = release.path / "raw" / raw_file.name
    original.chmod(stat.S_IWRITE | stat.S_IREAD)
    original.rename(original.with_name("renamed.xls"))
    assert len(archive.integrity_problems("2026-08-25")) == 2
    assert archive.verify_release_integrity("2026-09-01") is False  # never released
    # A whole bundle passed off under another ID.
    shutil.copytree(make_release(archive, raw_file, "r2").path, archive.releases_dir / "r3")
    assert archive.verify_release_integrity("r2") is True
    assert archive.verify_release_integrity("r3") is False


@pytest.mark.parametrize("release_id", ["", "../escape", "a/b", "a\\b", "r1.", ".hidden", "C:x"])
def test_unsafe_release_ids_are_refused(tmp_path: Path, raw_file: Path, release_id: str) -> None:
    with pytest.raises(ValueError, match="may hold only"):
        make_release(CustodyArchive(tmp_path / "custody"), raw_file, release_id)


def test_failed_release_leaves_nothing_behind(tmp_path: Path, raw_file: Path) -> None:
    archive = CustodyArchive(tmp_path / "custody")
    with pytest.raises(FileNotFoundError):
        make_release(archive, tmp_path / "missing.xls")
    assert list(archive.releases_dir.iterdir()) == []
    with pytest.raises(ValueError, match="Out of range float values"):
        archive.create_release("r", [raw_file], {"x": float("nan")}, actor="a", qa_verdict="b")
    assert list(archive.releases_dir.iterdir()) == []
    with pytest.raises(ValueError, match="not macro-free"):
        archive.create_release("r", [raw_file], {}, actor="a", qa_verdict="b", xlsx_path=raw_file)
    with pytest.raises(ValueError, match="needs an actor"):
        archive.create_release("r", [raw_file], {}, actor=" ", qa_verdict="b")


# --- Real files ----------------------------------------------------------------------------------

#: The 2026-08-13 results as PLIA typed them into the December 2026 workbook, read off its cells
#: Lake Chemistry C774:E774 and Stream Chemistry row by row.
TYPED_BY_PLIA = {
    "sur_tp": 6.8,
    "mid_tp": 8.66,
    "bot_tp": 10.11,
    "Stone": 7.93,
    "Vet's": 11.56,
    "Haze": 11.61,
    "Carter": 13.64,
    "Pioneer": 11.9,
    "USGS": 12.42,
    "Dead": 14.16,
    "M 665": 12.89,
    "Reynolds": 8.89,
    "Burnt Mill": 11.21,
}


def test_real_lab_xls_matches_what_plia_typed() -> None:
    parsed = parse_mdnr_lab_file(local(LAB_XLS))
    found = {
        getattr(r, "site", None) or r.parameter: getattr(r, "tp_ug_l", None) or r.value
        for r in parsed.records
    }
    assert {name: round(value, 2) for name, value in found.items()} == TYPED_BY_PLIA
    assert {r.sample_date for r in parsed.records} == {AUG_13}
    assert all(len(r.replicates) == 3 for r in parsed.records)
    assert parsed.issues == []
    report = evaluate_intake_qa(parsed.records, as_of=date(2026, 8, 25))
    assert [r.site for r in report.quarantined] == ["Stone"]
    assert len(report.accepted) == 12


def test_gate_finds_the_audited_defects_in_the_whole_history() -> None:
    """The raw December workbook, 1989 to 2026, through the gate as if it arrived today."""
    raw = extract_workbook(local(DECEMBER))
    history = [*raw.lake_chemistry, *raw.lake_probe, *raw.stream_chemistry, *raw.stream_probe]
    summary = evaluate_intake_qa(history, as_of=RECEIVED).summary()
    found = summary["findings"]
    assert found["date_formatted_value"] == 20  # DEF-01, Reynolds
    assert found["missing_date"] == 1  # DEF-02, NewSite4
    assert found["repeated_in_file"] == 2 * 39  # DEF-05, both rows of each pair
    twins = {
        (d["record"].split()[-2], tuple(d["evidence"]["sites"]))
        for d in summary["details"]
        if d["code"] == "cross_site_duplicate"
    }
    assert {  # DEF-06
        ("2023-05-31", ("Dead", "Stone")),
        ("2023-05-31", ("Carter", "Pioneer")),
        ("2024-01-05", ("Carter", "Vet's")),
        ("2024-05-17", ("Carter", "Stone")),
        ("2026-12-04", ("Burnt Mill", "Stone")),
    } <= twins
    # No plausible reading in 37 years of data is rejected as physically impossible.
    assert "out_of_range" not in found
