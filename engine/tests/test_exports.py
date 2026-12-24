"""The macro-free workbook and the compliance PDF."""

from __future__ import annotations

import re
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from plia_engine.contracts import (
    AnnualAverageRecord,
    CorrectionLog,
    DefectEntry,
    LakeChemistryRecord,
    LakeProbeRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    StreamProbeRecord,
    WarningEntry,
    WorkbookExtract,
)
from plia_engine.exports import export_compliance_pdf, export_macro_free_xlsx, macro_free_problems
from plia_engine.exports.pdf_packet import _BODY_WIDTH, _text_width, _wrap
from plia_engine.extract import extract_workbook
from plia_engine.remediate import remediate_workbook

DECEMBER = (
    Path(__file__).resolve().parents[2]
    / ".local_ref"
    / "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
)
SHEETS = [
    "Warning Summary",
    "Lake Chemistry",
    "Lake Probe",
    "Stream Chemistry",
    "Stream Probe",
    "Annual Averages",
    "Correction Log",
    "Custody Metadata",
]
ERROR_CODES = ("#REF!", "#DIV/0!", "#N/A", "#VALUE!", "#NAME?", "#NUM!", "#NULL!")


def make_dataset(**changes: Any) -> RemediatedDataset:
    day = date(2026, 12, 4)
    fields: dict[str, Any] = {
        "warnings": [
            WarningEntry(
                site="Haze",
                parameter="tp",
                last_value=29.6353,
                last_date=day,
                yellow_threshold=17.98,
                red_threshold=22.66,
                status="red",
            ),
            WarningEntry(site="Stone", parameter="tp", last_value=11.47, status="normal"),
        ],
        "lake_chemistry": [
            LakeChemistryRecord(
                sample_date=date(2026, 1, 1), parameter="vol_wt_tp", value=7.0, row_num=39
            ),
            LakeChemistryRecord(sample_date=day, parameter="vol_wt_tp", value=9.0, row_num=40),
        ],
        "lake_probe": [LakeProbeRecord(sample_date=day, depth_ft=7.5, do_mg_l=11.2, row_num=39)],
        "stream_chemistry": [
            StreamChemistryRecord(
                site="Stone",
                sample_date=day,
                tp_ug_l=11.471160190911505,
                row_num=521,
                flags=["quarantined_cross_site_duplicate"],
            ),
            StreamChemistryRecord(site="=1+1", tp_ug_l=5.0, row_num=522),
        ],
        "stream_probe": [StreamProbeRecord(site="Stone", sample_date=day, ph=8.1, row_num=39)],
        "annual_averages": [
            AnnualAverageRecord(
                year=2026,
                lake_tp=8.52,
                stream_tp_by_site={"Stone": 11.6, "Collison": None},
                modeled_fill_fields=["stream_tp_by_site.Collison"],
                row_num=64,
            )
        ],
        **changes,
    }
    entry = DefectEntry(
        defect_id="DEF-10",
        title="Broken references (year picker)",
        sheet="Flow-Rain-TP Comparison",
        severity="high",
        action="repaired",
        affected_count=97,
        raw_sample="97 cells = #REF!; BS1=#DIV/0!",
        remediated_sample="errors removed ≤ 8.0 µg/L → done",
        rationale="A back\\slash and (parentheses) must survive.",
        requires_bcd_review=True,
    )
    moment = datetime(2026, 12, 10, 20, tzinfo=UTC)
    return RemediatedDataset(
        extract=WorkbookExtract(
            source_filename="dist.xlsm", source_sha256="4d" * 32, extracted_at=moment, **fields
        ),
        correction_log=CorrectionLog(
            dataset_version="2026.12.04-p0",
            source_filename="dist.xlsm",
            source_sha256="4d" * 32,
            generated_at=moment,
            total_defects=1,
            total_affected_records=97,
            entries=[entry],
        ),
    )


# --- Workbook ------------------------------------------------------------------------------------


def rows_of(path: Path, sheet: str) -> list[dict[str, Any]]:
    rows = list(openpyxl.load_workbook(path)[sheet].iter_rows(values_only=True))
    return [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]


