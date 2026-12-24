"""Read bi-weekly lab and sonde files into the shared contract's records.

As in ``extract``, values are transcribed and never corrected: anything doubtful is flagged here and
judged by ``qa_gate``. Rows that cannot become a record are listed in ``IntakeFile.issues``.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import combinations, groupby
from math import isfinite
from pathlib import Path
from statistics import fmean
from typing import Any, NamedTuple

import openpyxl

from ..contracts import (
    LakeChemistryRecord,
    LakeProbeRecord,
    StreamChemistryRecord,
    StreamProbeRecord,
)
from ..db.seed import LAKE_ALIAS, STATIONS

FEET_PER_METER = 1 / 0.3048

FLAG_LAB_EXCLUDED = "lab_excluded_replicate"
FLAG_AVERAGE_NOT_REPRODUCED = "lab_average_not_reproduced"
FLAG_SUMMARY_MISMATCH = "lab_summary_mismatch"

IntakeRecord = LakeChemistryRecord | LakeProbeRecord | StreamChemistryRecord | StreamProbeRecord
Row = list[Any]

_SITES = {
    name.casefold(): station.site
    for station in STATIONS
    for name in (station.name, station.label, *station.aliases)
}
_LAKE_LAYERS = {
    "lake sur": ("sur_tp", "Sur"),
    "lake mid": ("mid_tp", "Mid"),
    "lake bot": ("bot_tp", "Bot"),
}
_DATE_FORMATS = tuple(
    day + time
    for day in ("%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d")
    for time in ("", " %H:%M", " %H:%M:%S", " %I:%M %p", " %I:%M:%S %p")
)

#: "13-Aug-26", as Excel saves the dates of the lab's sheet to CSV, or "August 13, 2026".
_NAMED_MONTH = re.compile(
    r"(?:(\d{1,2})[- /]([a-z]{3,9})[- /]|([a-z]{3,9}) (\d{1,2}), ?)(\d{4}|\d{2})", re.IGNORECASE
)
_MONTHS = (
    "january february march april may june july august september october november december".split()
)


class IntakeError(ValueError):
    """The file as a whole cannot be read as the expected export."""


@dataclass(frozen=True)
class IntakeFile:
    source_filename: str
    source_sha256: str
    records: list[IntakeRecord]
    issues: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def workbook_site(name: str) -> str | None:
    """The PLIA workbook's label for a site, or None when nobody has used that name for one."""
    return _SITES.get(_key(name))


def decimal_places(value: float) -> int:
    """Digits after the point in the shortest text that reads back as ``value``."""
    text = f"{value!r}"
    return 0 if "e" in text else len(text.partition(".")[2].rstrip("0"))


def agrees_at_entry_precision(exact: float, entered: float, least_digits: int = 2) -> bool:
    """Whether ``entered`` is ``exact`` as someone would type it: rounded, to 0.01 or finer."""
    return abs(exact - entered) <= 0.5 * 10.0 ** -max(least_digits, decimal_places(entered)) + 1e-9


def agree_when_rounded(first: float, second: float, least_digits: int = 2) -> bool:
    """Whether two numbers can be one result, written down with more decimals and with fewer."""
    entered, exact = sorted((first, second), key=decimal_places)
    return agrees_at_entry_precision(exact, entered, least_digits)


def average_tolerance(reported: float) -> float:
    """How far the mean of the bottles may lie from ``reported`` and still be the same average.

    A retyped CSV holds rounded numbers, so allow for the digits it was given with.
    """
    return max(1e-9, 10.0 ** -max(2, decimal_places(reported)))


# --- Cells and tables --------------------------------------------------------------------------


def _key(value: Any) -> str:
    text = str(value).replace("’", "'") if isinstance(value, str) else ""
    return " ".join(text.split()).casefold().rstrip(".")


def cell_text(value: Any) -> str | None:
    """Trimmed text of a cell; None when blank. Whole floats lose their ``.0``, as in Excel."""
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip() or None


