"""Map another watershed group's spreadsheet onto WQX fields, and say what is missing.

This is the first step of onboarding a district: it loads nothing. It returns the rows that map
cleanly, the reasons the others do not, and the sites a person still has to match to registered
stations. A value is never guessed: an unknown parameter, unit or date rejects its row.

Column names follow the Water Quality Portal's long-standing physical/chemical profile
(``ResultMeasure/MeasureUnitCode`` and so on). The bake's ``wqx_export`` writes the shorter names of
the WQX 3.0 profile (``Result_MeasureUnit``); the values are the same.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# One non-detect policy for every source, so this uses the loader's rather than a second copy.
from ..db.loader import _interpret as interpret_result
from ..db.seed import CROSSWALK, PLIA, STATIONS
from ..intake.parsers import cell_date, cell_number, cell_text, read_sheets, read_source

WQX_COLUMNS = (
    "OrganizationIdentifier",
    "MonitoringLocationIdentifier",
    "ActivityStartDate",
    "CharacteristicName",
    # Not optional in practice: total and dissolved phosphorus share one characteristic name.
    "ResultSampleFractionText",
    "ResultMeasureValue",
    "ResultMeasure/MeasureUnitCode",
    "ResultDetectionConditionText",
)

#: How sources write a parameter -> its term in the store's vocabulary (``db.seed.CROSSWALK``).
_PARAMETERS = {
    "tp": "tp_ug_l",
    "total p": "tp_ug_l",
    "total phosphorus": "tp_ug_l",
    "phosphorus total": "tp_ug_l",
    "tdp": "tdp",
    "total dissolved phosphorus": "tdp",
    "nitrate": "no3",
    "no3": "no3",
    "chlorophyll a": "chl",
    "chlorophyll": "chl",
    "chl a": "chl",
    "chla": "chl",
    "chl": "chl",
    "secchi": "secchi_ft",
    "secchi depth": "secchi_ft",
    "secchi disk depth": "secchi_ft",
    "do": "do_mg_l",
    "dissolved oxygen": "do_mg_l",
    "temp": "temp_f",
    "temperature": "temp_f",
    "water temperature": "temp_f",
    "ph": "ph",
    "conductivity": "cond_us_cm",
    "orp": "orp_mv",
} | {term: term for term in CROSSWALK}

_UNITS = {
    "ug/l": "ug/L",
    "ppb": "ug/L",
    "mg/l": "mg/L",
    "ppm": "mg/L",
    "ft": "ft",
    "feet": "ft",
    "m": "m",
    "meters": "m",
    "f": "deg F",
    "deg f": "deg F",
    "c": "deg C",
    "deg c": "deg C",
    "us/cm": "uS/cm",
    "umhos/cm": "uS/cm",
    "mv": "mV",
    "none": "None",
    "su": "None",
    "ph units": "None",
    "standard units": "None",
}

_COLUMNS = {
    "organization": ("organization", "organizationidentifier", "org", "agency"),
    "site": (
        "site",
        "site name",
        "sitename",
        "station",
        "station name",
        "lake",
        "lake name",
        "monitoringlocationidentifier",
        "location",
    ),
    "date": ("sampledate", "sample date", "date", "activitystartdate", "collection date"),
    "parameter": ("parameter", "characteristic", "characteristicname", "analyte"),
    "value": ("value", "result", "result value", "resultmeasurevalue"),
    "unit": ("unit", "units", "resultmeasure/measureunitcode"),
    "detection": ("detection condition", "resultdetectionconditiontext"),
}
_REQUIRED = ("site", "date")
_HEADER_SEARCH_ROWS = 30


@dataclass(frozen=True)
class Preset:
    """What is known about one source. ``provisional`` means no real file has confirmed it."""

    #: A placeholder until EPA assigns the group its WQX organization ID.
    organization: str | None
    basis: str
    provisional: bool = False
    #: The source states no units, but its documentation does: the store's own units apply.
    uses_store_units: bool = False
    #: Extra column names, by field, tried before the common ones.
    columns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Site name -> registered station identifier.
    stations: dict[str, str] = field(default_factory=dict)


_NEEDS_SAMPLE = (
    "No sample file has been received; confirm the columns against the first real export"
)

PRESETS: dict[str, Preset] = {
    "plia": Preset(
        organization=PLIA,
        basis="data/source/platte-lake-samples-1990-2026.csv and its README",
        uses_store_units=True,
        stations={
            alias.casefold(): station.identifier
            for station in STATIONS
            for alias in station.aliases
        }
        | {"platte lake (big platte)": "PLIA-LAKE"},
    ),
    "lcw": Preset(
        organization="LCW",
        basis="data/source/leelanau-conservancy-samples-1990-present.csv and its README",
        uses_store_units=True,
    ),
    "micorps_clmp": Preset(
        organization="MICORPS-CLMP",
        basis=_NEEDS_SAMPLE,
        provisional=True,
        columns={"site": ("lake name", "waterbody", "waterbody name")},
    ),
    "twc": Preset(organization="TWC", basis=_NEEDS_SAMPLE, provisional=True),
    "generic_csv": Preset(organization=None, basis="Column names are matched by meaning"),
}


@dataclass(frozen=True)
class CrosswalkResult:
    rows: list[dict[str, str]]
    report: dict[str, Any]

    def csv_text(self, limit: int | None = None) -> str:
        """The mapped rows as CSV; pass ``limit`` for a short preview."""
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, WQX_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(self.rows[:limit])
        return buffer.getvalue()


def crosswalk_to_wqx(
    source: Path | str | bytes,
    preset: str,
    *,
    filename: str | None = None,
    organization: str | None = None,
    columns: dict[str, str] | None = None,
) -> CrosswalkResult:
    """Map a CSV or Excel file to WQX rows.

    Accepts one row per result (parameter and value columns), or one column per parameter with the
    unit in the header, such as ``Total Phosphorus (ug/L)``. ``columns`` names a source column for a
    field (``{"site": "Lake"}``) when the preset does not recognize it. ``organization`` replaces the
    preset's organization ID and is required for ``generic_csv``.
    """
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset {preset!r}; choose one of {', '.join(PRESETS)}")
    settings = PRESETS[preset]
    overrides = columns or {}
    if unknown := overrides.keys() - _COLUMNS.keys():
        raise ValueError(f"Unknown fields in columns: {', '.join(sorted(unknown))}")
    content, name = read_source(source, filename)
    sheet, header_index, header, table = _find_table(read_sheets(content), settings, overrides)

    mapping, parameters = _map_columns(header, settings, overrides)
    missing = [name for name in _REQUIRED if name not in mapping]
    is_long = {"parameter", "value"} <= mapping.keys()
    if not is_long and not parameters:
        missing += [name for name in ("parameter", "value") if name not in mapping]
    if "organization" not in mapping and not (organization or settings.organization):
        missing.append("organization")
    used = {*mapping.values(), *(() if is_long else parameters)}
    report: dict[str, Any] = {
        "source": name,
        "sheet": sheet,
        "preset": preset,
        "preset_basis": settings.basis,
        "provisional_preset": settings.provisional,
        "layout": "one row per result" if is_long else "one column per parameter",
        "columns_used": {name: header[position] for name, position in mapping.items()}
        | (
            {}
            if is_long
            else {term: header[position] for position, (term, _) in parameters.items()}
        ),
        "columns_ignored": [
            text for position, text in enumerate(header) if text and position not in used
        ],
        "columns_missing": missing,
        "rows_read": 0,
        "results_mapped": 0,
        "results_rejected": 0,
        "errors": [],
        "sites": [],
        "ready": False,
    }
    if missing:
        return CrosswalkResult([], report)

    rows: list[dict[str, str]] = []
    errors = report["errors"]
    sites: dict[str, dict[str, Any]] = {}
    for number, row in enumerate(table, start=header_index + 2):
        cells = {name: _at(row, position) for name, position in mapping.items()}
        if is_long:
            results = [(cells["parameter"], cells["value"], cells.get("unit"))]
        else:
            results = [
                (term, value, unit)
                for position, (term, unit) in parameters.items()
                if (value := _at(row, position)) is not None
            ]
        if not any(cell_text(value) for value in row):
            continue
        report["rows_read"] += 1
        for parameter, value, unit in results:
            mapped, reason = _map_result(cells, parameter, value, unit, settings)
            if reason:
                errors.append({"row": number, "reason": reason})
                continue
            site_name = cell_text(cells["site"]) or ""
            org = cell_text(cells.get("organization")) or organization or settings.organization
            site = sites.setdefault(
                site_name.casefold(), _site(site_name, str(org), settings.stations)
            )
            site["results"] += 1
            rows.append(
                {
                    "OrganizationIdentifier": str(org),
                    "MonitoringLocationIdentifier": site["identifier"],
                    **mapped,
                }
            )
    identifiers = [site["identifier"] for site in sites.values()]
    clashes = sorted({i for i in identifiers if identifiers.count(i) > 1})
    if clashes:
        errors += [{"row": None, "reason": f"two site names both become {i}"} for i in clashes]
    report |= {
        "results_mapped": len(rows),
        "results_rejected": sum(error["row"] is not None for error in errors),
        "sites": list(sites.values()),
        # A provisional preset or an unmatched site needs a person before anything is loaded.
        "ready": bool(rows)
        and not errors
        and not settings.provisional
        and all(site["registered"] for site in sites.values()),
    }
    return CrosswalkResult(rows, report)


# --- Finding the table ---------------------------------------------------------------------------


def _find_table(
    sheets: list[tuple[str, list[list[Any]]]], settings: Preset, overrides: dict[str, str]
) -> tuple[str, int, list[str], list[list[Any]]]:
    """The sheet and header row that match the most fields; titles above the header are skipped."""
    best: tuple[int, str, int, list[str], list[list[Any]]] | None = None
    for sheet, rows in sheets:
        for index, row in enumerate(rows[:_HEADER_SEARCH_ROWS]):
            header = [cell_text(value) or "" for value in row]
            mapping, parameters = _map_columns(header, settings, overrides)
            score = len(mapping) + len(parameters)
            if score and (best is None or score > best[0]):
                best = (score, sheet, index, header, rows[index + 1 :])
    if best is None:
        first_sheet, rows = sheets[0] if sheets else ("", [])
        header = [cell_text(value) or "" for value in rows[0]] if rows else []
        return first_sheet, 0, header, rows[1:]
    return best[1:]


def _map_columns(
    header: Sequence[str], settings: Preset, overrides: dict[str, str]
) -> tuple[dict[str, int], dict[int, tuple[str, str | None]]]:
    """Field -> column, and column -> (parameter term, unit) for one-column-per-parameter files."""
    names = [" ".join(text.split()).casefold() for text in header]
    mapping: dict[str, int] = {}
    for field_name, common in _COLUMNS.items():
        wanted = (
            (overrides[field_name].strip().casefold(),)
            if field_name in overrides
            else (*settings.columns.get(field_name, ()), *common)
        )
        position = next((names.index(name) for name in wanted if name in names), None)
        if position is not None and position not in mapping.values():
            mapping[field_name] = position
    parameters = {}
    for position, text in enumerate(header):
        if position in mapping.values():
            continue
        label, _, unit = text.partition("(")
        if term := _PARAMETERS.get(_words(label)):
            parameters[position] = (term, unit.rstrip(") ") or None)
    return mapping, parameters


def _at(row: Sequence[Any], position: int) -> Any:
    value = row[position] if position < len(row) else None
    return None if cell_text(value) is None else value


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9/_]+", " ", text.casefold()).split())


# --- Mapping one result --------------------------------------------------------------------------


def _map_result(
    cells: dict[str, Any], parameter: Any, value: Any, unit: Any, settings: Preset
) -> tuple[dict[str, str], str | None]:
    """The WQX fields of one result, or the reason it cannot be mapped."""
    if cell_text(cells["site"]) is None:
        return {}, "no site"
    day = cell_date(cells["date"])
    if day is None:
        return {}, f"unreadable date {cell_text(cells['date'])!r}"
    if day.date() > date.today():
        return {}, f"the date {day.date()} is in the future"
    term = _PARAMETERS.get(_words(cell_text(parameter) or ""))
    if term is None:
        return {}, f"unknown parameter {cell_text(parameter)!r}"
    target = CROSSWALK[term]
    name, fraction = target.characteristic

    text = cell_text(value)
    number, condition = interpret_result(cell_number(value), text)
    if stated := cell_text(cells.get("detection")):
        number, condition = interpret_result(None, stated)
        if condition is None:
            return {}, f"unknown detection condition {stated!r}"
    if number is None and condition is None:
        return {}, f"{name} has no value" if text is None else f"{name} is the text {text!r}"

    unit_text = cell_text(unit)
    if unit_text is not None:
        # Drop only the degree sign and unify the micro sign; "ug/L" and "mg/L" must stay apart.
        code = _UNITS.get(_words(unit_text.replace("µ", "u").replace("μ", "u")))
        if code is None:
            return {}, f"unknown unit {unit_text!r}"
    elif settings.uses_store_units or name == "pH":
        code = target.unit
    else:
        return {}, f"{name} has no unit"
    return {
        "ActivityStartDate": day.date().isoformat(),
        "CharacteristicName": name,
        "ResultSampleFractionText": fraction or "",
        "ResultMeasureValue": "" if number is None else repr(number),
        "ResultMeasure/MeasureUnitCode": "" if number is None else code,
        "ResultDetectionConditionText": condition or "",
    }, None


def _site(name: str, organization: str, stations: dict[str, str]) -> dict[str, Any]:
    known = stations.get(name.casefold())
    slug = re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-")
    return {
        "name": name,
        "identifier": known or f"{organization}-{slug}",
        # An unregistered identifier is only a proposal until someone matches it to a station.
        "registered": known is not None,
        "results": 0,
    }