def assert_macro_free(path: Path) -> None:
    """Checked from the zip itself, independently of the exporter's own ``macro_free_problems``."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        assert not [n for n in names if re.search(r"vba|\.bin$|activex|ctrlprop|external", n, re.I)]
        text = b"".join(archive.read(name) for name in names).decode("utf-8")
    assert [code for code in ERROR_CODES if code in text] == []
    assert "<f>" not in text and "<f " not in text  # no formulas
    assert "macroEnabled" not in text


def test_workbook_has_every_sheet_and_full_precision(tmp_path: Path) -> None:
    path = export_macro_free_xlsx(make_dataset(), tmp_path / "out" / "dist.xlsx")
    assert_macro_free(path)
    assert openpyxl.load_workbook(path).sheetnames == SHEETS

    stone, formula_like = rows_of(path, "Stream Chemistry")
    # Full precision, not the two decimals the cell displays; openpyxl drops the 17th digit.
    assert stone["Total Phosphorus (ug/L)"] == pytest.approx(11.471160190911505, rel=1e-15)
    assert stone["Date"] == datetime(2026, 12, 4)
    assert stone["Flags"] == "quarantined_cross_site_duplicate"
    assert formula_like["Site"] == "=1+1"  # stays text; a live formula would show 2
    (year,) = rows_of(path, "Annual Averages")
    assert (year["Collison TP (ug/L)"], year["Filled, Not Measured"]) == (None, "Collison")
    (defect,) = rows_of(path, "Correction Log")
    assert defect["Before"] == "97 cells = REF error; BS1=DIV/0 error"
    custody = {row["Item"]: row["Value"] for row in rows_of(path, "Custody Metadata")}
    assert custody["Source SHA-256"] == "4d" * 32
    assert custody["Rows in Stream Chemistry"] == 2


def test_equal_datasets_give_identical_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = export_macro_free_xlsx(make_dataset(), tmp_path / "a.xlsx").read_bytes()
    monkeypatch.setattr("time.time", lambda: 2_000_000_000.0)
    monkeypatch.setattr("time.localtime", lambda *_: (2033, 5, 18, 3, 33, 20, 2, 138, 0))
    assert export_macro_free_xlsx(make_dataset(), tmp_path / "b.xlsx").read_bytes() == first
    assert b"2033" not in first
    changed = make_dataset(lake_probe=[])
    assert export_macro_free_xlsx(changed, tmp_path / "c.xlsx").read_bytes() != first


def test_macro_enabled_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be named .xlsx"):
        export_macro_free_xlsx(make_dataset(), tmp_path / "dist.xlsm")


@pytest.mark.parametrize(
    ("part", "content", "problem"),
    [
        ("xl/vbaProject.bin", b"", "contains xl/vbaProject.bin"),
        ("xl/printerSettings/printerSettings1.bin", b"", "contains xl/printerSettings"),
        ("xl/activeX/activeX1.xml", b"<x/>", "contains xl/activeX"),
        ("xl/externalLinks/externalLink1.xml", b"<x/>", "links to another workbook"),
        ("xl/worksheets/sheet9.xml", b"<v>#REF!</v>", "has an Excel error"),
        ("xl/worksheets/sheet9.xml", b"<v>#N/A</v>", "has an Excel error"),
    ],
)
def test_macro_check_rejects_known_bad_parts(
    tmp_path: Path, part: str, content: bytes, problem: str
) -> None:
    path = export_macro_free_xlsx(make_dataset(), tmp_path / "dist.xlsx")
    assert macro_free_problems(path) == []
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr(part, content)
    (found,) = macro_free_problems(path)
    assert problem in found


# --- PDF -----------------------------------------------------------------------------------------


def pdf_pages(content: bytes) -> list[str]:
    """The text of each page, after checking that the file's cross-reference table is right."""
    assert content.startswith(b"%PDF-1.4\n")
    assert content.endswith(b"%%EOF\n")
    start = int(re.search(rb"startxref\n(\d+)\n%%EOF", content)[1])
    assert content[start:].startswith(b"xref\n0 ")
    offsets = [int(m) for m in re.findall(rb"(\d{10}) 00000 n ", content[start:])]
    for number, offset in enumerate(offsets, start=1):
        assert content[offset:].startswith(b"%d 0 obj\n" % number)
    assert b"/Size %d " % (len(offsets) + 1) in content[start:]
    pages = []
    for length, body in re.findall(rb"/Length (\d+) >>\nstream\n(.*?)\nendstream", content, re.S):
        assert int(length) == len(body)
        strings = re.findall(rb"\(((?:\\.|[^\\()])*)\) Tj", body)
        pages.append(
            "\n".join(re.sub(rb"\\(.)", rb"\1", item).decode("cp1252") for item in strings)
        )
    assert b"/Count %d " % len(pages) in content
    return pages


