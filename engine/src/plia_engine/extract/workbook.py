"""Forensic OOXML reader: every populated cell, exactly as stored.

openpyxl's object model is slow on this workbook and hides what the audit needs (cached value *and*
formula, raw numeric text, error codes, styled-but-empty cells), so worksheets are parsed straight
from the package XML. Nothing here interprets PLIA content; that lives in ``sheets.py``.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple
from xml.etree import ElementTree as ET

from openpyxl.formula.translate import Translator
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.datetime import from_excel

MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

_REF = re.compile(r"([A-Z]+)(\d+)")


class WorkbookLayoutError(ValueError):
    """The workbook is readable but is not laid out the way the extractor was audited against."""


class Cell(NamedTuple):
    """One populated cell. ``value`` is the unparsed XML text, so numeric precision is preserved."""

    kind: str  # OOXML type: n (number), s/str/inlineStr (text), b (boolean), e (error)
    value: str | None
    formula: str | None  # None: no formula. "": follower of the shared formula ``shared_index``.
    shared_index: str | None
    style: int


class DefinedName(NamedTuple):
    name: str
    scope: str | None  # worksheet name for sheet-scoped names, None for workbook scope
    refers_to: str

    @property
    def qualified(self) -> str:
        return f"{self.scope}!{self.name}" if self.scope else self.name

    @property
    def is_broken(self) -> bool:
        return "#REF!" in self.refers_to


class Relationship(NamedTuple):
    kind: str
    target: str


def split_ref(ref: str) -> tuple[int, int]:
    """``"C36"`` -> ``(36, 3)``."""
    match = _REF.fullmatch(ref)
    if match is None:
        raise ValueError(f"Not an A1 cell reference: {ref!r}")
    return int(match[2]), column_index_from_string(match[1])


def shift_column(column: str, offset: int) -> str:
    return get_column_letter(column_index_from_string(column) + offset)


def column_range(first: str, last: str) -> list[str]:
    span = range(column_index_from_string(first), column_index_from_string(last) + 1)
    return [get_column_letter(index) for index in span]


class Package:
    """The zipped OOXML parts, read once so the hash always describes the bytes that were parsed."""

    def __init__(self, path: Path) -> None:
        data = path.read_bytes()
        self.filename = path.name
        self.size_bytes = len(data)
        self.sha256 = hashlib.sha256(data).hexdigest()
        self._zip = zipfile.ZipFile(io.BytesIO(data))
        self._parts = set(self._zip.namelist())

    def __contains__(self, part: str) -> bool:
        return part in self._parts

    def read(self, part: str) -> bytes:
        try:
            return self._zip.read(part)
        except KeyError as exc:
            raise WorkbookLayoutError(f"{self.filename} has no part {part!r}") from exc

    def xml(self, part: str) -> ET.Element:
        return ET.fromstring(self.read(part))

    def relationships(self, part: str) -> dict[str, Relationship]:
        folder, name = posixpath.split(part)
        rels_part = f"{folder}/_rels/{name}.rels"
        if rels_part not in self:
            return {}
        found = {}
        for rel in self.xml(rels_part):
            target = rel.get("Target", "")
            if rel.get("TargetMode") != "External":
                target = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
            found[rel.get("Id", "")] = Relationship(rel.get("Type", "").rsplit("/", 1)[-1], target)
        return found


@dataclass
class Styles:
    """Number formats by cell-style index; the only way to tell a date from a plain serial."""

    formats: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._is_date = [bool(is_date_format(code)) for code in self.formats]

    def format_code(self, style: int) -> str:
        return self.formats[style] if style < len(self.formats) else "General"

    def is_date(self, style: int) -> bool:
        return style < len(self._is_date) and self._is_date[style]


@dataclass
class Sheet:
    name: str
    index: int  # 1-based tab position
    part: str
    styles: Styles
    code_name: str | None = None
    cells: dict[str, Cell] = field(default_factory=dict)  # row-major order
    shared_formulas: dict[str, tuple[str, str]] = field(default_factory=dict)
    comments: dict[str, str] = field(default_factory=dict)
    relationships: dict[str, Relationship] = field(default_factory=dict)
    max_row: int = 0
    max_col: int = 0
    cell_elements: int = 0  # includes cells that only carry a style
    control_count: int = 0
    xml_bytes: int = 0

    def text(self, ref: str) -> str | None:
        """Raw cached text of any cell kind, or None when blank."""
        cell = self.cells.get(ref)
        return cell.value if cell and cell.value not in (None, "") else None

    def label(self, ref: str) -> str:
        """Trimmed text for headers and names, where the workbook pads with stray spaces."""
        return (self.text(ref) or "").strip()

    def number(self, ref: str) -> float | None:
        cell = self.cells.get(ref)
        if cell is None or cell.kind != "n" or cell.value in (None, ""):
            return None
        return float(cell.value)

    def error(self, ref: str) -> str | None:
        cell = self.cells.get(ref)
        return cell.value if cell and cell.kind == "e" else None

    def formula(self, ref: str) -> str | None:
        """Formula as Excel shows it, with shared formulas translated to this cell."""
        cell = self.cells.get(ref)
        if cell is None or cell.formula is None:
            return None
        if cell.formula or cell.shared_index not in self.shared_formulas:
            return f"={cell.formula}"
        origin, master = self.shared_formulas[cell.shared_index]
        return Translator(f"={master}", origin=origin).translate_formula(ref)

    def has_formula(self, ref: str) -> bool:
        cell = self.cells.get(ref)
        return cell is not None and cell.formula is not None

    def number_format(self, ref: str) -> str:
        cell = self.cells.get(ref)
        return self.styles.format_code(cell.style) if cell else "General"

    def is_date_formatted(self, ref: str) -> bool:
        cell = self.cells.get(ref)
        return cell is not None and cell.kind == "n" and self.styles.is_date(cell.style)

    def date(self, ref: str) -> date | None:
        """The cell as a date, honouring its number format: an unformatted serial is not a date."""
        shown = self.datetime(ref)
        return shown.date() if shown else None

    def datetime(self, ref: str) -> datetime | None:
        serial = self.number(ref)
        if serial is None or serial < 1 or not self.is_date_formatted(ref):
            return None
        return from_excel(serial)

    def year(self, ref: str) -> int | None:
        value = self.number(ref)
        return int(value) if value is not None else None

    def describe(self, ref: str) -> dict[str, Any]:
        """A summary cell with enough context to tell computed, hardcoded and broken apart."""
        error = self.error(ref)
        number = self.number(ref)
        return {
            "value": None if error else (number if number is not None else self.text(ref)),
            "error": error,
            "formula": self.formula(ref),
            "hardcoded": self.text(ref) is not None and not self.has_formula(ref),
        }

    def source(self, ref: str) -> str:
        return f"{self.name}!{ref}"

    def errors(self) -> Iterator[tuple[str, str]]:
        for ref, cell in self.cells.items():
            if cell.kind == "e" and cell.value:
                yield ref, cell.value

    def require(self, anchors: dict[str, str]) -> None:
        """Fail loudly when a header moved, instead of silently reading the wrong column."""
        for ref, expected in anchors.items():
            found = self.label(ref)
            if found != expected:
                raise WorkbookLayoutError(
                    f"{self.name}!{ref}: expected header {expected!r}, found {found!r}"
                )


@dataclass
class Workbook:
    filename: str
    sha256: str
    size_bytes: int
    sheets: list[Sheet]
    defined_names: list[DefinedName]

    @cached_property
    def _by_name(self) -> dict[str, Sheet]:
        return {sheet.name: sheet for sheet in self.sheets}

    def sheet(self, name: str) -> Sheet:
        try:
            return self._by_name[name]
        except KeyError as exc:
            raise WorkbookLayoutError(f"{self.filename} has no worksheet {name!r}") from exc


def read_workbook(package: Package) -> Workbook:
    root = package.xml("xl/workbook.xml")
    properties = root.find(f"{MAIN_NS}workbookPr")
    if properties is not None and properties.get("date1904") in ("1", "true"):
        raise WorkbookLayoutError("1904-epoch workbooks are not supported; every date would shift")

    relationships = package.relationships("xl/workbook.xml")
    shared_strings = _read_shared_strings(package)
    styles = _read_styles(package)
    sheets = [
        _read_sheet(
            package,
            name=element.get("name", ""),
            index=index,
            part=relationships[element.get(REL_ID, "")].target,
            shared_strings=shared_strings,
            styles=styles,
        )
        for index, element in enumerate(root.iterfind(f"{MAIN_NS}sheets/{MAIN_NS}sheet"), start=1)
    ]
    defined_names = []
    for element in root.iterfind(f"{MAIN_NS}definedNames/{MAIN_NS}definedName"):
        scope_index = element.get("localSheetId")
        scope = sheets[int(scope_index)].name if scope_index is not None else None
        defined_names.append(DefinedName(element.get("name", ""), scope, element.text or ""))
    return Workbook(package.filename, package.sha256, package.size_bytes, sheets, defined_names)


def _rich_text(element: ET.Element) -> str:
    """Text of a string item, skipping phonetic hints (``rPh``)."""
    parts = [element.findtext(f"{MAIN_NS}t") or ""]
    parts += [run.findtext(f"{MAIN_NS}t") or "" for run in element.iterfind(f"{MAIN_NS}r")]
    return "".join(parts)


def _read_shared_strings(package: Package) -> list[str]:
    if "xl/sharedStrings.xml" not in package:
        return []
    root = package.xml("xl/sharedStrings.xml")
    return [_rich_text(item) for item in root.iterfind(f"{MAIN_NS}si")]


def _read_styles(package: Package) -> Styles:
    if "xl/styles.xml" not in package:
        return Styles()
    root = package.xml("xl/styles.xml")
    codes = dict(BUILTIN_FORMATS)
    for element in root.iter(f"{MAIN_NS}numFmt"):
        codes[int(element.get("numFmtId", "0"))] = element.get("formatCode", "General")
    return Styles(
        [
            codes.get(int(xf.get("numFmtId", "0")), "General")
            for xf in root.iterfind(f"{MAIN_NS}cellXfs/{MAIN_NS}xf")
        ]
    )


def _read_sheet(
    package: Package,
    *,
    name: str,
    index: int,
    part: str,
    shared_strings: list[str],
    styles: Styles,
) -> Sheet:
    data = package.read(part)
    root = ET.fromstring(data)
    sheet = Sheet(name=name, index=index, part=part, styles=styles, xml_bytes=len(data))
    sheet.relationships = package.relationships(part)
    properties = root.find(f"{MAIN_NS}sheetPr")
    sheet.code_name = properties.get("codeName") if properties is not None else None
    # Controls appear in both branches of an mc:AlternateContent block, so count distinct shapes.
    sheet.control_count = len({c.get("shapeId") for c in root.iter(f"{MAIN_NS}control")})
    sheet.comments = _read_comments(package, sheet.relationships)

    value_tag, formula_tag, inline_tag = f"{MAIN_NS}v", f"{MAIN_NS}f", f"{MAIN_NS}is"
    cells = sheet.cells
    for row in root.iterfind(f"{MAIN_NS}sheetData/{MAIN_NS}row"):
        if not len(row):
            continue
        sheet.cell_elements += len(row)
        sheet.max_row = max(sheet.max_row, int(row.get("r", "0")))
        sheet.max_col = max(sheet.max_col, split_ref(row[-1].get("r", ""))[1])
        for element in row:
            if not len(element):  # styled but empty: most of this workbook's cells
                continue
            ref = element.get("r", "")
            kind = element.get("t", "n")
            value = formula = shared_index = None
            for child in element:
                if child.tag == value_tag:
                    value = child.text or ""
                    if kind == "s":
                        value = shared_strings[int(value)]
                elif child.tag == formula_tag:
                    formula = child.text or ""
                    if child.get("t") == "shared":
                        shared_index = child.get("si")
                        if formula and shared_index is not None:
                            sheet.shared_formulas[shared_index] = (ref, formula)
                elif child.tag == inline_tag:
                    value = _rich_text(child)
            if value is not None or formula is not None:
                style = int(element.get("s", "0"))
                cells[ref] = Cell(kind, value, formula, shared_index, style)
    return sheet


def _read_comments(package: Package, relationships: dict[str, Relationship]) -> dict[str, str]:
    comments = {}
    for relationship in relationships.values():
        if relationship.kind != "comments":
            continue
        root = package.xml(relationship.target)
        authors = [author.text or "" for author in root.iter(f"{MAIN_NS}author")]
        for element in root.iter(f"{MAIN_NS}comment"):
            body = element.find(f"{MAIN_NS}text")
            text = _rich_text(body) if body is not None else ""
            # Keep the note, not who typed it: Excel prefixes the author's name to the body, and
            # precedes threaded comments with an upgrade notice.
            author = authors[int(element.get("authorId", "0"))]
            text = text.removeprefix(f"{author}:").rpartition("Comment:\n")[2]
            comments[element.get("ref", "")] = " ".join(text.split())
    return comments