def cell_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool | date):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def cell_date(value: Any) -> datetime | None:
    """A date cell, or text in ISO or US month-first form or with a named month.

    Bare numbers are never dates.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = _numeric_month(value.strip()) if isinstance(value, str) else ""
    if not re.search(r"\d[/-]\d", text):
        return None
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        pass
    for pattern in _DATE_FORMATS:
        try:
            return datetime.strptime(text.replace("-", "/"), pattern)
        except ValueError:
            continue
    return None


def _numeric_month(text: str) -> str:
    """``text`` with its month as a number, when it is a date that names the month."""
    if not (match := _NAMED_MONTH.fullmatch(text)):
        return text
    day, month, month_first, day_after, year = match.groups()
    name = (month or month_first).casefold()
    number = next((n for n, full in enumerate(_MONTHS, 1) if full.startswith(name)), None)
    return f"{number}/{day or day_after}/{year}" if number else text


def read_source(source: Path | str | bytes, filename: str | None = None) -> tuple[bytes, str]:
    """File content and its original name. Bytes carry no name, so they need ``filename``."""
    if isinstance(source, bytes):
        if not filename:
            raise ValueError("filename is required when passing bytes")
        return source, filename
    path = Path(source)
    return path.read_bytes(), filename or path.name


def read_sheets(content: bytes) -> list[tuple[str, list[Row]]]:
    """Every worksheet as rows of plain values. The format is taken from the bytes, not the name."""
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        return _read_xls(content)
    if content.startswith(b"PK\x03\x04"):
        book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            return [
                (sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)])
                for sheet in book.worksheets
            ]
        finally:
            book.close()
    return [("CSV", _csv_rows(content))]


def _csv_rows(content: bytes) -> list[Row]:
    text = _decode(content)
    start = text[:10_000]
    delimiter = "\t" if start.count("\t") > start.count(",") else ","
    return list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))


def _read_xls(content: bytes) -> list[tuple[str, list[Row]]]:
    try:
        import xlrd  # the only maintained reader for the legacy binary format
    except ImportError as error:
        raise IntakeError("Reading a legacy .xls file needs the 'xlrd' package") from error
    try:
        book = xlrd.open_workbook(file_contents=content)
    except xlrd.XLRDError as error:
        raise IntakeError(f"Not a readable .xls workbook: {error}") from error

    def plain(cell: Any) -> Any:
        if cell.ctype == xlrd.XL_CELL_DATE:
            return xlrd.xldate_as_datetime(cell.value, book.datemode)
        if cell.ctype == xlrd.XL_CELL_ERROR:
            return xlrd.error_text_from_code.get(cell.value, "#ERROR!")
        if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
            return None
        return bool(cell.value) if cell.ctype == xlrd.XL_CELL_BOOLEAN else cell.value

    return [
        (sheet.name, [[plain(cell) for cell in sheet.row(r)] for r in range(sheet.nrows)])
        for sheet in book.sheets()
    ]


def _decode(content: bytes) -> str:
    if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


# --- MDNR Platte River State Fish Hatchery lab results -------------------------------------------

#: Header words by column: the lab's own, and the others the portal takes in a retyped table.
_LAB_COLUMNS = {
    words: name
    for name, accepted in {
        "site": ("site name", "site", "station", "station name", "location"),
        "date": ("sample date", "date", "collection date", "date collected"),
        "bottle": ("bottle", "bottle id", "bottle number", "replicate", "rep"),
        "absorbance": ("abs",),
        "dilution": ("dilution",),
        "curve": ("l or h",),
        "tp": ("tp", "tp ug/l", "total phosphorus", "total phosphorus ug/l", "result", "value"),
        "average": ("average", "avg", "mean", "average ug/l", "mean ug/l"),
    }.items()
    for words in accepted
}
#: A column that holds one bottle of every sample, such as "Rep 1 (ug/L)", "TP2" or "Bottle C".
_BOTTLE_COLUMN = re.compile(
    r"(tp )?(ug/l )?(rep|replicate|bottle|tp|r) ?([1-9]|[abc])( (tp )?ug/l)?"
)


def parse_mdnr_lab_file(
    path_or_bytes: Path | str | bytes,
    filename: str | None = None,
    *,
    sample_date: date | None = None,
) -> IntakeFile:
    """Lake and tributary total phosphorus from an MDNR hatchery lab file (.xls, .xlsx or .csv).

    One record per site and date, from one row per bottle, as the lab writes them, or from one row
    per sample with a column for each bottle. ``value``/``tp_ug_l`` is the average the lab reported;
    every bottle is kept in ``replicates``, including any the lab left out of that average
    (``used: False``). ``sample_date`` is for rows that give no date.
    """
    content, name = read_source(path_or_bytes, filename)
    records: list[IntakeRecord] = []
    issues: list[dict[str, Any]] = []
    metadata: dict[str, Any] = {}
    recognized = False
    for sheet, rows in read_sheets(content):
        header = _lab_header(rows, needs_date=sample_date is None)
        if header is None:
            continue
        recognized = True
        found = _lab_records(sheet, rows, *header, sample_date, issues)
        if found:
            metadata |= _lab_metadata(rows[: header[0]])
        records += found
    if not recognized:
        raise IntakeError(f"{name}: no sheet has 'Site Name', 'Sample Date' and 'TP' columns")
    return IntakeFile(name, hashlib.sha256(content).hexdigest(), records, issues, metadata)


def _lab_header(
    rows: list[Row], *, needs_date: bool
) -> tuple[int, dict[str, int], list[int]] | None:
    """The header row, its known columns, and those that hold one bottle of every sample."""
    for index, row in enumerate(rows):
        labels = [_header_words(value) if isinstance(value, str) else "" for value in row]
        columns: dict[str, int] = {}
        for position, label in enumerate(labels):
            if (name := _LAB_COLUMNS.get(label)) is not None:
                columns.setdefault(name, position)
        bottles = [i for i, label in enumerate(labels) if _BOTTLE_COLUMN.fullmatch(label)]
        if "site" in columns and ("tp" in columns or bottles):
            if "date" in columns or not needs_date:
                return index, columns, bottles
    return None


def _lab_metadata(rows: list[Row]) -> dict[str, Any]:
    """The labelled cells above the table; each value sits to the right of its label."""
    found: dict[str, Any] = {}
    for row in rows:
        for label, value in zip(row, row[1:], strict=False):
            if _key(label) == "measure date" and (measured := cell_date(value)):
                found["measured_on"] = measured.date().isoformat()
            elif _key(label) == "jenway file name" and cell_text(value):
                found["lab_run"] = cell_text(value)
            elif _key(label) == "lab repeat percent" and cell_number(value) is not None:
                found["lab_repeat_limit_pct"] = cell_number(value)
    return found


class _Bottle(NamedTuple):
    row_num: int
    site: str
    day: date | None
    reported: float | None
    values: dict[str, Any]


def _lab_records(
    sheet: str,
    rows: list[Row],
    header_index: int,
    columns: dict[str, int],
    bottle_columns: list[int],
    sample_date: date | None,
    issues: list[dict[str, Any]],
) -> list[IntakeRecord]:
    def cell(row: Row, name: str) -> Any:
        position = columns.get(name)
        return row[position] if position is not None and position < len(row) else None

    beside = max(*columns.values(), *bottle_columns) + 1
    summary, notes = _lab_side_tables(rows, header_index, beside)
    bottles = []
    for index, row in enumerate(rows[header_index + 1 :], start=header_index + 1):
        reported = cell_number(cell(row, "average"))
        measured = [(cell_text(cell(row, "bottle")), cell(row, "tp"))]
        if bottle_columns:
            # Beside the bottles, a TP column is the average the lab reported.
            reported = cell_number(cell(row, "tp")) if reported is None else reported
            measured = [
                (cell_text(rows[header_index][position]), row[position])
                for position in bottle_columns
                if position < len(row) and cell_text(row[position]) is not None
            ] or [(None, None)]
        if reported is None and all(
            name is None and cell_text(raw) is None for name, raw in measured
        ):
            continue  # the template pre-fills site names in rows nobody used
        when = cell_date(cell(row, "date"))
        undated = cell_text(cell(row, "date")) is None
        bottles += [
            _Bottle(
                row_num=index + 1,
                site=cell_text(cell(row, "site")) or "",
                day=when.date() if when else sample_date if undated else None,
                reported=reported,
                values={
                    "bottle": name,
                    "absorbance": cell_number(cell(row, "absorbance")),
                    "dilution": cell_number(cell(row, "dilution")),
                    "tp_ug_l": cell_number(raw),
                    "raw_tp": cell_text(raw),
                },
            )
            for name, raw in measured
        ]

    def sample(bottle: _Bottle) -> tuple[str, date | None, int | None]:
        return _key(bottle.site), bottle.day, bottle.row_num if bottle_columns else None

    records = []
    for (site_key, day, _), members in groupby(bottles, key=sample):
        group = list(members)
        first, last = group[0].row_num, group[-1].row_num
        source_ref = f"{sheet}!{first}:{last}"
        layer = _LAKE_LAYERS.get(site_key)
        site = LAKE_ALIAS if layer else workbook_site(group[0].site)
        reason = None
        if site is None:
            reason = f"unknown site {group[0].site!r}"
        elif layer is None and site == LAKE_ALIAS:
            reason = "no lake layer; write Lake Sur, Lake Mid or Lake Bot"
        elif layer and day is None:
            reason = "no usable sample date"
        if reason:
            issues.append({"source_ref": source_ref, "reason": reason})
            continue

        value, flags = _lab_average(group)
        reported = summary.get(site_key)
        if None not in (reported, value) and not agrees_at_entry_precision(value, reported):
            flags.append(FLAG_SUMMARY_MISMATCH)
        common: dict[str, Any] = {
            "sample_date": day,
            "raw_value": None if value is None else repr(value),
            "row_num": first,
            "source_ref": source_ref,
            "flags": flags,
            "replicates": [bottle.values for bottle in group],
            "lab_summary_value": reported,
            "lab_notes": [text for row, text in notes if first <= row <= last],
        }
        if layer:
            parameter, depth = layer
            records.append(
                LakeChemistryRecord(parameter=parameter, depth_label=depth, value=value, **common)
            )
        else:
            records.append(StreamChemistryRecord(site=site, tp_ug_l=value, **common))
    return records


def _lab_side_tables(
    rows: list[Row], header_index: int, first_column: int
) -> tuple[dict[str, float], list[tuple[int, str]]]:
    """The results summary beside the table (site -> value), and the analyst's free-text notes."""
    summary: dict[str, float] = {}
    notes: list[tuple[int, str]] = []
    for index, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        for position in range(first_column, len(row)):
            if not isinstance(row[position], str) or not (text := row[position].strip()):
                continue
            beside = row[position + 1] if position + 1 < len(row) else None
            if (value := cell_number(beside)) is not None:
                summary.setdefault(_key(text), value)
            elif cell_date(beside) is None and cell_number(text) is None:
                notes.append((index, text))
    return summary, notes


