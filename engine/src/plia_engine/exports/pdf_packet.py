"""The Consent Judgment compliance packet as a self-contained PDF.

Written directly in PDF 1.4 with the built-in Helvetica fonts, so it needs no Cairo, no WeasyPrint
and no installed fonts. Equal inputs always give byte-identical files.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import UTC
from pathlib import Path
from typing import Any, NamedTuple

from ..bake.baker import attainment
from ..contracts import RemediatedDataset, WorkbookExtract
from ..db.seed import CONSENT_JUDGMENT_LIMIT_UG_L, CONSENT_JUDGMENT_TARGET_PCT
from ..remediate.rules import FLAG_CROSS_SITE_DUPLICATE
from .xlsx_exporter import LAKE_PARAMETERS, WARNING_PARAMETERS

_YEARS_SHOWN = 10
_HELD_NOTE = "Held for BCD review: same digits at another site"


def export_compliance_pdf(
    dataset: RemediatedDataset, facts: dict[str, Any] | None, out_path: Path | str
) -> Path:
    """Write the packet to ``out_path`` and return it.

    ``facts`` is the baked ``summary_latest`` document. When given, its ``consent_judgment`` block is
    printed as published, so the packet and the public site show the same figures. Otherwise the
    figures are calculated from ``dataset`` by the same function the bake uses.
    """
    extract, log = dataset.extract, dataset.correction_log
    judgment = (facts or {}).get("consent_judgment") or _judgment(extract)
    generated = log.generated_at.astimezone(UTC) if log.generated_at.tzinfo else log.generated_at
    document = _Document(
        title="Big Platte Lake Consent Judgment Compliance Packet",
        footer=f"Dataset {log.dataset_version}  |  Source SHA-256 {log.source_sha256[:16]}",
        created=f"D:{generated:%Y%m%d%H%M%S}Z",
    )
    document.title()
    sources = extract.source_filename
    if approved := len(extract.metadata.get("approved_files", ())):
        sources += f" and {approved} approved lab or sonde file{'s' if approved > 1 else ''}"
    document.paragraph(
        f"Dataset {log.dataset_version}, generated {generated:%Y-%m-%d} from {sources}."
    )
    document.paragraph(f"Source SHA-256: {log.source_sha256}", size=8)

    _judgment_section(document, judgment)
    _readings_section(document, extract)
    _warnings_section(document, extract)
    _corrections_section(document, dataset)

    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(document.render())
    os.replace(temporary, path)
    return path


# --- Sections ------------------------------------------------------------------------------------


def _judgment(extract: WorkbookExtract) -> dict[str, Any] | None:
    samples = [
        (r.sample_date, r.value)
        for r in extract.lake_chemistry
        if r.parameter == "vol_wt_tp" and r.value is not None
    ]
    if not samples:
        return None
    return {
        "limit": CONSENT_JUDGMENT_LIMIT_UG_L,
        "target_attainment_pct": CONSENT_JUDGMENT_TARGET_PCT,
        **attainment(samples, CONSENT_JUDGMENT_LIMIT_UG_L),
    }


def _judgment_section(document: _Document, judgment: dict[str, Any] | None) -> None:
    document.heading("Consent Judgment attainment")
    if judgment is None:
        document.paragraph("This dataset holds no volume-weighted lake phosphorus samples.")
        return
    limit, target = judgment["limit"], judgment["target_attainment_pct"]
    latest, years = judgment["latest"], judgment["calendar_years"]
    document.paragraph(
        f"The judgment requires volume-weighted total phosphorus of {limit:.1f} µg/L or less on at "
        f"least {target:g}% of days."
    )
    document.paragraph(
        f"Latest sample, {latest['date']}: {latest['value']:.2f} µg/L, "
        f"{'above' if latest['exceeds_limit'] else 'at or below'} the limit.",
        bold=True,
    )
    document.table(
        (
            _Column("Period", 140),
            _Column("Mean (µg/L)", 90, right=True),
            _Column("Days at or below limit", 110, right=True),
            _Column("Attainment", 80, right=True),
            _Column("Target", 84),
        ),
        [
            _period_row(_year_label(period), period, target)
            for period in reversed(years[-_YEARS_SHOWN:])
        ]
        + [
            _period_row(f"Last {period['window_days']} days", period, target)
            for period in judgment["rolling_windows"]
        ],
    )
    document.paragraph(
        "Days between samples are linearly interpolated, and only days up to the latest sample are "
        "counted. The workbook divides by 365 even for an unfinished year, so its figure differs.",
        size=8,
    )


def _year_label(period: dict[str, Any]) -> str:
    finished = period["days_evaluated"] >= 365
    return str(period["year"]) if finished else f"{period['year']} (partial year)"


def _period_row(name: str, period: dict[str, Any], target: float) -> tuple[str, ...]:
    return (
        name,
        f"{period['mean']:.2f}",
        f"{period['days_attained']} of {period['days_evaluated']}",
        f"{period['attainment_pct']:.1f}%",
        "Met" if period["meets_target"] else f"Below {target:g}%",
    )


def _readings_section(document: _Document, extract: WorkbookExtract) -> None:
    document.heading("Latest lake readings")
    lake = {
        r.parameter: r
        for r in sorted(extract.lake_chemistry, key=lambda r: (r.sample_date, r.row_num))
        if r.value is not None
    }
    document.table(
        (
            _Column("Parameter", 240),
            _Column("Value", 70, right=True),
            _Column("Unit", 60),
            _Column("Sampled", 134),
        ),
        [
            (
                label,
                f"{lake[name].value:.2f}",
                unit.replace("ug", "µg"),
                str(lake[name].sample_date),
            )
            for name, (label, unit) in LAKE_PARAMETERS.items()
            if name in lake
        ],
    )
    document.heading("Latest stream phosphorus")
    streams = {
        r.site: r
        for r in sorted(
            (r for r in extract.stream_chemistry if r.sample_date and r.tp_ug_l is not None),
            key=lambda r: (r.sample_date, r.row_num),
        )
    }
    document.table(
        (
            _Column("Site", 110),
            _Column("Total P (µg/L)", 84, right=True),
            _Column("Sampled", 80),
            _Column("Note", 230),
        ),
        [
            (
                site,
                f"{r.tp_ug_l:.2f}",
                str(r.sample_date),
                _HELD_NOTE if FLAG_CROSS_SITE_DUPLICATE in r.flags else "",
            )
            for site, r in sorted(streams.items())
        ],
    )


def _warnings_section(document: _Document, extract: WorkbookExtract) -> None:
    document.heading("Active warnings")
    active = [w for w in extract.warnings if w.status in ("red", "yellow", "stale")]
    if not active:
        document.paragraph("No reading is past a warning threshold.")
        return

    def number(value: float | None) -> str:
        return "" if value is None else f"{value:.2f}"

    document.table(
        (
            _Column("Site", 90),
            _Column("Parameter", 150),
            _Column("Value", 50, right=True),
            _Column("Date", 64),
            _Column("Yellow", 50, right=True),
            _Column("Red", 50, right=True),
            _Column("Status", 50),
        ),
        [
            (
                w.site,
                WARNING_PARAMETERS.get(w.parameter, (w.parameter, ""))[0],
                number(w.last_value),
                str(w.last_date or ""),
                number(w.yellow_threshold),
                number(w.red_threshold),
                w.status.capitalize(),
            )
            for w in active
        ],
    )
    document.paragraph("Stale means the site was not sampled on the latest trip.", size=8)


def _corrections_section(document: _Document, dataset: RemediatedDataset) -> None:
    entries = dataset.correction_log.entries
    document.heading("Correction log")
    document.paragraph(
        f"{len(entries)} defects in the source workbook were corrected or flagged. Source cells are "
        "never edited; every change is listed here."
        if entries
        else "No defects were found in the source workbook."
    )
    for entry in entries:
        review = ", BCD review required" if entry.requires_bcd_review else ""
        document.paragraph(f"{entry.defect_id}  {entry.title}", bold=True, keep_with_next=48)
        document.paragraph(
            f"{entry.sheet}: {entry.severity} severity, {entry.affected_count} "
            f"{getattr(entry, 'affected_unit', 'items')} {entry.action}{review}.",
            size=8.5,
        )
        document.paragraph(f"Before: {entry.raw_sample}", size=8.5, indent=10)
        document.paragraph(f"After: {entry.remediated_sample}", size=8.5, indent=10)
        document.paragraph(entry.rationale, size=8.5, indent=10, after=7)


# --- PDF -----------------------------------------------------------------------------------------

_PAGE_WIDTH, _PAGE_HEIGHT = 612, 792  # US Letter, in points
_MARGIN = 54
_BODY_WIDTH = _PAGE_WIDTH - 2 * _MARGIN
_SUBSTITUTES = str.maketrans({"≤": "<=", "≥": ">=", "→": "->", "−": "-", "μ": "µ", "\t": " "})

# Advance widths of Helvetica and Helvetica-Bold, characters 32 to 126, in 1/1000 of the font size.
# From Adobe's Core 14 font metrics.
_WIDTHS = {
    False: (
        278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
        556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
        1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
        667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
        333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
        556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
    ),
    True: (
        278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
        556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
        975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
        667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
        333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
        611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
    ),
}  # fmt: skip


class _Column(NamedTuple):
    title: str
    width: float
    right: bool = False


def _text_width(text: str, size: float, bold: bool) -> float:
    widths = _WIDTHS[bold]
    # The few accented characters in use are about as wide as a digit.
    units = sum(widths[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in text)
    return units * size / 1000


def _wrap(text: str, width: float, size: float, bold: bool) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        while _text_width(word, size, bold) > width:  # a hash or path longer than the line
            cut = next(
                n for n in range(len(word), 0, -1) if _text_width(word[:n], size, bold) <= width
            )
            if line:
                lines.append(line)
                line = ""
            lines.append(word[:cut])
            word = word[cut:]
        candidate = f"{line} {word}".strip()
        if _text_width(candidate, size, bold) > width:
            lines.append(line)
            line = word
        else:
            line = candidate
    return [*lines, line] if line or not lines else lines


def _pdf_string(text: str) -> bytes:
    encoded = text.encode("cp1252", errors="replace")
    for character in (b"\\", b"(", b")"):
        encoded = encoded.replace(character, b"\\" + character)
    return b"(" + encoded + b")"


class _Document:
    """Flows headings, paragraphs and tables down Letter pages."""

    def __init__(self, title: str, footer: str, created: str) -> None:
        self._title, self._footer, self._created = title, footer, created
        self._pages: list[list[bytes]] = []
        self._new_page()

    def title(self) -> None:
        self._draw_lines(_wrap(self._title, _BODY_WIDTH, 17, True), 17, True, _MARGIN)
        self._y -= 6

    def heading(self, text: str) -> None:
        self._need(70)  # keeps a heading with the start of its content
        self._y -= 12
        self._draw_lines([text], 12.5, True, _MARGIN)
        self._rule(self._y - 1.5, 0.8)
        self._y -= 6

    def paragraph(
        self,
        text: str,
        *,
        size: float = 9.5,
        bold: bool = False,
        indent: float = 0,
        after: float = 3,
        keep_with_next: float = 0,
    ) -> None:
        lines = _wrap(text.translate(_SUBSTITUTES), _BODY_WIDTH - indent, size, bold)
        self._need(keep_with_next)
        self._draw_lines(lines, size, bold, _MARGIN + indent)
        self._y -= after

    def table(self, columns: Sequence[_Column], rows: Sequence[Sequence[str]]) -> None:
        self._table_row(columns, [column.title for column in columns], bold=True)
        for row in rows:
            self._table_row(
                columns,
                row,
                bold=False,
                on_new_page=lambda: self._table_row(columns, [c.title for c in columns], bold=True),
            )
        self._y -= 6

    def _table_row(
        self,
        columns: Sequence[_Column],
        row: Sequence[str],
        *,
        bold: bool,
        on_new_page: Callable[[], None] | None = None,
    ) -> None:
        size, leading, padding = 8.5, 11, 5
        cells = [
            _wrap(text.translate(_SUBSTITUTES), column.width - 2 * padding, size, bold)
            for column, text in zip(columns, row, strict=True)
        ]
        height = leading * max(map(len, cells)) + 4
        if self._need(height) and on_new_page:
            on_new_page()
        x = _MARGIN
        for column, lines in zip(columns, cells, strict=True):
            for index, line in enumerate(lines):
                left = x + padding
                if column.right:
                    left = x + column.width - padding - _text_width(line, size, bold)
                self._text(left, self._y - leading * (index + 1) + 1, line, size, bold)
            x += column.width
        self._y -= height
        self._rule(self._y, 0.8 if bold else 0.25)

    def _new_page(self) -> None:
        self._pages.append([])
        self._y = float(_PAGE_HEIGHT - _MARGIN)

    def _need(self, height: float) -> bool:
        """Start a new page when ``height`` does not fit; True when one was started."""
        if self._y - height >= _MARGIN:
            return False
        self._new_page()
        return True

    def _draw_lines(self, lines: list[str], size: float, bold: bool, x: float) -> None:
        for line in lines:
            self._need(size * 1.25)
            self._y -= size * 1.25
            self._text(x, self._y + size * 0.25, line, size, bold)

    def _text(self, x: float, y: float, text: str, size: float, bold: bool) -> None:
        self._pages[-1].append(
            f"BT /{'F2' if bold else 'F1'} {size:g} Tf {x:.2f} {y:.2f} Td ".encode()
            + _pdf_string(text)
            + b" Tj ET"
        )

    def _rule(self, y: float, thickness: float) -> None:
        end = _PAGE_WIDTH - _MARGIN
        self._pages[-1].append(f"{thickness:g} w {_MARGIN} {y:.2f} m {end} {y:.2f} l S".encode())

    def render(self) -> bytes:
        total = len(self._pages)
        objects: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R /Lang (en-US) /ViewerPreferences "
            b"<< /DisplayDocTitle true >> >>",
            b"<< /Type /Pages /Count %d /Kids [%s] >>"
            % (total, b" ".join(b"%d 0 R" % (6 + 2 * n) for n in range(total))),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
            b"/Encoding /WinAnsiEncoding >>",
            b"<< /Title %s /Producer (PLIA water quality engine) /CreationDate (%s) >>"
            % (_pdf_string(self._title), self._created.encode()),
        ]
        for number, operations in enumerate(self._pages, start=1):
            footer = f"{self._footer}  |  Page {number} of {total}"
            line = f"BT /F1 7.5 Tf {_MARGIN} {_MARGIN - 22} Td ".encode()
            stream = b"\n".join([*operations, line + _pdf_string(footer) + b" Tj ET"])
            objects.append(
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
                b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> >>"
                % (_PAGE_WIDTH, _PAGE_HEIGHT, 5 + 2 * number)
            )
            objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))

        output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, body in enumerate(objects, start=1):
            offsets.append(len(output))
            output += b"%d 0 obj\n%s\nendobj\n" % (number, body)
        start = len(output)
        output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        for offset in offsets:
            output += b"%010d 00000 n \n" % offset
        output += b"trailer\n<< /Size %d /Root 1 0 R /Info 5 0 R >>\n" % (len(objects) + 1)
        output += b"startxref\n%d\n%%%%EOF\n" % start
        return bytes(output)
