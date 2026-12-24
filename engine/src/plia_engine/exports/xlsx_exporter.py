"""The distribution workbook that replaces the macro-enabled ``.xlsm``.

Values only: no VBA, no ActiveX, no formulas and no Excel error codes. Equal datasets always give
byte-identical files, so a copy can be checked against its SHA-256 in the custody archive.

Numbers carry 16 significant digits, the most openpyxl writes. The canonical snapshot beside the
workbook in the archive keeps every digit.
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from collections.abc import Iterable, Sequence
from datetime import UTC, date
from pathlib import Path
from typing import Any, NamedTuple

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.writer.excel import ExcelWriter

from ..contracts import RemediatedDataset, WorkbookExtract

LAKE_PARAMETERS = {
    "vol_wt_tp": ("Total phosphorus, volume-weighted", "ug/L"),
    "sur_tp": ("Total phosphorus, surface", "ug/L"),
    "mid_tp": ("Total phosphorus, mid-depth", "ug/L"),
    "bot_tp": ("Total phosphorus, bottom", "ug/L"),
    "secchi_ft": ("Secchi depth", "ft"),
    "no3": ("Nitrate", "ug/L"),
    "chl": ("Chlorophyll a", "ug/L"),
    "tdp": ("Total dissolved phosphorus", "ug/L"),
}
WARNING_PARAMETERS = {
    "tp": ("Total phosphorus", "ug/L"),
    "sur_temp_f": ("Temperature, surface", "deg F"),
    "bot_temp_f": ("Temperature, bottom", "deg F"),
    "bot_do_mg_l": ("Dissolved oxygen, bottom", "mg/L"),
    **LAKE_PARAMETERS,
}

_EXCEL_ERROR = re.compile(r"#(REF|DIV/0|VALUE|NAME|NUM|NULL|N/A)[!?]?")
_ERROR_BYTES = re.compile(rb"#(REF!|DIV/0!|VALUE!|NAME\?|NUM!|NULL!|N/A)")
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_HEADER_FILL = PatternFill("solid", fgColor="1F4E5F")
_STATUS_FILLS = {
    "red": PatternFill("solid", fgColor="F4B6B6"),
    "yellow": PatternFill("solid", fgColor="FCE8A6"),
    "stale": PatternFill("solid", fgColor="DDDDDD"),
}
_MAX_COLUMN_WIDTH = 60


class _Table(NamedTuple):
    title: str
    header: Sequence[str]
    rows: list[Sequence[Any]]


def export_macro_free_xlsx(dataset: RemediatedDataset, out_path: Path | str) -> Path:
    """Write the corrected dataset to ``out_path`` and return it. Refuses any name but ``.xlsx``."""
    path = Path(out_path)
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"{path.name}: a macro-free workbook must be named .xlsx")
    book = Workbook()
    book.remove(book.active)
    for table in _tables(dataset):
        _write_table(book.create_sheet(table.title), table)

    stamp = dataset.correction_log.generated_at
    stamp = (stamp.astimezone(UTC) if stamp.tzinfo else stamp).replace(tzinfo=None, microsecond=0)
    book.properties.creator = "PLIA water quality engine"
    book.properties.title = f"PLIA water quality data {dataset.correction_log.dataset_version}"
    book.properties.created = book.properties.modified = stamp

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(_deterministic_bytes(book))
    if problems := macro_free_problems(temporary):
        temporary.unlink()
        raise RuntimeError(f"The workbook would not be macro-free: {'; '.join(problems)}")
    os.replace(temporary, path)
    return path


def macro_free_problems(path: Path | str) -> list[str]:
    """Reasons why an Excel file is not a plain, macro-free, error-free workbook."""
    try:
        with zipfile.ZipFile(path) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
    except (OSError, zipfile.BadZipFile) as error:
        return [f"not a readable .xlsx file: {error}"]
    problems = []
    for name, content in sorted(parts.items()):
        lowered = name.lower()
        if lowered.endswith(".bin") or re.search(r"vba|activex|ctrlprops|macrosheets", lowered):
            problems.append(f"contains {name}")
        if "externallinks/" in lowered:
            problems.append(f"links to another workbook in {name}")
        if lowered.endswith(".xml") and _ERROR_BYTES.search(content):
            problems.append(f"has an Excel error in {name}")
    if b"macroEnabled" in parts.get("[Content_Types].xml", b""):
        problems.append("is declared as macro-enabled")
    return problems


# --- Content -------------------------------------------------------------------------------------


def _tables(dataset: RemediatedDataset) -> list[_Table]:
    extract, log = dataset.extract, dataset.correction_log
    tables = [
        _Table(
            "Warning Summary",
            ("Site", "Parameter", "Unit", "Last Value", "Last Date", "Yellow", "Red", "Status"),
            [
                (
                    w.site,
                    *WARNING_PARAMETERS.get(w.parameter, (w.parameter, None)),
                    w.last_value,
                    w.last_date,
                    w.yellow_threshold,
                    w.red_threshold,
                    w.status,
                )
                for w in extract.warnings
            ],
        ),
        _Table(
            "Lake Chemistry",
            ("Date", "Parameter", "Depth", "Value", "Unit", "Flags", "Source"),
            [
                (
                    r.sample_date,
                    LAKE_PARAMETERS[r.parameter][0],
                    r.depth_label,
                    r.value,
                    LAKE_PARAMETERS[r.parameter][1],
                    _joined(r.flags),
                    r.source_ref,
                )
                for r in extract.lake_chemistry
            ],
        ),
        _Table(
            "Lake Probe",
            ("Date", "Depth (ft)", "Temp (deg F)", "DO (mg/L)", "ORP (mV)", "Cond (uS/cm)", "pH")
            + ("Flags", "Source"),
            [
                (r.sample_date, r.depth_ft, r.temp_f, r.do_mg_l, r.orp_mv, r.cond_us_cm, r.ph)
                + (_joined(r.flags), r.source_ref)
                for r in extract.lake_probe
            ],
        ),
        _Table(
            "Stream Chemistry",
            ("Site", "Date", "Total Phosphorus (ug/L)", "Storm Sample", "Flags", "Source"),
            [
                (
                    r.site,
                    r.sample_date,
                    r.tp_ug_l,
                    "Yes" if r.is_storm else "No",
                    _joined(r.flags),
                    r.source_ref,
                )
                for r in extract.stream_chemistry
            ],
        ),
        _Table(
            "Stream Probe",
            ("Site", "Date", "DO (mg/L)", "Temp (deg F)", "pH", "Cond (uS/cm)", "Flags", "Source"),
            [
                (r.site, r.sample_date, r.do_mg_l, r.temp_f, r.ph, r.cond_us_cm)
                + (_joined(r.flags), r.source_ref)
                for r in extract.stream_probe
            ],
        ),
        _annual_table(extract),
        _Table(
            "Correction Log",
            ("Defect", "Title", "Worksheet", "Severity", "Action", "Affected", "Before", "After")
            + ("Reason", "BCD Review", "Cells"),
            [
                (e.defect_id, e.title, e.sheet, e.severity, e.action, e.affected_count)
                + (e.raw_sample, e.remediated_sample, e.rationale)
                + ("Required" if e.requires_bcd_review else "No", _joined(e.cell_refs))
                for e in log.entries
            ],
        ),
    ]
    return [*tables, _custody_table(dataset, tables)]


def _annual_table(extract: WorkbookExtract) -> _Table:
    sites = list(dict.fromkeys(s for r in extract.annual_averages for s in r.stream_tp_by_site))
    header = ["Year", "Lake TP (ug/L)", "Days at or below 8 ug/L (%)", "Sediment Release (lb)"]
    header += [f"{site} TP (ug/L)" for site in sites]
    header += ["USGS Flow (cfs)", "Rain (in)", "Total Load (kg)", "Filled, Not Measured", "Source"]
    return _Table(
        "Annual Averages",
        header,
        [
            (r.year, r.lake_tp, r.pct_attainment, r.sediment_release)
            + tuple(r.stream_tp_by_site.get(site) for site in sites)
            + (r.usgs_flow_cfs, r.rain_in, r.total_load_kg)
            # A year without samples holds the average of the other years; say so.
            + (_joined(f.rpartition(".")[2] for f in r.modeled_fill_fields), r.source_ref)
            for r in extract.annual_averages
        ],
    )


def _custody_table(dataset: RemediatedDataset, tables: list[_Table]) -> _Table:
    extract, log = dataset.extract, dataset.correction_log
    rows: list[Sequence[Any]] = [
        ("Dataset version", log.dataset_version),
        ("Source workbook", extract.source_filename),
        ("Source SHA-256", extract.source_sha256),
        *(
            (
                f"Samples from {file['source_filename']}",
                f"{file['samples']['added']}, SHA-256 {file['source_sha256']}",
            )
            for file in extract.metadata.get("approved_files", ())
        ),
        ("Extracted at", extract.extracted_at.isoformat()),
        ("Corrections generated at", log.generated_at.isoformat()),
        ("Contract schema version", extract.schema_version),
        ("Defects corrected or flagged", log.total_defects),
        ("Record groups held for BCD review", len(dataset.quarantined_records)),
        *((f"Rows in {table.title}", len(table.rows)) for table in tables),
        ("Macros", "None"),
        (
            "Note on the Correction Log",
            "Excel error codes quoted from the source workbook are spelled out, e.g. 'REF error'.",
        ),
    ]
    return _Table("Custody Metadata", ("Item", "Value"), rows)


def _joined(items: Iterable[str]) -> str | None:
    return ", ".join(items) or None


# --- Writing -------------------------------------------------------------------------------------


def _write_table(sheet: Worksheet, table: _Table) -> None:
    widths = [len(title) for title in table.header]
    for column, title in enumerate(table.header, start=1):
        cell = sheet.cell(1, column, title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for index, row in enumerate(table.rows, start=2):
        for column, value in enumerate(row, start=1):
            if value is None:
                continue
            cell = sheet.cell(index, column)
            _set_value(cell, value)
            shown = 10 if isinstance(value, date | float) else len(str(cell.value))
            widths[column - 1] = max(widths[column - 1], shown)
    for column, width in enumerate(widths, start=1):
        letter = get_column_letter(column)
        sheet.column_dimensions[letter].width = min(width + 3, _MAX_COLUMN_WIDTH)
    sheet.freeze_panes = "A2"
    if table.rows:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(table.header))}{len(table.rows) + 1}"


def _set_value(cell: Cell, value: Any) -> None:
    if isinstance(value, date):
        cell.value = value
        cell.number_format = "yyyy-mm-dd"
    elif isinstance(value, float):
        if value - value != 0:  # NaN and infinity have no Excel form
            return
        cell.value = value
        cell.number_format = "0.00"
    elif isinstance(value, str):
        text = ILLEGAL_CHARACTERS_RE.sub("", _EXCEL_ERROR.sub(r"\1 error", value))
        cell.value = text
        cell.data_type = "s"  # otherwise text beginning with "=" would become a formula
        if fill := _STATUS_FILLS.get(text):
            cell.fill = fill
        if len(text) > _MAX_COLUMN_WIDTH:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    else:
        cell.value = value


def _deterministic_bytes(book: Workbook) -> bytes:
    """The saved workbook without the clock times that openpyxl and zip files normally record."""
    draft = io.BytesIO()
    # Workbook.save() would overwrite the modified date with the current time.
    ExcelWriter(book, zipfile.ZipFile(draft, "w", zipfile.ZIP_DEFLATED)).save()
    final = io.BytesIO()
    with zipfile.ZipFile(draft) as source, zipfile.ZipFile(final, "w") as target:
        for name in source.namelist():
            entry = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
            entry.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(entry, source.read(name))
    return final.getvalue()