def _lab_average(group: list[_Bottle]) -> tuple[float | None, list[str]]:
    """The lab's reported average, after marking which bottles it is the mean of."""
    measured = [b.values for b in group if b.values["tp_ug_l"] is not None]
    for bottle in group:
        bottle.values["used"] = False
    averages = {b.reported for b in group if b.reported is not None}
    if len(averages) > 1:
        return None, [FLAG_AVERAGE_NOT_REPRODUCED]
    reported = next(iter(averages), None)
    if reported is None:
        for values in measured:
            values["used"] = True
        return _mean([v["tp_ug_l"] for v in measured]), []
    tolerance = average_tolerance(reported)
    for size in range(len(measured), 0, -1):
        for chosen in combinations(measured, size):
            if abs(fmean(v["tp_ug_l"] for v in chosen) - reported) <= tolerance:
                for values in chosen:
                    values["used"] = True
                return reported, [] if size == len(group) else [FLAG_LAB_EXCLUDED]
    return reported, [FLAG_AVERAGE_NOT_REPRODUCED]


def _mean(values: list[float]) -> float | None:
    """The mean without the noise of averaging: 7.1000000000000005 would pass for lab precision."""
    if len(values) < 2:
        return next(iter(values), None)
    return float(f"{fmean(values):.15g}")


