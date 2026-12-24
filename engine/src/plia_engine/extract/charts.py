"""Embedded charts, attributed to worksheets by following sheet -> drawing -> chart relationships."""

from __future__ import annotations

from collections.abc import Iterator
from xml.etree import ElementTree as ET

from ..contracts import ChartSpec
from .workbook import REL_ID, Package, Relationship, Workbook

_CHART_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
_TEXT_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def extract_charts(package: Package, workbook: Workbook) -> list[ChartSpec]:
    charts = []
    for sheet in workbook.sheets:
        for chart_index, part in enumerate(_chart_parts(package, sheet.relationships), start=1):
            charts.append(_read_chart(package.xml(part), sheet.name, chart_index, part))
    return charts


def _chart_parts(package: Package, relationships: dict[str, Relationship]) -> Iterator[str]:
    """Chart parts in drawing order, including charts nested inside grouped shapes."""
    for relationship in relationships.values():
        if relationship.kind != "drawing":
            continue
        targets = package.relationships(relationship.target)
        for element in package.xml(relationship.target).iter(f"{_CHART_NS}chart"):
            yield targets[element.get(REL_ID, "")].target


def _read_chart(root: ET.Element, sheet: str, chart_index: int, part: str) -> ChartSpec:
    chart = root.find(f"{_CHART_NS}chart")
    plot_area = chart.find(f"{_CHART_NS}plotArea") if chart is not None else None
    groups = [e for e in (plot_area if plot_area is not None else ()) if e.tag.endswith("Chart")]
    kinds = [group.tag.removeprefix(_CHART_NS).removesuffix("Chart") for group in groups]
    series = [_series_formula(e) for group in groups for e in group.iterfind(f"{_CHART_NS}ser")]
    title, title_ref = _title(chart)
    return ChartSpec(
        sheet=sheet,
        chart_index=chart_index,
        chart_type="+".join(dict.fromkeys(kinds)) or "unknown",
        title=title,
        series_count=len(series),
        series_formulas=series,
        title_ref=title_ref,
        part=part,
    )


def _title(chart: ET.Element | None) -> tuple[str | None, str | None]:
    """Displayed title and, when it is linked to a cell, that cell's reference."""
    source = chart.find(f"{_CHART_NS}title/{_CHART_NS}tx") if chart is not None else None
    if source is None:
        return None, None
    reference = source.find(f"{_CHART_NS}strRef")
    if reference is not None:
        cached = [v.text or "" for v in reference.iter(f"{_CHART_NS}v")]
        return "".join(cached) or None, reference.findtext(f"{_CHART_NS}f")
    paragraphs = [
        "".join(run.text or "" for run in paragraph.iter(f"{_TEXT_NS}t"))
        for paragraph in source.iter(f"{_TEXT_NS}p")
    ]
    return " ".join(p for p in paragraphs if p) or None, None


def _series_formula(series: ET.Element) -> str:
    """The series as Excel's formula bar shows it: ``=SERIES(name,x,y,order)``."""

    def source(*tags: str) -> str:
        for tag in tags:
            element = series.find(f"{_CHART_NS}{tag}")
            if element is None:
                continue
            reference = element.find(f".//{_CHART_NS}f")
            if reference is not None:
                return reference.text or ""
            literal = [v.text or "" for v in element.iter(f"{_CHART_NS}v")]
            return f'"{literal[0]}"' if tag == "tx" and literal else f"{{{','.join(literal)}}}"
        return ""

    order = series.find(f"{_CHART_NS}order")
    position = int(order.get("val", "0")) + 1 if order is not None else 1
    return f"=SERIES({source('tx')},{source('xVal', 'cat')},{source('yVal', 'val')},{position})"
