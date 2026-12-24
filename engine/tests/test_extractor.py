"""Extractor behaviour on a small synthetic workbook. Needs no reference file, so CI always runs it.

The workbook is written as raw OOXML rather than with openpyxl because the extractor's job is to
read things openpyxl cannot write: cached values beside formulas, shared formulas, error results,
grouped charts and ActiveX controls.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import pytest
from openpyxl.utils import get_column_letter

from plia_engine.contracts import WorkbookExtract
from plia_engine.extract import (
    WorkbookLayoutError,
    build_manifest,
    canonical_json,
    canonical_sha256,
    extract_workbook,
)
from plia_engine.extract.cli import main
from plia_engine.extract.manifest import vol_wt_tp_parity
from plia_engine.extract.workbook import split_ref

SHEET_NAMES = [
    "Main Menu",
    "Import Data",
    "Lake Chemistry",
    "Lake Probe",
    "Stream Chemistry",
    "Stream Probe",
    "Flow & Rain Data",
    "Flow-Rain-TP Comparison",
    "Wet Weather TP",
    "Trib Flow Corr",
    "Annual Averages",
    "Moving Average",
    "Long-Term Trends",
    "Watershed Mass Bal",
    "Lake TP Model",
    "Support",
    "Miscellaneous",
]
STREAM_SITES = [
    "Stone",
    "Vet's",
    "Haze",
    "Carter",
    "Pioneer",
    "USGS",
    "Ind Hill",
    "Dead",
    "Collison",
    "M 665",
    "Reynolds",
    "Burnt Mill",
    "NewSite4",
    "NewSite5",
    "NewSite6",
]

# --- synthetic OOXML -----------------------------------------------------------------------------

_X = "http://schemas.openxmlformats.org"
_MAIN = f'xmlns="{_X}/spreadsheetml/2006/main" xmlns:r="{_X}/officeDocument/2006/relationships"'
_RELS = f'xmlns="{_X}/package/2006/relationships"'
_REL_TYPE = f"{_X}/officeDocument/2006/relationships"
_CHART = f'xmlns:c="{_X}/drawingml/2006/chart" xmlns:a="{_X}/drawingml/2006/main"'
_DRAWING = f'xmlns:xdr="{_X}/drawingml/2006/spreadsheetDrawing" {_CHART}'


@dataclass
class C:
    """A cell. ``value`` is the exact text to store, so tests control numeric precision."""

    value: Any = None
    formula: str | None = None
    kind: str | None = None
    date: bool = False
    shared: tuple[str, str | None] | None = None  # (group id, master range or None for followers)


def day(year: int, month: int, dom: int) -> C:
    return C(str((date(year, month, dom) - date(1899, 12, 30)).days), date=True)


def error(code: str, formula: str) -> C:
    return C(code, formula=formula, kind="e")


@dataclass
class Book:
    """Everything a test may vary before the file is written."""

    cells: dict[str, dict[str, Any]]
    defined_names: str = ""
    workbook_properties: str = ""
    comments: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    charts: dict[str, list[str]] = field(default_factory=dict)  # sheet -> chart XML, first grouped
    controls: dict[str, int] = field(default_factory=dict)

    def write(self, path: Path) -> Path:
        chart_number = 0
        sheets, workbook_rels = [], []
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, (name, cells) in enumerate(self.cells.items(), start=1):
                sheets.append(
                    f'<sheet name={quoteattr(name)} sheetId="{index}" r:id="rId{index}"/>'
                )
                workbook_rels.append(_rel(index, "worksheet", f"worksheets/sheet{index}.xml"))
                rels = []
                if name in self.comments:
                    rels.append(_rel(1, "comments", f"../comments{index}.xml"))
                    archive.writestr(f"xl/comments{index}.xml", _comments_xml(self.comments[name]))
                if name in self.charts:
                    # Drawing and chart numbers deliberately do not line up with sheet numbers.
                    drawing = 90 - index
                    rels.append(_rel(2, "drawing", f"../drawings/drawing{drawing}.xml"))
                    chart_rels, frames = [], []
                    for position, xml in enumerate(self.charts[name], start=1):
                        chart_number += 1
                        archive.writestr(f"xl/charts/chart{chart_number}.xml", xml)
                        target = f"../charts/chart{chart_number}.xml"
                        chart_rels.append(_rel(position, "chart", target))
                        frame = (
                            f'<xdr:graphicFrame><a:graphic><a:graphicData><c:chart r:id="rId{position}"/>'
                            "</a:graphicData></a:graphic></xdr:graphicFrame>"
                        )
                        grouped = f"<xdr:grpSp>{frame}</xdr:grpSp>" if position == 1 else frame
                        frames.append(f"<xdr:twoCellAnchor>{grouped}</xdr:twoCellAnchor>")
                    archive.writestr(
                        f"xl/drawings/drawing{drawing}.xml",
                        f'<xdr:wsDr {_DRAWING} xmlns:r="{_REL_TYPE}">{"".join(frames)}</xdr:wsDr>',
                    )
                    archive.writestr(
                        f"xl/drawings/_rels/drawing{drawing}.xml.rels",
                        f"<Relationships {_RELS}>{''.join(chart_rels)}</Relationships>",
                    )
                archive.writestr(
                    f"xl/worksheets/sheet{index}.xml",
                    _sheet_xml(cells, f"Sheet{index}", self.controls.get(name, 0)),
                )
                archive.writestr(
                    f"xl/worksheets/_rels/sheet{index}.xml.rels",
                    f"<Relationships {_RELS}>{''.join(rels)}</Relationships>",
                )
            archive.writestr(
                "xl/workbook.xml",
                f"<workbook {_MAIN}><workbookPr {self.workbook_properties}/>"
                f"<sheets>{''.join(sheets)}</sheets>"
                f"<definedNames>{self.defined_names}</definedNames></workbook>",
            )
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                f"<Relationships {_RELS}>{''.join(workbook_rels)}</Relationships>",
            )
            archive.writestr(
                "xl/styles.xml",
                f'<styleSheet {_MAIN}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
            )
            archive.writestr(
                "xl/sharedStrings.xml",
                f"<sst {_MAIN}><si><r><t>Sto</t></r><r><t>ne</t></r><rPh><t>noise</t></rPh></si></sst>",
            )
        return path


def _rel(number: int, kind: str, target: str) -> str:
    return f'<Relationship Id="rId{number}" Type="{_REL_TYPE}/{kind}" Target="{target}"/>'


def _sheet_xml(cells: dict[str, Any], code_name: str, controls: int) -> str:
    rows: dict[int, list[tuple[int, str]]] = {}
    for ref, value in cells.items():
        row, col = split_ref(ref)
        rows.setdefault(row, []).append((col, _cell_xml(ref, value)))
    body = "".join(
        f'<row r="{row}">{"".join(xml for _, xml in sorted(found))}</row>'
        for row, found in sorted(rows.items())
    )
    # Excel writes each control twice: a rich version and a fallback.
    control = "".join(
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f'<mc:Choice Requires="x14"><control shapeId="{n}" r:id="rId9"/></mc:Choice>'
        f'<mc:Fallback><control shapeId="{n}" r:id="rId9"/></mc:Fallback></mc:AlternateContent>'
        for n in range(controls)
    )
    return (
        f'<worksheet {_MAIN}><sheetPr codeName="{code_name}"/><sheetData>{body}</sheetData>'
        f"<controls>{control}</controls></worksheet>"
    )


def _cell_xml(ref: str, value: Any) -> str:
    if value is None:
        return f'<c r="{ref}" s="1"/>'  # styled but empty
    if value == "Stone":
        return f'<c r="{ref}" t="s"><v>0</v></c>'  # via the shared string table
    if isinstance(value, str):
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
    cell = value if isinstance(value, C) else C(str(value))
    formula = ""
    if cell.shared:
        group, master_range = cell.shared
        extent = f' ref="{master_range}"' if master_range else ""
        formula = f'<f t="shared" si="{group}"{extent}>{escape(cell.formula or "")}</f>'
    elif cell.formula is not None:
        formula = f"<f>{escape(cell.formula)}</f>"
    kind = f' t="{cell.kind}"' if cell.kind else ""
    cached = "" if cell.value is None else f"<v>{escape(str(cell.value))}</v>"
    style = ' s="1"' if cell.date else ""
    return f'<c r="{ref}"{style}{kind}>{formula}{cached}</c>'


def _comments_xml(comments: dict[str, tuple[str, str]]) -> str:
    authors = "".join(f"<author>{escape(author)}</author>" for author, _ in comments.values())
    items = "".join(
        f'<comment ref="{ref}" authorId="{index}"><text><r><t>{escape(text)}</t></r></text></comment>'
        for index, (ref, (_, text)) in enumerate(comments.items())
    )
    return f"<comments {_MAIN}><authors>{authors}</authors><commentList>{items}</commentList></comments>"


def chart_xml(title: str, *groups: str) -> str:
    return (
        f"<c:chartSpace {_CHART}><c:chart>{title}<c:plotArea><c:layout/>{''.join(groups)}"
        "</c:plotArea></c:chart></c:chartSpace>"
    )


def series_xml(
    name: str, x: str, y: str, order: int, x_tag: str = "xVal", y_tag: str = "yVal"
) -> str:
    return (
        f'<c:ser><c:order val="{order}"/><c:tx><c:strRef><c:f>{name}</c:f></c:strRef></c:tx>'
        f"<c:{x_tag}><c:numRef><c:f>{x}</c:f></c:numRef></c:{x_tag}>"
        f"<c:{y_tag}><c:numRef><c:f>{y}</c:f></c:numRef></c:{y_tag}></c:ser>"
    )


# --- the workbook under test ---------------------------------------------------------------------


def synthetic_book() -> Book:
    cells: dict[str, dict[str, Any]] = {name: {} for name in SHEET_NAMES}

    cells["Main Menu"] = {
        "V8": "Site",
        "W8": "Last Value",
        "X8": "Last Date",
        "Y8": "Yellow",
        "Z8": "Red",
        "V9": "Lake TP",
        "W9": C("8.2945163800394663"),
        "X9": day(2026, 12, 4),
        "Y9": 9.5,
        "Z9": 10.5,
        "V10": "Secchi (ft)",
        "W10": 10,
        "X10": day(2026, 12, 4),
        "Y10": 11.5,
        "Z10": 9,
        "V11": "Sur Temp (F)",
        "W11": 44.1,
        "X11": day(2026, 12, 4),
        "Y11": C("76.5", formula="'Lake Probe'!$K$9006"),
        "Z11": 84,
        "V12": "Bot Oxygen",
        "W12": 1.5,
        "X12": day(2026, 12, 4),
        "Y12": 4,
        "Z12": 2,
        "V13": "Collison TP",
        "W13": 9.5,
        "X13": day(2026, 2, 4),
        "Y13": 24,
        "Z13": 33,
    }
    cells["Import Data"] = {
        "I16": "Stream Sites",
        "O16": "Stream Sites",
        "BD1": "Count",
        "BE1": "Insert Row",
        "I17": "Stone",
        "O17": "Stone",
        "I29": "NewSite4",
        "O29": "Bilxer Creek",
    }

    lake = cells["Lake Chemistry"]
    lake |= {
        "C36": 0.125,
        "D36": 0.85,
        "E36": 0.025,
        "C38": "Sur",
        "D38": "Mid (7.5-60)",
        "E38": "Bot (75-90)",
        "F38": "Vol Wt TP",
        "I38": "NO3",
        "L38": "Chl",
        "O38": "Secchi (ft)",
        "R38": "TDP",
        "BS1": error("#DIV/0!", "AVERAGE(BS4:BS90)"),
    }
    for r, layers in ((39, (8, 9, 12)), (40, (7, 8, 10))):
        lake |= {f"{col}{r}": v for col, v in zip("CDE", layers, strict=True)}
        lake[f"B{r}"] = day(2026, 4, r - 30)
        average = sum(w * v for w, v in zip((0.125, 0.85, 0.025), layers, strict=True))
        lake[f"F{r}"] = C(repr(average), formula=f"$C$36*C{r}+$D$36*D{r}+$E$36*E{r}")
    lake["F41"] = C(None, formula='IF(C41="","",1)')  # pre-filled formula below the data
    lake |= {"M39": day(2004, 5, 5), "N39": "Sur", "O39": 16, "N40": "Sur"}
    lake |= {"G39": day(2008, 3, 20), "H39": "Bot"}  # dated, but the lab value is missing

    probe = cells["Lake Probe"]
    headers = ("Depth", "Temp", "DO", "ORP", "Conductivity", "pH")
    probe |= {f"{col}38": header for col, header in zip("CDEFGH", headers, strict=True)}
    probe |= {"B39": day(2026, 4, 16), "C39": 0, "D39": 45.9, "E39": 12.1}
    probe |= {"C40": 7.5}  # depth template row without a date
    probe |= {"AD5000": 1, "AE39": 2, "A5001": 3}  # last cell in bounds, then one past each edge
    probe |= {"K9006": C("76.5", formula="K9004+K9005"), "Z60000": None}

    stream = cells["Stream Chemistry"]
    for block, site in enumerate(STREAM_SITES):
        stream[f"{get_column_letter(3 + 3 * block)}39"] = site
    stream |= {
        "B40": day(2026, 12, 4),
        "C40": C("11.471160190911505"),
        "C4001": 11.2,  # statistics below the data range
        "W40": day(2018, 8, 29),
        "X40": 28.13,
        "K40": day(2018, 8, 29),
        "L40": 28.13,  # same value and date, but Carter is not in Dead's wet-weather group
        "AL40": C("46127"),  # NewSite4: a date serial nobody formatted as a date
        "AM40": 21.75,
    }

    stream_probe = cells["Stream Probe"]
    for block, site in enumerate(STREAM_SITES):
        first = 2 + 6 * block
        stream_probe[f"{get_column_letter(first + 1)}37"] = site
        for offset, header in enumerate(("Date", "DO", "Temp", "pH", "Cond")):
            stream_probe[f"{get_column_letter(first + offset)}38"] = header
    stream_probe |= {"BJ39": day(2025, 11, 12), "BK39": 10.6, "BL39": 46.8}
    stream_probe |= {"BJ40": day(2025, 12, 2), "BK40": C("11.56", date=True), "BL40": 39.7}

    flow = cells["Flow & Rain Data"]
    flow |= {"W11": "Rain", "W12": "DOY", "S12": "Date", "W381": "Flow", "W382": "DOY"}
    flow |= {"Y12": 2024, "Y72": 0.25}  # rain, day 60 of a leap year: 29 February
    flow |= {"Y382": 2024, "Z382": 2025, "Y442": 113, "Z442": 105, "Y748": 101, "Z748": 0}
    flow |= {"S13": day(2025, 3, 1), "U13": "P:e"}

    cells["Flow-Rain-TP Comparison"] = {
        "I3": "Flow & Rain Year ",
        "J3": 2025,
        "I4": "TP Site ",
        "J4": "Stone",
        "M9": "Year",
        "O9": "Events",
        "DS8": error("#REF!", 'IF(#REF!>DS$3,#REF!-1,"")'),
    }
    wet = cells["Wet Weather TP"]
    wet |= {"C38": "Ind Hill", "C39": "Dead", "C40": "Stone TP"}
    wet |= {"G38": "Collison", "G39": "Carter", "G40": "Brundage TP"}
    wet |= {"K38": "Pioneer", "K39": "Vet's & Haze", "K40": "USGS TP", "O40": "Flow (cfs)"}
    wet |= {
        "B41": day(2018, 8, 29),
        "C41": 28.13,
        "F41": day(2003, 1, 1),
        "G41": 113.04,
        "H41": 1.5,
    }
    wet |= {"N41": day(2003, 1, 1), "O41": 123}

    trib = cells["Trib Flow Corr"]
    for block in range(14):
        x, y = get_column_letter(3 + 4 * block), get_column_letter(4 + 4 * block)
        trib |= {f"{x}41": "Intercept", f"{x}42": "Slope", f"{x}43": "Regression"}
        trib[f"{y}44"] = f"Site {block + 1} vs USGS"
    trib |= {"D41": -20, "D42": 0.2, "D43": 1}
    trib |= {"C45": 110, "D45": 2, "C46": 150, "D46": 10, "C47": 130}  # last point has no pair
    trib |= {"H41": error("#DIV/0!", "INTERCEPT(H45:H94,G45:G94)")}

    annual = cells["Annual Averages"]
    annual |= {
        "E38": 172.5,
        "B41": "Min",
        "B42": "Max",
        "B43": "Avg",
        "B44": "SD",
        "C43": C("8", formula="AVERAGE(C48:C98)"),
        "E43": 204.6,
        "V43": 100,
        "W43": 60,
        "AB43": 240,
        "E46": "Sediment",
        "AE46": "Direct",
        "AJ46": "Carter",
    }
    row_47 = {
        "C": "Lake TP",
        "D": "% Attain",
        "E": "Release",
        "F": "Loss Rate",
        "G": "Stone TP",
        "H": "Carter",
        "I": "Collison TP",
        "O": "NB Ind Hill TP",
        "P": "BC InFlow (mgd)",
        "W": "Credit Load",
        "X": "Total Load",
        "Z": "USGS Flow",
        "AA": "Rain Inch",
        "AB": "Rain Load",
    }
    annual |= {f"{col}47": header for col, header in row_47.items()}
    annual |= {"B48": 2010, "C48": 8, "E48": 100, "H48": C("14", formula="AVERAGE(H55:H98)")}
    annual |= {"G48": 10.5, "I48": 0, "X48": 1000}
    annual |= {"B49": 2011, "AB49": C("", formula='IF(AA49<>"",1,"")', kind="str")}  # empty year

    cells["Moving Average"] = {
        "B40": "Date",
        "D40": "Value",
        "F38": "count ",
        "B41": day(2026, 2, 4),
        "K41": 6.2,
        "K134": C("16.5", date=True),
    }
    cells["Long-Term Trends"] = {
        "C41": C("#N/A", formula="IF(SUM(C48:C138)>0,1,NA())", kind="e", shared=("0", "C41:D41")),
        "D41": C("#N/A", kind="e", shared=("0", None)),
        "AI16": error("#DIV/0!", '"Average = "&TEXT(G281,0)'),
    }
    cells["Watershed Mass Bal"] = {
        "M6": "Year ",
        "N6": 2024,
        "E29": "Total Load Input",
        "F29": 1000,
        "J23": "Load Lbs",
        "AE10": "Year",
        "AF10": "Total TP inputs ",
        "AG10": "NPS inputs",
        "AH10": "Measured load",
        "AE11": 2013,
        "AF11": 3915.5,
        "AG11": 2574.5,
        "AH11": 1341,
        "AE12": "Average",
    }
    model = cells["Lake TP Model"]
    model |= {
        "C45": "Septic",
        "O45": "Avg",
        "Q45": "Error",
        "T45": "Measured           ",
        "B46": "Year",
        "E46": "Sed + Hatch",
        "O46": "Model",
        "Q46": C("0.25", formula="SUM(Q47:Q48)"),
        "L316": "Year",
        "O316": "Load Lake",
        "L317": 1940,
        "O317": 0,
        "L385": 2008,
        "O385": 278,
    }
    for r, observed, squared in ((47, 8, 0.25), (48, 7.5, 0), (49, 8.5, 1)):
        model |= {f"B{r}": 1961 + r, f"C{r}": 278, f"E{r}": 604.6, f"O{r}": 7.5}
        model |= {f"T{r}": observed, f"Q{r}": squared}
    model |= {"B109": 2070, "E109": 1, "T109": error("#REF!", "'Annual Averages'!#REF!")}

    cells["Support"] = {
        "C10": "Depth",
        "F11": "m2",
        "H11": "m3",
        "J11": "3 Layer",
        "O11": "mg/m2/day",
        "H8": 82031567.25,
        "J14": 0.125,
        "J72": 0.85,
        "J177": 0.025,
        "O15": 0.411,
        "O21": 1.547,
        "B14": "Sample",
        "C14": 1,
        "F14": 10189651,
        "I14": 0.125,
    }
    cells["Miscellaneous"] = {
        "H11": "Site",
        "I11": "Latitude",
        "P28": "Intercept",
        "V29": "Rain",
        "W29": "TP",
        "H15": "Haze",
        "I15": 44.656407,
    }

    title = (
        "<c:title><c:tx><c:strRef><c:f>'Long-Term Trends'!$AI$16</c:f><c:strCache>"
        "<c:pt><c:v>#DIV/0!</c:v></c:pt></c:strCache></c:strRef></c:tx></c:title>"
    )
    rich = (
        "<c:title><c:tx><c:rich><a:p><a:r><a:t>Load </a:t></a:r><a:r><a:t>vs Flow</a:t></a:r></a:p>"
        "</c:rich></c:tx></c:title>"
    )
    return Book(
        cells=cells,
        defined_names=(
            '<definedName name="tblTP" localSheetId="1">#REF!</definedName>'
            '<definedName name="tblTP">#REF!</definedName>'
            "<definedName name=\"tblProbe\">'Stream Probe'!$B$38:$U$326</definedName>"
        ),
        comments={
            "Lake Chemistry": {"B40": ("Some Analyst", "Some Analyst:\nInterpolated value\n")},
            "Trib Flow Corr": {
                "D45": (
                    "tc={1}",
                    "[Threaded comment]\n\nUpgrade Excel.\n\nComment:\n    Ice on gage",
                )
            },
        },
        charts={
            "Long-Term Trends": [
                chart_xml(
                    title,
                    f"<c:scatterChart>{series_xml('A!$A$1', 'A!$B$1:$B$9', 'A!$C$1:$C$9', 0)}</c:scatterChart>",
                ),
                chart_xml(
                    rich,
                    f"<c:areaChart>{series_xml('B!$A$1', 'B!$B$1:$B$9', 'B!$C$1:$C$9', 1, 'cat', 'val')}</c:areaChart>",
                    f"<c:scatterChart>{series_xml('B!$A$2', 'B!$D$1:$D$9', 'B!$E$1:$E$9', 0)}</c:scatterChart>",
                ),
            ],
            "Lake Chemistry": [chart_xml("", "<c:barChart><c:ser/></c:barChart>")],
        },
        controls={"Main Menu": 3},
    )


@pytest.fixture
def book() -> Book:
    return synthetic_book()


@pytest.fixture(scope="module")
def extract(tmp_path_factory: pytest.TempPathFactory) -> WorkbookExtract:
    """The unmodified synthetic workbook, extracted once."""
    return extract_workbook(synthetic_book().write(tmp_path_factory.mktemp("book") / "plia.xlsm"))


def only(records: list, **attributes: Any) -> Any:
    found = [r for r in records if all(getattr(r, k) == v for k, v in attributes.items())]
    assert len(found) == 1, f"{len(found)} records match {attributes}"
    return found[0]


# --- workbook level ------------------------------------------------------------------------------


def test_every_sheet_is_summarized_in_tab_order(extract: WorkbookExtract) -> None:
    assert [s.name for s in extract.sheet_summaries] == SHEET_NAMES
    assert [s.index for s in extract.sheet_summaries] == list(range(1, 18))
    assert extract.source_filename == "plia.xlsm"
    assert len(extract.source_sha256) == 64


def test_output_depends_only_on_the_workbook_bytes(book: Book, tmp_path: Path) -> None:
    path = book.write(tmp_path / "plia.xlsm")
    first = extract_workbook(path, extracted_at=datetime(2026, 1, 1, tzinfo=UTC))
    second = extract_workbook(path, extracted_at=datetime(2026, 1, 2, tzinfo=UTC))
    assert first.extracted_at != second.extracted_at
    assert canonical_json(first) == canonical_json(second)
    assert build_manifest(first) == build_manifest(second)

    book.cells["Stream Chemistry"]["C40"] = C("11.471160190911506")  # last digit only
    changed = extract_workbook(book.write(tmp_path / "plia.xlsm"))
    assert canonical_sha256(changed) != canonical_sha256(first)


def test_extract_round_trips_through_json(extract: WorkbookExtract) -> None:
    restored = WorkbookExtract.model_validate_json(extract.model_dump_json())
    assert canonical_json(restored) == canonical_json(extract)


def test_populated_cells_exclude_cells_that_only_carry_a_style(extract: WorkbookExtract) -> None:
    probe = only(extract.sheet_summaries, name="Lake Probe")
    assert probe.cell_elements == probe.non_empty_cells + 1  # Z60000
    assert probe.max_row == 60000


def test_error_cells_are_counted_and_located(extract: WorkbookExtract) -> None:
    assert only(extract.sheet_summaries, name="Long-Term Trends").error_cells == {
        "#N/A": 2,
        "#DIV/0!": 1,
    }
    located = {(e["sheet"], e["cell"]): e for e in extract.raw_error_cells}
    assert len(located) == len(extract.raw_error_cells) == 7
    assert located["Lake Chemistry", "BS1"]["formula"] == "=AVERAGE(BS4:BS90)"


def test_shared_formulas_are_translated_to_the_cell_that_uses_them(
    extract: WorkbookExtract,
) -> None:
    formulas = {e["cell"]: e["formula"] for e in extract.long_term_trend_errors}
    assert formulas["C41"] == "=IF(SUM(C48:C138)>0,1,NA())"
    assert formulas["D41"] == "=IF(SUM(D48:D138)>0,1,NA())"


def test_charts_belong_to_the_sheet_that_draws_them(extract: WorkbookExtract) -> None:
    counts = {s.name: s.chart_count for s in extract.sheet_summaries if s.chart_count}
    assert counts == {"Lake Chemistry": 1, "Long-Term Trends": 2}

    grouped, combined = (c for c in extract.charts if c.sheet == "Long-Term Trends")
    assert (grouped.chart_index, grouped.chart_type, grouped.title) == (1, "scatter", "#DIV/0!")
    assert grouped.title_ref == "'Long-Term Trends'!$AI$16"
    assert grouped.series_formulas == ["=SERIES(A!$A$1,A!$B$1:$B$9,A!$C$1:$C$9,1)"]
    assert (combined.chart_type, combined.title, combined.series_count) == (
        "area+scatter",
        "Load vs Flow",
        2,
    )
    assert combined.series_formulas[0] == "=SERIES(B!$A$1,B!$B$1:$B$9,B!$C$1:$C$9,2)"


def test_error_shown_as_chart_title_is_marked(extract: WorkbookExtract) -> None:
    marked = [e["cell"] for e in extract.long_term_trend_errors if e["is_chart_title"]]
    assert marked == ["AI16"]


def test_controls_written_twice_are_counted_once(extract: WorkbookExtract) -> None:
    assert only(extract.sheet_summaries, name="Main Menu").control_count == 3


def test_defined_names_keep_their_scope(extract: WorkbookExtract) -> None:
    constants = extract.reference_constants
    assert constants.defined_names_total == 3
    assert constants.broken_defined_names == ["Import Data!tblTP", "tblTP"]
    assert constants.lake_volume_m3 == 82031567.25


def test_comments_are_kept_without_their_author(extract: WorkbookExtract) -> None:
    assert extract.metadata["cell_comments"] == [
        {"sheet": "Lake Chemistry", "cell": "B40", "text": "Interpolated value"},
        {"sheet": "Trib Flow Corr", "cell": "D45", "text": "Ice on gage"},
    ]
    noted = [r for r in extract.lake_chemistry if "cell_comment" in r.flags]
    assert {r.row_num for r in noted} == {40}
    assert noted[0].comments == {"B40": "Interpolated value"}


# --- measurements --------------------------------------------------------------------------------


def test_warning_status_respects_direction_and_staleness(extract: WorkbookExtract) -> None:
    status = {w.label: w.status for w in extract.warnings}
    assert status == {
        "Lake TP": "normal",
        "Secchi (ft)": "yellow",  # 10 ft is under the 11.5 ft threshold: lower is worse
        "Sur Temp (F)": "normal",
        "Bot Oxygen": "red",
        "Collison TP": "stale",
    }
    assert only(extract.warnings, site="Collison").last_date == date(2026, 2, 4)


def test_lake_chemistry_stops_at_the_data(extract: WorkbookExtract) -> None:
    assert [r.row_num for r in extract.lake_chemistry if r.parameter == "vol_wt_tp"] == [39, 40]
    secchi = only(extract.lake_chemistry, parameter="secchi_ft")
    assert (secchi.sample_date, secchi.value, secchi.depth_label) == (date(2004, 5, 5), 16, "Sur")


def test_dated_row_without_a_value_is_reported_not_dropped(extract: WorkbookExtract) -> None:
    assert not [r for r in extract.lake_chemistry if r.parameter == "no3"]
    (blank,) = extract.metadata["blank_measurements"]
    assert (blank["cell"], blank["series"]) == ("I39", "no3")


def test_vol_wt_tp_parity_accepts_good_rows_and_rejects_a_bad_one(
    extract: WorkbookExtract, book: Book, tmp_path: Path
) -> None:
    good = vol_wt_tp_parity(extract)
    assert (good["rows_total"], good["rows_compared"]) == (2, 2)
    assert good["max_relative_error"] < 1e-12

    book.cells["Lake Chemistry"]["F40"] = C("7.93", formula="stale")  # correct value is 7.925
    bad = vol_wt_tp_parity(extract_workbook(book.write(tmp_path / "bad.xlsm")))
    assert bad["max_relative_error"] > 1e-4
    assert bad["max_relative_error_row"] == 40


def test_lake_probe_bounds_are_inclusive_and_bloat_is_counted(extract: WorkbookExtract) -> None:
    (record,) = extract.lake_probe
    assert (record.depth_ft, record.temp_f, record.orp_mv) == (0, 45.9, None)
    bloat = extract.metadata["lake_probe_bloat"]
    assert bloat["orphan_cells"] == 3  # AE39, A5001, K9006
    assert bloat["bounded_cells"] + bloat["orphan_cells"] == bloat["total_cells"]


def test_orphan_cells_the_menu_depends_on_are_listed(extract: WorkbookExtract) -> None:
    (needed,) = extract.metadata["lake_probe_bloat"]["referenced_orphan_cells"]
    assert (needed["cell"], needed["referenced_by"]) == ("K9006", "Main Menu!Y11")


def test_stream_chemistry_keeps_full_precision(extract: WorkbookExtract) -> None:
    stone = only(extract.stream_chemistry, site="Stone")
    assert stone.raw_value == "11.471160190911505"
    assert stone.tp_ug_l == 11.471160190911505
    assert stone.raw_date == "46360"


def test_unformatted_date_serial_is_flagged_not_repaired(extract: WorkbookExtract) -> None:
    record = only(extract.stream_chemistry, site="NewSite4")
    assert (record.sample_date, record.raw_date) == (None, "46127")
    assert record.flags == ["unformatted_date_serial"]
    assert extract.metadata["import_data"]["site_aliases"] == {"NewSite4": "Bilxer Creek"}


def test_storm_sample_must_match_within_its_own_site_group(extract: WorkbookExtract) -> None:
    assert only(extract.stream_chemistry, site="Dead").is_storm is True
    assert only(extract.stream_chemistry, site="Carter").is_storm is False


def test_date_formatted_oxygen_is_flagged_not_repaired(extract: WorkbookExtract) -> None:
    normal, disguised = (r for r in extract.stream_probe if r.site == "Reynolds")
    assert (normal.do_mg_l, normal.raw_do, normal.flags) == (10.6, "10.6", [])
    assert disguised.do_mg_l is None
    assert disguised.raw_do == "1900-01-11T13:26:24"
    assert disguised.do_mg_l_date_serial == 11.56
    assert disguised.flags == ["do_mg_l_date_formatted"]
    assert disguised.temp_f == 39.7


def test_day_of_year_matrix_respects_leap_years(extract: WorkbookExtract) -> None:
    by_day = {r.record_date: r for r in extract.flow_rain}
    assert set(by_day) == {date(2024, 2, 29), date(2024, 12, 31), date(2025, 3, 1)}
    leap_day = by_day[date(2024, 2, 29)]
    assert (leap_day.usgs_flow_cfs, leap_day.rain_avg_in) == (113, 0.25)
    assert by_day[date(2025, 3, 1)].usgs_status == "P:e"


def test_value_on_a_day_that_does_not_exist_is_reported(extract: WorkbookExtract) -> None:
    assert extract.metadata["flow_rain_invalid_days"] == [
        {"cell": "Z748", "year": 2025, "day_of_year": 366, "value": 0.0}
    ]


def test_wet_weather_names_the_pooled_sites(extract: WorkbookExtract) -> None:
    pooled = only(extract.wet_weather, sample_date=date(2003, 1, 1))
    assert pooled.site_candidates == ["Brundage", "Carter", "Collison"]
    assert (pooled.tp_ug_l, pooled.flow_cfs, pooled.elapsed_hours) == (113.04, 123, 1.5)


def test_regression_reports_its_zero_crossing_and_errors(extract: WorkbookExtract) -> None:
    assert len(extract.trib_regressions) == 14
    fitted = only(extract.trib_regressions, site="Site 1")
    assert (fitted.n_points, fitted.x_min_cfs) == (2, 110)
    assert fitted.x_zero_intercept_cfs == pytest.approx(100)
    broken = only(extract.trib_regressions, site="Site 2")
    assert broken.formula_errors == ["H41=#DIV/0!"]
    assert (broken.intercept, broken.x_zero_intercept_cfs) == (None, None)


# --- annual tables and model ---------------------------------------------------------------------


def test_annual_loads_are_converted_from_pounds(extract: WorkbookExtract) -> None:
    (record,) = extract.annual_averages  # 2011 has only an empty formula, so it is not a record
    assert record.year == 2010
    assert record.total_load_lb == 1000
    assert record.total_load_kg == pytest.approx(453.59237)


def test_annual_back_fills_and_zero_padding_stay_visible(extract: WorkbookExtract) -> None:
    (record,) = extract.annual_averages
    assert record.modeled_fill_fields == ["stream_tp_by_site.Carter"]
    assert record.stream_tp_by_site["Collison"] == 0


def test_summary_cells_tell_formulas_from_constants(extract: WorkbookExtract) -> None:
    cells = extract.annual_summary_cells
    assert cells["E43"]["hardcoded"] is True
    assert (cells["E43"]["value"], cells["E43"]["column"]) == (204.6, "Sediment Release")
    assert cells["E38"]["value"] == 172.5
    assert cells["C43"]["hardcoded"] is False
    assert cells["C43"]["formula"] == "=AVERAGE(C48:C98)"


def test_moving_average_reports_only_disguised_numbers(extract: WorkbookExtract) -> None:
    (anomaly,) = extract.moving_average_anomalies  # B41 is a genuine date, K41 a plain number
    assert (anomaly["cell"], anomaly["serial"]) == ("K134", 16.5)
    assert anomaly["displayed_as"] == "1900-01-16T12:00:00"


def test_mass_balance_skips_the_average_row(extract: WorkbookExtract) -> None:
    (record,) = extract.mass_balance
    assert (record.year, record.metrics["measured_load"]) == (2013, 1341)


def test_model_joins_the_septic_plume_with_the_full_model(extract: WorkbookExtract) -> None:
    assert [r.year for r in extract.lake_tp_model] == [1940, 2008, 2009, 2010, 2070]
    assert only(extract.lake_tp_model, year=1940).modeled_tp is None
    full = only(extract.lake_tp_model, year=2008)
    assert (full.modeled_tp, full.observed_tp, full.septic_load) == (7.5, 8, 278)
    assert (full.sediment_load, full.hatchery_load) == (204.6, 60)


def test_internal_loads_are_split_only_when_they_add_up(extract: WorkbookExtract) -> None:
    last = only(extract.lake_tp_model, year=2070)
    assert last.internal_load == 1  # does not equal the four annual means
    assert last.sediment_load is None
    assert last.formula_errors == ["T109=#REF!"]


def test_calibration_lists_the_years_its_sum_leaves_out(extract: WorkbookExtract) -> None:
    meta = extract.lake_tp_calibration_meta
    assert (meta["formula"], meta["last_year"]) == ("=SUM(Q47:Q48)", 2009)
    assert meta["value"] == meta["recomputed_value"] == 0.25
    assert [e["year"] for e in meta["excluded_years"]] == [2010]
    assert meta["value_with_all_observed_years"] == 1.25


# --- failure modes -------------------------------------------------------------------------------


def test_missing_sheet_is_an_error(book: Book, tmp_path: Path) -> None:
    del book.cells["Support"]
    with pytest.raises(WorkbookLayoutError, match="no worksheet 'Support'"):
        extract_workbook(book.write(tmp_path / "plia.xlsm"))


def test_moved_header_is_an_error(book: Book, tmp_path: Path) -> None:
    lake = book.cells["Lake Chemistry"]
    lake["C38"], lake["D38"] = lake["D38"], lake["C38"]
    with pytest.raises(WorkbookLayoutError, match=r"Lake Chemistry!C38: expected header 'Sur'"):
        extract_workbook(book.write(tmp_path / "plia.xlsm"))


def test_1904_date_system_is_refused(book: Book, tmp_path: Path) -> None:
    book.workbook_properties = 'date1904="1"'
    with pytest.raises(WorkbookLayoutError, match="1904"):
        extract_workbook(book.write(tmp_path / "plia.xlsm"))


def test_cli_writes_extract_and_manifest(
    book: Book, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = book.write(tmp_path / "plia.xlsm")
    before = source.read_bytes()
    out, manifest = tmp_path / "new" / "extract.json", tmp_path / "manifest.json"
    assert main([str(source), "--out", str(out), "--manifest", str(manifest)]) == 0
    assert "17 sheets, 3 charts, 7 error cells" in capsys.readouterr().out
    written = WorkbookExtract.model_validate_json(out.read_text(encoding="utf-8"))
    assert json.loads(manifest.read_text(encoding="utf-8")) == build_manifest(written)
    assert source.read_bytes() == before


@pytest.mark.parametrize("content", [None, b"not a zip archive"])
def test_cli_reports_unreadable_input(
    content: bytes | None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "plia.xlsm"
    if content is not None:
        source.write_bytes(content)
    assert main([str(source), "--out", str(tmp_path / "out.json")]) == 1
    assert "error: cannot extract" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()