# --- BCD YSI sonde export ------------------------------------------------------------------------


def _identity(value: float) -> float:
    return value


class _SondeColumn(NamedTuple):
    pattern: re.Pattern[str]
    name: str
    convert: Callable[[float], float] = _identity


def _celsius_to_f(value: float) -> float:
    return round(value * 9 / 5 + 32, 4)


def _meters_to_ft(value: float) -> float:
    return round(value * FEET_PER_METER, 2)


# Matched against a header reduced to lower-case words, e.g. "ODO mg/L" or "DO (mg/L)" -> "do mg/l".
_SONDE_COLUMNS = (
    _SondeColumn(re.compile(r"(sample )?date\b.*"), "date"),
    _SondeColumn(re.compile(r"time( hh.*)?"), "time"),
    _SondeColumn(re.compile(r"(site|station|location)( name| id)?"), "site"),
    _SondeColumn(re.compile(r"depth (m|meters?)"), "depth_ft", _meters_to_ft),
    _SondeColumn(re.compile(r"depth (ft|feet)"), "depth_ft"),
    _SondeColumn(re.compile(r"((water )?temp(erature)? )?c"), "temp_f", _celsius_to_f),
    _SondeColumn(re.compile(r"((water )?temp(erature)? )?f"), "temp_f"),
    _SondeColumn(re.compile(r"(o?do|ldo|dissolved oxygen) mg/l"), "do_mg_l"),
    # The workbook's conductivity is temperature-compensated: Stone averages 335 uS/cm below 40 F and
    # 317 above 65 F. So only specific conductance maps to it, never a plain "Cond" column.
    _SondeColumn(re.compile(r"(sp ?c(ond)?|specific cond\w*) us/cm"), "cond_us_cm"),
    _SondeColumn(
        re.compile(r"(sp ?c(ond)?|specific cond\w*) ms/cm"),
        "cond_us_cm",
        lambda value: round(value * 1000, 4),
    ),
    _SondeColumn(re.compile(r"ph( units?)?"), "ph"),
    _SondeColumn(re.compile(r"orp mv"), "orp_mv"),
)
_SONDE_MEASURES = ("temp_f", "do_mg_l", "cond_us_cm", "ph", "orp_mv")
_NEEDS_UNIT = re.compile(r"(water )?temp(erature)?|depth|o?do|dissolved oxygen|sp ?c(ond)?")


