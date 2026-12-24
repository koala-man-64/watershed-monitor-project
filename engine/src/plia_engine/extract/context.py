"""Supporting facts the contract carries as summaries or free-form ``metadata``, not as records."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..contracts import ChartSpec, SheetSummary
from .sheets import LAKE_PROBE_MAX_ROW
from .workbook import Sheet, Workbook, split_ref

LAKE_PROBE_MAX_COL = 30


def summarize_sheets(
    workbook: Workbook,
    charts: list[ChartSpec],
    bloat: dict[str, Any],
    invalid_days: list[dict[str, Any]],
) -> list[SheetSummary]:
    chart_counts = Counter(chart.sheet for chart in charts)
    notes = {
        "Lake Probe": [
            f"{bloat['orphan_cells']} of {bloat['total_cells']} populated cells lie outside "
            f"r<={LAKE_PROBE_MAX_ROW}, c<={LAKE_PROBE_MAX_COL}"
        ],
        "Flow & Rain Data": [
            f"{day['cell']}={day['value']:g}: day {day['day_of_year']} does not exist in "
            f"{day['year']}, but the annual flow statistics include it"
            for day in invalid_days
        ],
        "Annual Averages": ["Loads are in pounds; total_load_kg is converted from total_load_lb"],
        "Watershed Mass Bal": ["The annual table AE10:AH23 has no unit label"],
    }
    return [
        SheetSummary(
            name=sheet.name,
            index=sheet.index,
            max_row=sheet.max_row,
            max_col=sheet.max_col,
            non_empty_cells=len(sheet.cells),
            formula_cells=sum(cell.formula is not None for cell in sheet.cells.values()),
            error_cells=dict(Counter(code for _, code in sheet.errors())),
            chart_count=chart_counts[sheet.name],
            control_count=sheet.control_count,
            notes=notes.get(sheet.name, []),
            code_name=sheet.code_name,
            cell_elements=sheet.cell_elements,
            xml_bytes=sheet.xml_bytes,
        )
        for sheet in workbook.sheets
    ]


def lake_probe_bloat(workbook: Workbook) -> dict[str, Any]:
    """Populated cells inside and outside the real data area of the Lake Probe sheet."""
    sheet, menu = workbook.sheet("Lake Probe"), workbook.sheet("Main Menu")

    def in_bounds(ref: str) -> bool:
        row, col = split_ref(ref)
        return row <= LAKE_PROBE_MAX_ROW and col <= LAKE_PROBE_MAX_COL

    bounded = sum(map(in_bounds, sheet.cells))
    # The Main Menu's temperature thresholds are computed outside the bounds, so whatever strips
    # the orphans has to spare the cells listed here.
    referenced = []
    for menu_ref, cell in menu.cells.items():
        for col, row in re.findall(r"'Lake Probe'!\$?([A-Z]+)\$?(\d+)", cell.formula or ""):
            ref = f"{col}{row}"
            if not in_bounds(ref):
                referenced.append(
                    {
                        "cell": ref,
                        "value": sheet.number(ref),
                        "formula": sheet.formula(ref),
                        "referenced_by": menu.source(menu_ref),
                    }
                )
    return {
        "max_bounded_row": LAKE_PROBE_MAX_ROW,
        "max_bounded_col": LAKE_PROBE_MAX_COL,
        "total_cells": len(sheet.cells),
        "bounded_cells": bounded,
        "orphan_cells": len(sheet.cells) - bounded,
        "styled_empty_cells": sheet.cell_elements - len(sheet.cells),
        "xml_bytes": sheet.xml_bytes,
        "referenced_orphan_cells": referenced,
    }


def lake_chemistry_summary(sheet: Sheet) -> dict[str, dict[str, Any]]:
    """Weights, chart averages and the threshold statistics the Main Menu warnings point at."""
    refs = ["C36", "D36", "E36", "BM1", "BS1", "BX3"]
    refs += [f"{col}{r}" for col in "FO" for r in range(6001, 6005)]
    return {ref: sheet.describe(ref) for ref in refs}


def flow_rain_tp_comparison(sheet: Sheet) -> dict[str, Any]:
    sheet.require({"M9": "Year", "O9": "Events", "I3": "Flow & Rain Year", "I4": "TP Site"})
    broken = [ref for ref, code in sheet.errors() if code == "#REF!"]
    pasted = [day for r in range(1, sheet.max_row + 1) if (day := sheet.date(f"BNH{r}"))]
    return {
        "vba_code_name": sheet.code_name,
        "selected_year": sheet.year("J3"),
        "selected_site": sheet.text("J4"),
        "ref_error_count": len(broken),
        "ref_error_range": f"{broken[0]}:{broken[-1]}" if broken else None,
        # A raw USGS download still parked in the sheet and never refreshed.
        "frozen_usgs_paste": {
            "column": "BNH",
            "rows": len(pasted),
            "first_date": min(pasted).isoformat() if pasted else None,
            "last_date": max(pasted).isoformat() if pasted else None,
        },
        "event_summary": [
            {
                "year": sheet.year(f"M{r}"),
                "sensitivity_pct": sheet.number(f"N{r}"),
                "events": sheet.number(f"O{r}"),
                "event_flow_cfs": sheet.number(f"P{r}"),
                "base_flow_cfs": sheet.number(f"Q{r}"),
                "average_flow_cfs": sheet.number(f"R{r}"),
            }
            for r in range(10, 51)
            if sheet.number(f"O{r}") is not None
        ],
    }


# Flow (cfs), base TP and load (lb) are stacked in three rows per box of the flow diagram.
_MASS_BALANCE_BOXES = {
    "North Branch": ("I", 21),
    "Collison": ("M", 21),
    "M22": ("B", 27),
    "USGS": ("K", 27),
    "Pioneer": ("P", 27),
    "Vet's": ("T", 27),
    "Stone": ("Z", 27),
    "Carter": ("Q", 32),
    "Hatchery": ("U", 32),
    "BC Intake": ("W", 32),
    "Brundage Old Res": ("Y", 37),
}


def mass_balance_snapshot(sheet: Sheet) -> dict[str, Any]:
    """The flow diagram for the single year currently selected on the sheet."""
    sheet.require({"M6": "Year", "E29": "Total Load Input", "J23": "Load Lbs"})
    return {
        "year": sheet.year("N6"),
        "totals": {
            sheet.label(f"E{r}"): sheet.number(f"F{r}")
            for r in range(22, 34)
            if sheet.label(f"E{r}")
        },
        "sites": {
            site: {
                "flow_cfs": sheet.number(f"{col}{r}"),
                "base_tp_ug_l": sheet.number(f"{col}{r + 1}"),
                "load_lb": sheet.number(f"{col}{r + 2}"),
            }
            for site, (col, r) in _MASS_BALANCE_BOXES.items()
        },
    }


def extract_import_data(sheet: Sheet) -> dict[str, Any]:
    sheet.require(
        {"I16": "Stream Sites", "O16": "Stream Sites", "BD1": "Count", "BE1": "Insert Row"}
    )

    def pointers(rows: range) -> list[dict[str, Any]]:
        return [
            {
                "name": sheet.label(f"BC{r}"),
                "count": sheet.number(f"BD{r}"),
                "insert_row": sheet.number(f"BE{r}"),
                "insert_col": sheet.number(f"BF{r}"),
                "last_date": last.isoformat() if (last := sheet.date(f"BG{r}")) else None,
            }
            for r in rows
            if sheet.label(f"BC{r}")
        ]

    def table(name_col: str, value_col: str, rows: range) -> dict[str, float | None]:
        return {
            sheet.label(f"{name_col}{r}"): sheet.number(f"{value_col}{r}")
            for r in rows
            if sheet.label(f"{name_col}{r}")
        }

    sample_date = sheet.date("P14")
    sites = [(sheet.label(f"I{r}"), sheet.label(f"O{r}")) for r in range(17, 32)]
    return {
        "sample_date": sample_date.isoformat() if sample_date else None,
        # Column O carries the display name once an entry slot is assigned a real site.
        "site_aliases": {slot: name for slot, name in sites if name and name != slot},
        "row_pointers": {
            "lake": pointers(range(2, 7)),
            "stream_tp": pointers(range(11, 26)),
            "stream_probe": pointers(range(30, 45)),
        },
        "model_my_watershed": [
            {
                "reach": sheet.label(f"R{top}"),
                "area_km2_by_cover": table("R", "S", range(top + 2, top + 18)),
                "tp_kg_per_year_by_source": table("U", "V", range(top + 2, top + 17)),
            }
            for top in (10, 30)
        ],
    }


def extract_miscellaneous(sheet: Sheet) -> dict[str, Any]:
    sheet.require(
        {"H11": "Site", "I11": "Latitude", "P28": "Intercept", "V29": "Rain", "W29": "TP"}
    )
    return {
        "residence_time": {
            "outflow_cfs": sheet.number("C12"),
            "volume_ft3": sheet.number("C13"),
            "days": sheet.number("D12"),
            "years": sheet.number("D13"),
        },
        "carlson_trophic_index": {"average": sheet.number("D19"), "class": sheet.text("D20")},
        # Transcribed as typed: the sheet mixes decimal degrees and degree-minute strings.
        "site_coordinates": [
            {
                "site": sheet.label(f"H{r}"),
                "latitude_raw": sheet.text(f"I{r}"),
                "longitude_raw": sheet.text(f"J{r}"),
                "source_ref": sheet.source(f"I{r}:J{r}"),
            }
            for r in range(12, 34)
            if sheet.label(f"H{r}")
        ],
        "direct_load_vs_flow": {
            "intercept": sheet.number("Q28"),
            "slope": sheet.number("Q29"),
            "points": [
                {"usgs_cfs": x, "direct_load": sheet.number(f"Q{r}")}
                for r in range(32, 53)
                if (x := sheet.number(f"P{r}")) is not None
            ],
        },
        "annual_tp_attainment": [
            {
                "year": year,
                "lake_tp": sheet.number(f"AD{r}"),
                "pct_attainment": sheet.number(f"AE{r}"),
            }
            for r in range(12, 61)
            if (year := sheet.year(f"AC{r}")) is not None
        ],
        "rain_tp": {
            "average": sheet.number("W28"),
            "samples": [
                {"sample_date": day.isoformat(), "tp_ug_l": sheet.number(f"W{r}")}
                for r in range(30, 211)
                if (day := sheet.date(f"V{r}"))
            ],
        },
    }