def test_packet_reports_attainment_readings_warnings_and_defects(tmp_path: Path) -> None:
    path = export_compliance_pdf(make_dataset(), None, tmp_path / "packet.pdf")
    text = "\n".join(pdf_pages(path.read_bytes()))
    assert "Latest sample, 2026-12-04: 9.00 µg/L, above the limit." in text
    # From 7.0 to 9.0 over 337 days the line crosses 8.0 at day 168.5: days 0 to 168 attain.
    assert "169 of 338" in text
    assert "2026 (partial year)" in text and "50.0%" in text and "Below 95%" in text
    assert "11.47" in text and "Held for BCD review: same digits at another site" in text
    assert "29.64" in text and "Red" in text
    assert "DEF-10 Broken references (year picker)" in text
    assert "errors removed <= 8.0 µg/L -> done" in text
    assert "A back\\slash and (parentheses) must survive." in text
    assert "BCD review required" in text


def test_packet_prints_published_facts_as_given(tmp_path: Path) -> None:
    period = {
        "mean": 7.11,
        "days_attained": 321,
        "days_evaluated": 365,
        "attainment_pct": 87.95,
        "meets_target": False,
    }
    facts = {
        "consent_judgment": {
            "limit": 8.0,
            "target_attainment_pct": 95.0,
            "latest": {"date": "2025-12-31", "value": 7.5, "exceeds_limit": False},
            "calendar_years": [{"year": 2025, **period}],
            "rolling_windows": [{"window_days": 365, **period}],
        }
    }
    path = export_compliance_pdf(make_dataset(), facts, tmp_path / "packet.pdf")
    text = "\n".join(pdf_pages(path.read_bytes()))
    assert "Latest sample, 2025-12-31: 7.50 µg/L, at or below the limit." in text
    assert "321 of 365" in text and "169 of 338" not in text


def test_packet_without_samples_or_warnings_says_so(tmp_path: Path) -> None:
    path = export_compliance_pdf(
        make_dataset(lake_chemistry=[], warnings=[]), None, tmp_path / "packet.pdf"
    )
    text = "\n".join(pdf_pages(path.read_bytes()))
    assert "holds no volume-weighted lake phosphorus samples" in text
    assert "No reading is past a warning threshold." in text


def test_packet_is_deterministic_and_flows_onto_more_pages(tmp_path: Path) -> None:
    streams = [
        StreamChemistryRecord(
            site=f"Site {n:03}", sample_date=date(2026, 12, 4), tp_ug_l=9.0, row_num=n
        )
        for n in range(120)
    ]
    dataset = make_dataset(stream_chemistry=streams)
    first = export_compliance_pdf(dataset, None, tmp_path / "a.pdf").read_bytes()
    assert export_compliance_pdf(dataset, None, tmp_path / "b.pdf").read_bytes() == first
    pages = pdf_pages(first)
    assert len(pages) >= 3
    text = "\n".join(pages)
    assert [f"Site {n:03}" for n in range(120) if f"Site {n:03}" not in text] == []
    assert "Total P (µg/L)" in pages[1]  # the table header repeats
    assert f"Page {len(pages)} of {len(pages)}" in pages[-1]


def test_text_wraps_inside_the_margins() -> None:
    text = "word " * 60 + "f" * 400
    lines = _wrap(text, _BODY_WIDTH, 9.5, False)
    assert max(_text_width(line, 9.5, False) for line in lines) <= _BODY_WIDTH
    assert "".join(lines).replace(" ", "") == text.replace(" ", "")


# --- Real workbook -------------------------------------------------------------------------------


def test_real_dataset_exports_clean(tmp_path: Path) -> None:
    if not DECEMBER.is_file():
        pytest.skip(f"{DECEMBER.name} is not in .local_ref")
    assert "contains xl/vbaProject.bin" in macro_free_problems(DECEMBER)
    dataset = remediate_workbook(extract_workbook(DECEMBER))
    path = export_macro_free_xlsx(dataset, tmp_path / "dist.xlsx")
    assert_macro_free(path)
    assert path.stat().st_size < DECEMBER.stat().st_size / 10
    for sheet, records in (
        ("Lake Chemistry", dataset.extract.lake_chemistry),
        ("Lake Probe", dataset.extract.lake_probe),
        ("Stream Chemistry", dataset.extract.stream_chemistry),
        ("Stream Probe", dataset.extract.stream_probe),
    ):
        assert len(rows_of(path, sheet)) == len(records)
    text = "\n".join(
        pdf_pages(export_compliance_pdf(dataset, None, tmp_path / "packet.pdf").read_bytes())
    )
    # Lake Chemistry F780 is 8.29451638003947.
    assert "Latest sample, 2026-12-04: 8.29 µg/L, above the limit." in text
    assert [f"DEF-{n:02}" for n in range(1, 15) if f"DEF-{n:02} " not in text] == []