def parse_bcd_sonde_csv(
    text_or_bytes: str | bytes, filename: str = "sonde.csv", *, sample_date: date | None = None
) -> IntakeFile:
    """Lake depth profiles and stream spot readings from a YSI sonde CSV export.

    Columns are matched by parameter and unit, in any order, because the YSI software lets the
    operator choose them. Celsius and meters become the workbook's Fahrenheit and feet. A known column
    with no unit is refused, since guessing a unit would corrupt every reading in it. ``sample_date``
    is for rows that give no date.
    """
    content = text_or_bytes.encode() if isinstance(text_or_bytes, str) else text_or_bytes
    rows = _csv_rows(content)
    header_index, columns = _sonde_header(rows, filename, needs_date=sample_date is None)
    records: list[IntakeRecord] = []
    issues: list[dict[str, Any]] = []
    for index, row in enumerate(rows[header_index + 1 :], start=header_index + 2):
        cells = {
            name: row[position].strip() if position < len(row) else ""
            for name, (position, _) in columns.items()
        }
        typed_date = cells.get("date", "")
        if not typed_date and not any(cells.get(name) for name in _SONDE_MEASURES):
            continue  # the portal's templates pre-fill sites and depths
        source_ref = f"{filename}!row {index}"
        site = workbook_site(cells["site"])
        when = cell_date(typed_date)
        day = when.date() if when else None if typed_date else sample_date
        if site is None or day is None:
            reason = f"unknown site {cells['site']!r}" if site is None else "no usable sample date"
            issues.append({"source_ref": source_ref, "reason": reason})
            continue

        flags: list[str] = []
        values: dict[str, float | None] = {}
        raw: dict[str, str] = {}
        for name, (_, convert) in columns.items():
            if name in ("date", "time", "site"):
                continue
            number = cell_number(cells[name])
            values[name] = None if number is None else convert(number)
            shown_as_date = cell_date(cells[name])
            if shown_as_date:
                # Excel re-saved the export with a date format on this column (audit DEF-01).
                flags.append(f"{name}_date_formatted")
            raw[name] = shown_as_date.isoformat() if shown_as_date else cells[name]
        common: dict[str, Any] = {
            "sample_date": day,
            "row_num": index,
            "source_ref": source_ref,
            "flags": flags,
            "raw_readings": raw,
            "sample_time": cells.get("time") or None,
        }
        measures = {name: values.get(name) for name in _SONDE_MEASURES}
        if site == LAKE_ALIAS:
            if values.get("depth_ft") is None:
                issues.append({"source_ref": source_ref, "reason": "lake reading has no depth"})
                continue
            records.append(LakeProbeRecord(depth_ft=values["depth_ft"], **measures, **common))
        else:
            records.append(
                StreamProbeRecord(
                    site=site, raw_do=raw.get("do_mg_l") or None, **measures, **common
                )
            )
    used = {position for position, _ in columns.values()}
    ignored = [text for i, text in enumerate(rows[header_index]) if i not in used and text.strip()]
    return IntakeFile(
        filename,
        hashlib.sha256(content).hexdigest(),
        records,
        issues,
        {"ignored_columns": ignored},
    )


def _sonde_header(
    rows: list[Row], filename: str, *, needs_date: bool
) -> tuple[int, dict[str, tuple[int, Callable[[float], float]]]]:
    for index, row in enumerate(rows):
        labels = [_header_words(value) for value in row]
        columns: dict[str, tuple[int, Callable[[float], float]]] = {}
        for position, label in enumerate(labels):
            for column in _SONDE_COLUMNS:
                if column.pattern.fullmatch(label):
                    columns.setdefault(column.name, (position, column.convert))
                    break
        if "site" not in columns or (needs_date and "date" not in columns):
            continue
        vague = [str(row[i]) for i, label in enumerate(labels) if _NEEDS_UNIT.fullmatch(label)]
        if vague:
            raise IntakeError(f"{filename}: these columns do not state a unit: {', '.join(vague)}")
        if columns.keys() & set(_SONDE_MEASURES):
            return index, columns
    raise IntakeError(f"{filename}: no header row with a date, a site and a probe reading")


def _header_words(value: Any) -> str:
    text = str(value).casefold().replace("µ", "u").replace("μ", "u")
    return " ".join(re.sub(r"[^a-z0-9%/]+", " ", text).split())
