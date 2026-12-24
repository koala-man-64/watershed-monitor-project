"""Per-worksheet extractors: PLIA workbook cells -> the shared contract's record types.

Ground rules, so that remediation can find and log every defect itself:

* Values are transcribed, never corrected. A cell is a date only if its number format says so, so an
  unformatted date serial yields ``sample_date=None`` and a date-formatted measurement yields a null
  measurement; the raw serial is kept beside it and the record is flagged.
* Row limits are the ranges the workbook's own COUNT/AVERAGE formulas use.
* Detail the contract has no field for travels as an extra attribute on the record.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import fsum, isclose
from typing import Any

from ..contracts import (
    AnnualAverageRecord,
    ChartSpec,
    FlowRainRecord,
    LakeChemistryRecord,
    LakeProbeRecord,
    LakeTpModelRecord,
    MassBalanceRecord,
    ReferenceConstants,
    StreamChemistryRecord,
    StreamProbeRecord,
    TribRegressionRecord,
    WarningEntry,
    WetWeatherRecord,
)
from .workbook import (
    Sheet,
    Workbook,
    WorkbookLayoutError,
    column_range,
    shift_column,
    split_ref,
)

KG_PER_LB = 0.45359237
LAKE_PROBE_MAX_ROW = 5000
STREAM_SITE_BLOCKS = 15
TRIB_REGRESSION_BLOCKS = 14


@dataclass
class Audit:
    """Half-filled measurement rows, reported in ``metadata`` rather than dropped silently."""

    blank_measurements: list[dict[str, Any]] = field(default_factory=list)  # dated, no value
    undated_measurements: list[dict[str, Any]] = field(default_factory=list)  # value, no date


def _comments(sheet: Sheet, *refs: str) -> dict[str, dict[str, str]]:
    """Extra ``comments`` attribute for a record whose cells carry analyst notes."""
    found = {ref: sheet.comments[ref] for ref in refs if ref in sheet.comments}
    return {"comments": found} if found else {}


# --- Main Menu ---------------------------------------------------------------------------------

_LAKE_WARNINGS = {
    "Lake TP": "vol_wt_tp",
    "Secchi (ft)": "secchi_ft",
    "Sur Temp (F)": "sur_temp_f",
    "Bot Temp (F)": "bot_temp_f",
    "Bot Oxygen": "bot_do_mg_l",
}


def extract_warnings(sheet: Sheet) -> list[WarningEntry]:
    sheet.require(
        {"V8": "Site", "W8": "Last Value", "X8": "Last Date", "Y8": "Yellow", "Z8": "Red"}
    )
    rows = [r for r in range(9, 22) if sheet.label(f"V{r}")]
    latest = max((d for r in rows if (d := sheet.date(f"X{r}"))), default=None)
    warnings = []
    for r in rows:
        label = sheet.label(f"V{r}")
        is_lake = label in _LAKE_WARNINGS
        value, last_date = sheet.number(f"W{r}"), sheet.date(f"X{r}")
        yellow, red = sheet.number(f"Y{r}"), sheet.number(f"Z{r}")
        stale = last_date is not None and last_date < latest
        warnings.append(
            WarningEntry(
                site="Platte Lake" if is_lake else label.removesuffix(" TP"),
                parameter=_LAKE_WARNINGS[label] if is_lake else "tp",
                last_value=value,
                last_date=last_date,
                yellow_threshold=yellow,
                red_threshold=red,
                status="stale" if stale else _threshold_status(value, yellow, red),
                source_ref=sheet.source(f"W{r}"),
                label=label,
                yellow_formula=sheet.formula(f"Y{r}"),
                red_formula=sheet.formula(f"Z{r}"),
            )
        )
    return warnings


def _threshold_status(value: float | None, yellow: float | None, red: float | None) -> str:
    if value is None or yellow is None or red is None:
        return "unknown"
    if red < yellow:  # Secchi depth and bottom oxygen: lower is worse
        value, yellow, red = -value, -yellow, -red
    return "red" if value > red else "yellow" if value > yellow else "normal"


# --- Lake Chemistry ----------------------------------------------------------------------------

# parameter, date column, value column, depth-label column (None: the value column's own header)
_LAKE_CHEMISTRY_SERIES = (
    ("vol_wt_tp", "B", "F", None),
    ("sur_tp", "B", "C", None),
    ("mid_tp", "B", "D", None),
    ("bot_tp", "B", "E", None),
    ("no3", "G", "I", "H"),
    ("chl", "J", "L", "K"),
    ("secchi_ft", "M", "O", "N"),
    ("tdp", "P", "R", "Q"),
)


def extract_lake_chemistry(sheet: Sheet, audit: Audit) -> list[LakeChemistryRecord]:
    sheet.require(
        {
            "C38": "Sur",
            "D38": "Mid (7.5-60)",
            "E38": "Bot (75-90)",
            "F38": "Vol Wt TP",
            "I38": "NO3",
            "L38": "Chl",
            "O38": "Secchi (ft)",
            "R38": "TDP",
        }
    )
    records = []
    for parameter, date_col, value_col, depth_col in _LAKE_CHEMISTRY_SERIES:
        for r in range(39, 6001):
            date_ref, value_ref = f"{date_col}{r}", f"{value_col}{r}"
            raw_date, raw_value = sheet.text(date_ref), sheet.text(value_ref)
            if raw_date is None and raw_value is None:
                continue
            sample_date = sheet.date(date_ref)
            if sample_date is None or raw_value is None:
                missing = audit.undated_measurements if raw_value else audit.blank_measurements
                missing.append(
                    {
                        "sheet": sheet.name,
                        "cell": value_ref,
                        "series": parameter,
                        "raw_date": raw_date,
                        "raw_value": raw_value,
                    }
                )
                continue
            comments = _comments(sheet, date_ref, value_ref)
            records.append(
                LakeChemistryRecord(
                    sample_date=sample_date,
                    parameter=parameter,
                    depth_label=sheet.label(f"{depth_col}{r}" if depth_col else f"{value_col}38"),
                    value=sheet.number(value_ref),
                    raw_value=raw_value,
                    row_num=r,
                    source_ref=sheet.source(value_ref),
                    flags=["cell_comment"] if comments else [],
                    **comments,
                )
            )
    return records


# --- Lake Probe --------------------------------------------------------------------------------


def extract_lake_probe(sheet: Sheet) -> list[LakeProbeRecord]:
    sheet.require(
        {
            "C38": "Depth",
            "D38": "Temp",
            "E38": "DO",
            "F38": "ORP",
            "G38": "Conductivity",
            "H38": "pH",
        }
    )
    records = []
    for r in range(39, LAKE_PROBE_MAX_ROW + 1):
        sample_date = sheet.date(f"B{r}")
        if sample_date is None:  # below the data, the depth column is pre-filled as a template
            continue
        records.append(
            LakeProbeRecord(
                sample_date=sample_date,
                depth_ft=sheet.number(f"C{r}"),
                temp_f=sheet.number(f"D{r}"),
                do_mg_l=sheet.number(f"E{r}"),
                orp_mv=sheet.number(f"F{r}"),
                cond_us_cm=sheet.number(f"G{r}"),
                ph=sheet.number(f"H{r}"),
                row_num=r,
                source_ref=sheet.source(f"B{r}:H{r}"),
            )
        )
    return records


# --- Stream Chemistry and Stream Probe ---------------------------------------------------------


def extract_stream_chemistry(
    sheet: Sheet, wet_weather: list[WetWeatherRecord], audit: Audit
) -> list[StreamChemistryRecord]:
    sheet.require({"C39": "Stone", "F39": "Vet's", "R39": "USGS", "X39": "Dead"})
    # The sheet has no storm marker. The only evidence is a sample repeated verbatim in the Wet
    # Weather TP group that its site belongs to.
    storms = {
        (site, record.sample_date, record.tp_ug_l)
        for record in wet_weather
        for site in record.site_candidates
    }
    records = []
    for block in range(STREAM_SITE_BLOCKS):
        date_col, value_col = shift_column("B", 3 * block), shift_column("C", 3 * block)
        site = sheet.label(f"{value_col}39")
        for r in range(40, 4001):
            date_ref, value_ref = f"{date_col}{r}", f"{value_col}{r}"
            raw_date, raw_value = sheet.text(date_ref), sheet.text(value_ref)
            if raw_date is None and raw_value is None:
                continue
            sample_date, value = sheet.date(date_ref), sheet.number(value_ref)
            comments = _comments(sheet, date_ref, value_ref)
            is_storm = value is not None and (site, sample_date, value) in storms
            flags = ["cell_comment"] if comments else []
            if sample_date is None:
                is_serial = sheet.number(date_ref) is not None
                flags.append("unformatted_date_serial" if is_serial else "missing_date")
            if is_storm:
                flags.append("listed_in_wet_weather_tp")
            if raw_value is None:
                audit.blank_measurements.append(
                    {
                        "sheet": sheet.name,
                        "cell": value_ref,
                        "series": site,
                        "raw_date": raw_date,
                        "raw_value": None,
                    }
                )
            records.append(
                StreamChemistryRecord(
                    site=site,
                    sample_date=sample_date,
                    raw_date=raw_date,
                    tp_ug_l=value,
                    raw_value=raw_value,
                    row_num=r,
                    source_ref=sheet.source(value_ref),
                    is_storm=is_storm,
                    flags=flags,
                    **comments,
                )
            )
    return records


_STREAM_PROBE_MEASURES = (
    ("do_mg_l", "DO"),
    ("temp_f", "Temp"),
    ("ph", "pH"),
    ("cond_us_cm", "Cond"),
)


def extract_stream_probe(sheet: Sheet) -> list[StreamProbeRecord]:
    sheet.require({"C37": "Stone", "I37": "Vet's", "AG37": "USGS", "BK37": "Reynolds"})
    records = []
    for block in range(STREAM_SITE_BLOCKS):
        date_col, *value_cols = (shift_column("B", 6 * block + offset) for offset in range(5))
        measures = list(zip(value_cols, _STREAM_PROBE_MEASURES, strict=True))
        sheet.require(
            {f"{date_col}38": "Date"} | {f"{col}38": header for col, (_, header) in measures}
        )
        site = sheet.label(f"{value_cols[0]}37")
        for r in range(39, sheet.max_row + 1):
            date_ref = f"{date_col}{r}"
            refs = [f"{col}{r}" for col in value_cols]
            if all(sheet.text(ref) is None for ref in (date_ref, *refs)):
                continue
            comments = _comments(sheet, date_ref, *refs)
            flags = ["cell_comment"] if comments else []
            sample_date = sheet.date(date_ref)
            if sample_date is None:
                flags.append("missing_date")
            values: dict[str, Any] = {}
            for col, (name, _) in measures:
                ref = f"{col}{r}"
                if sheet.is_date_formatted(ref):
                    # Excel shows this measurement as a date. Report what is displayed, keep the
                    # number it hides, and leave the repair to remediation.
                    values |= {name: None, f"{name}_date_serial": sheet.number(ref)}
                    flags.append(f"{name}_date_formatted")
                else:
                    values[name] = sheet.number(ref)
            do_as_date = sheet.datetime(refs[0])
            records.append(
                StreamProbeRecord(
                    site=site,
                    sample_date=sample_date,
                    raw_do=do_as_date.isoformat() if do_as_date else sheet.text(refs[0]),
                    row_num=r,
                    source_ref=sheet.source(f"{date_ref}:{refs[-1]}"),
                    flags=flags,
                    **values,
                    **comments,
                )
            )
    return records


# --- Flow & Rain Data --------------------------------------------------------------------------


def extract_flow_rain(sheet: Sheet) -> tuple[list[FlowRainRecord], list[dict[str, Any]]]:
    """Unpivot the two day-of-year x year matrices into one record per calendar day.

    The rain matrix is already the mean of the Beulah, Frankfort and Traverse City gauges, and the
    per-gauge entry grids beside it are empty, so only ``rain_avg_in`` can be populated.
    """
    sheet.require({"W11": "Rain", "W12": "DOY", "S12": "Date", "W381": "Flow", "W382": "DOY"})
    rain, invalid_rain = _day_of_year_matrix(sheet, header_row=12)
    flow, invalid_flow = _day_of_year_matrix(sheet, header_row=382)
    # Approval code (P provisional, e estimated) of the most recent USGS download.
    status = {day: sheet.text(f"U{r}") for r in range(13, 379) if (day := sheet.date(f"S{r}"))}
    records = []
    for day in sorted(rain.keys() | flow.keys()):
        flow_ref, rain_ref = flow.get(day), rain.get(day)
        ref = flow_ref or rain_ref
        records.append(
            FlowRainRecord(
                record_date=day,
                usgs_flow_cfs=sheet.number(flow_ref) if flow_ref else None,
                rain_avg_in=sheet.number(rain_ref) if rain_ref else None,
                row_num=split_ref(ref)[0],
                source_ref=sheet.source(ref),
                rain_source_ref=sheet.source(rain_ref) if rain_ref else None,
                usgs_status=status.get(day),
            )
        )
    return records, invalid_rain + invalid_flow


def _day_of_year_matrix(
    sheet: Sheet, *, header_row: int
) -> tuple[dict[date, str], list[dict[str, Any]]]:
    """Cell reference per calendar day, plus populated cells whose day does not exist that year."""
    cells, invalid = {}, []
    for col in column_range("Y", "DE"):
        year = sheet.year(f"{col}{header_row}")
        if year is None:
            continue
        for day_of_year in range(1, 367):
            ref = f"{col}{header_row + day_of_year}"
            value = sheet.number(ref)
            if value is None:
                continue
            day = date(year, 1, 1) + timedelta(days=day_of_year - 1)
            if day.year == year:
                cells[day] = ref
            else:
                invalid.append(
                    {"cell": ref, "year": year, "day_of_year": day_of_year, "value": value}
                )
    return cells, invalid


# --- Wet Weather TP ----------------------------------------------------------------------------


def extract_wet_weather(sheet: Sheet) -> list[WetWeatherRecord]:
    """High-flow samples. Each column pools several sites and does not say which one a row is from.

    ``site`` is therefore the pooled group, spelled out, with the members in ``site_candidates``.
    ``flow_cfs`` is the USGS daily mean from this sheet's own 2003-2007 tables, where one exists.
    """
    sheet.require({"C40": "Stone TP", "G40": "Brundage TP", "K40": "USGS TP", "O40": "Flow (cfs)"})
    daily_flow = {}
    for date_col, flow_col in (("N", "O"), ("R", "S"), ("V", "W"), ("Z", "AA"), ("AD", "AE")):
        for r in range(41, 407):
            day = sheet.date(f"{date_col}{r}")
            if day is not None:
                daily_flow[day] = sheet.number(f"{flow_col}{r}")
    records = []
    for date_col, value_col, hour_col in (("B", "C", "D"), ("F", "G", "H"), ("J", "K", "L")):
        labels = [sheet.label(f"{value_col}{r}").removesuffix(" TP") for r in (40, 39, 38)]
        candidates = [site for label in labels for site in label.split(" & ") if site]
        for r in range(41, sheet.max_row + 1):
            sample_date = sheet.date(f"{date_col}{r}")
            if sample_date is None:
                continue
            value_ref = f"{value_col}{r}"
            records.append(
                WetWeatherRecord(
                    site=" / ".join(candidates),
                    sample_date=sample_date,
                    tp_ug_l=sheet.number(value_ref),
                    flow_cfs=daily_flow.get(sample_date),
                    row_num=r,
                    source_ref=sheet.source(value_ref),
                    site_candidates=candidates,
                    elapsed_hours=sheet.number(f"{hour_col}{r}"),
                    raw_value=sheet.text(value_ref),
                    **_comments(sheet, f"{date_col}{r}", value_ref),
                )
            )
    return records


# --- Trib Flow Corr ----------------------------------------------------------------------------


def extract_trib_regressions(sheet: Sheet) -> list[TribRegressionRecord]:
    records = []
    for block in range(TRIB_REGRESSION_BLOCKS):
        date_col, x_col, y_col = (shift_column("B", 4 * block + offset) for offset in range(3))
        sheet.require(
            {f"{x_col}41": "Intercept", f"{x_col}42": "Slope", f"{x_col}43": "Regression"}
        )
        points = []
        for r in range(45, 95):
            x, y = sheet.number(f"{x_col}{r}"), sheet.number(f"{y_col}{r}")
            if x is None or y is None:
                continue
            day = sheet.date(f"{date_col}{r}")
            points.append(
                {
                    "sample_date": day.isoformat() if day else None,
                    "usgs_cfs": x,
                    "site_cfs": y,
                }
            )
        intercept, slope = sheet.number(f"{y_col}41"), sheet.number(f"{y_col}42")
        has_line = intercept is not None and bool(slope)
        records.append(
            TribRegressionRecord(
                site=sheet.label(f"{y_col}44").removesuffix(" vs USGS"),
                slope=slope,
                intercept=intercept,
                r_squared=sheet.number(f"{y_col}43"),
                n_points=len(points),
                x_min_cfs=min((p["usgs_cfs"] for p in points), default=None),
                x_zero_intercept_cfs=-intercept / slope if has_line else None,
                formula_errors=_errors_in(sheet, f"{y_col}41", f"{y_col}42", f"{y_col}43"),
                source_ref=sheet.source(f"{y_col}41:{y_col}43"),
                points=points,
            )
        )
    return records


def _errors_in(sheet: Sheet, *refs: str) -> list[str]:
    return [f"{ref}={error}" for ref in refs if (error := sheet.error(ref))]


# --- Annual Averages ---------------------------------------------------------------------------

_ANNUAL_ROWS = range(48, 99)
_ANNUAL_HEADERS = {
    "C47": "Lake TP",
    "D47": "% Attain",
    "E47": "Release",
    "F47": "Loss Rate",
    "G47": "Stone TP",
    "O47": "NB Ind Hill TP",
    "P47": "BC InFlow (mgd)",
    "W47": "Credit Load",
    "X47": "Total Load",
    "Z47": "USGS Flow",
    "AA47": "Rain Inch",
    "AB47": "Rain Load",
    "AE46": "Direct",
    "AJ46": "Carter",
}
_HATCHERY_COLUMNS = {
    "P": "bc_inflow_mgd",
    "Q": "bc_tp_ug_l",
    "R": "bc_load_lb",
    "S": "prsfh_outflow_mgd",
    "T": "prsfh_tp_ug_l",
    "U": "prsfh_load_lb",
    "V": "lost_fish_lb",
    "W": "credit_load_lb",
}


def extract_annual_averages(sheet: Sheet) -> list[AnnualAverageRecord]:
    """One record per year that holds data. Loads are pounds in the workbook.

    The unit is not on this sheet's headers but follows from Watershed Mass Bal, whose "Load Lbs"
    boxes sum to the same annual total, so ``total_load_kg`` is a real conversion. The untouched
    figure is kept in ``total_load_lb``.
    """
    sheet.require(_ANNUAL_HEADERS)
    sites = {col: sheet.label(f"{col}47").removesuffix(" TP") for col in column_range("G", "O")}
    data_columns = [col for col in column_range("C", "AJ") if col != "AC"]  # AC repeats the year
    records = []
    for r in _ANNUAL_ROWS:
        year = sheet.year(f"B{r}")
        if year is None or all(sheet.number(f"{col}{r}") is None for col in data_columns):
            continue
        total_load_lb = sheet.number(f"X{r}")
        records.append(
            AnnualAverageRecord(
                year=year,
                lake_tp=sheet.number(f"C{r}"),
                pct_attainment=sheet.number(f"D{r}"),
                sediment_release=sheet.number(f"E{r}"),
                lake_loss_rate=sheet.number(f"F{r}"),
                stream_tp_by_site={site: sheet.number(f"{col}{r}") for col, site in sites.items()},
                hatchery_metrics={
                    name: sheet.number(f"{col}{r}") for col, name in _HATCHERY_COLUMNS.items()
                },
                usgs_flow_cfs=sheet.number(f"Z{r}"),
                rain_in=sheet.number(f"AA{r}"),
                total_load_kg=None if total_load_lb is None else total_load_lb * KG_PER_LB,
                subbasin_loads={
                    sheet.label(f"{col}46"): sheet.number(f"{col}{r}")
                    for col in column_range("AE", "AJ")
                },
                # A site average that is a formula is not a measurement: it back-fills an
                # unmonitored year with the mean of the monitored ones.
                modeled_fill_fields=[
                    f"stream_tp_by_site.{site}"
                    for col, site in sites.items()
                    if sheet.has_formula(f"{col}{r}")
                ],
                row_num=r,
                source_ref=sheet.source(f"B{r}:AJ{r}"),
                total_load_lb=total_load_lb,
                rain_load_lb=sheet.number(f"AB{r}"),
                load_unit="lb",
                **_comments(sheet, *(f"{col}{r}" for col in data_columns)),
            )
        )
    return records


def annual_summary_cells(sheet: Sheet) -> dict[str, dict[str, Any]]:
    """Min/Max/Avg/SD rows, plus the stray constant in E38, showing which are formulas."""
    sheet.require({"B41": "Min", "B42": "Max", "B43": "Avg", "B44": "SD"})
    cells = {"E38": {"statistic": None, "column": None, **sheet.describe("E38")}}
    for r in range(41, 45):
        for col in column_range("C", "AJ"):
            ref = f"{col}{r}"
            if col != "AC" and ref in sheet.cells:
                cells[ref] = {
                    "statistic": sheet.label(f"B{r}"),
                    "column": f"{sheet.label(f'{col}46')} {sheet.label(f'{col}47')}".strip(),
                    **sheet.describe(ref),
                }
    return cells


# --- Moving Average and Long-Term Trends -------------------------------------------------------


def moving_average_anomalies(sheet: Sheet) -> list[dict[str, Any]]:
    """Measurements that carry a date number format, so Excel displays them as January 1900."""
    sheet.require({"B40": "Date", "D40": "Value", "F38": "count"})
    anomalies = []
    for r in range(41, sheet.max_row + 1):
        for col in (*column_range("G", "R"), *column_range("Y", "AJ")):
            ref = f"{col}{r}"
            if sheet.is_date_formatted(ref):
                shown = sheet.datetime(ref)
                anomalies.append(
                    {
                        "sheet": sheet.name,
                        "cell": ref,
                        "kind": "date_formatted_number",
                        "raw_value": sheet.text(ref),
                        "serial": sheet.number(ref),
                        "displayed_as": shown.isoformat() if shown else None,
                        "number_format": sheet.number_format(ref),
                    }
                )
    return anomalies


def long_term_trend_errors(sheet: Sheet, charts: list[ChartSpec]) -> list[dict[str, Any]]:
    title_cells = {
        chart.title_ref.rpartition("!")[2].replace("$", "")
        for chart in charts
        if chart.sheet == sheet.name and chart.title_ref
    }
    return [
        {
            "cell": ref,
            "error": code,
            "formula": sheet.formula(ref),
            "is_chart_title": ref in title_cells,
        }
        for ref, code in sheet.errors()
    ]


# --- Watershed Mass Bal ------------------------------------------------------------------------


def extract_mass_balance(sheet: Sheet) -> list[MassBalanceRecord]:
    sheet.require(
        {"AE10": "Year", "AF10": "Total TP inputs", "AG10": "NPS inputs", "AH10": "Measured load"}
    )
    return [
        MassBalanceRecord(
            year=year,
            metrics={
                "total_tp_inputs": sheet.number(f"AF{r}"),
                "nps_inputs": sheet.number(f"AG{r}"),
                "measured_load": sheet.number(f"AH{r}"),
            },
            source_ref=sheet.source(f"AE{r}:AH{r}"),
        )
        for r in range(11, sheet.max_row + 1)
        if (year := sheet.year(f"AE{r}")) is not None
    ]


# --- Lake TP Model -----------------------------------------------------------------------------

_MODEL_ROWS = range(47, 110)  # 2008-2070: full model
_DISPERSION_ROWS = range(317, 448)  # 1940-2070: septic plume only


def extract_lake_tp_model(sheet: Sheet, annual: Sheet) -> list[LakeTpModelRecord]:
    """One record per year 1940-2070. Before 2008 only the septic plume is modelled. Loads are lb."""
    sheet.require(
        {
            "B46": "Year",
            "C45": "Septic",
            "E46": "Sed + Hatch",
            "O45": "Avg",
            "O46": "Model",
            "Q45": "Error",
            "T45": "Measured",
            "L316": "Year",
            "O316": "Load Lake",
        }
    )
    records = {}
    for r in _DISPERSION_ROWS:
        year = sheet.year(f"L{r}")
        if year is not None:
            records[year] = LakeTpModelRecord(
                year=year,
                septic_load=sheet.number(f"O{r}"),
                row_num=r,
                source_ref=sheet.source(f"L{r}:O{r}"),
                load_unit="lb",
            )

    # The model lumps internal loads into one column whose formula adds these four annual means.
    # Split them back out only while they still add up to what the model used.
    parts = {
        "sediment_load": annual.number("E43"),
        "lost_fish_load": annual.number("V43"),
        "hatchery_load": annual.number("W43"),
        "atmospheric_load": annual.number("AB43"),
    }
    parts_total = fsum(value or 0.0 for value in parts.values())
    for r in _MODEL_ROWS:
        year = sheet.year(f"B{r}")
        if year is None:
            continue
        internal = sheet.number(f"E{r}")
        adds_up = internal is not None and isclose(internal, parts_total, rel_tol=1e-9)
        records[year] = LakeTpModelRecord(
            year=year,
            modeled_tp=sheet.number(f"O{r}"),
            observed_tp=sheet.number(f"T{r}"),
            squared_error=sheet.number(f"Q{r}"),
            septic_load=sheet.number(f"C{r}"),
            row_num=r,
            source_ref=sheet.source(f"B{r}:X{r}"),
            modeled_tp_low=sheet.number(f"N{r}"),
            modeled_tp_high=sheet.number(f"P{r}"),
            modeled_attainment=sheet.number(f"W{r}"),
            internal_load=internal,
            lower_nonpoint_load=sheet.number(f"G{r}"),
            upper_nonpoint_load=sheet.number(f"H{r}"),
            total_load=sheet.number(f"K{r}"),
            load_unit="lb",
            formula_errors=_errors_in(sheet, f"Q{r}", f"T{r}"),
            **(parts if adds_up else {}),
        )
    return [records[year] for year in sorted(records)]


def lake_tp_calibration(sheet: Sheet) -> dict[str, Any]:
    """The calibration sum, the years its range leaves out, and what including them would give."""
    formula = sheet.formula("Q46") or ""
    window = re.fullmatch(r"=SUM\(Q(\d+):Q(\d+)\)", formula)
    if window is None:
        raise WorkbookLayoutError(
            f"Lake TP Model!Q46: expected a calibration sum over column Q, found {formula!r}"
        )
    first, last = int(window[1]), int(window[2])
    errors = {r: value for r in _MODEL_ROWS if (value := sheet.number(f"Q{r}")) is not None}
    return {
        "cell": "Q46",
        "formula": formula,
        "value": sheet.number("Q46"),
        "first_year": sheet.year(f"B{first}"),
        "last_year": sheet.year(f"B{last}"),
        "recomputed_value": fsum(value for r, value in errors.items() if first <= r <= last),
        "excluded_years": [
            {"year": sheet.year(f"B{r}"), "cell": f"Q{r}", "squared_error": value}
            for r, value in errors.items()
            if not first <= r <= last
        ],
        "value_with_all_observed_years": fsum(errors.values()),
        "septic_retardation_factor": sheet.number("I307"),
        "ref_error_cells": [ref for ref, code in sheet.errors() if code == "#REF!"],
    }


# --- Support -----------------------------------------------------------------------------------


def extract_reference_constants(workbook: Workbook) -> ReferenceConstants:
    sheet = workbook.sheet("Support")
    sheet.require({"C10": "Depth", "F11": "m2", "H11": "m3", "J11": "3 Layer", "O11": "mg/m2/day"})
    rows = [r for r in range(12, 203) if sheet.number(f"C{r}") is not None]
    names = workbook.defined_names
    return ReferenceConstants(
        lake_volume_m3=sheet.number("H8"),
        vol_weights={
            "sur": sheet.number("J14"),
            "mid": sheet.number("J72"),
            "bot": sheet.number("J177"),
        },
        sediment_release_rates_mg_m2_day={
            "oxic": sheet.number("O15"),
            "anoxic": sheet.number("O21"),
        },
        defined_names_total=len(names),
        broken_defined_names=[name.qualified for name in names if name.is_broken],
        raw_constants={
            "eight_layer_volume_fractions": [
                {"depth_ft": sheet.number(f"C{r}"), "fraction": sheet.number(f"I{r}")}
                for r in rows
                if sheet.label(f"B{r}") == "Sample"
            ],
            "hypsography": [
                {
                    "depth_ft": sheet.number(f"C{r}"),
                    "area_acres": sheet.number(f"E{r}"),
                    "area_m2": sheet.number(f"F{r}"),
                    "layer_volume_m3": sheet.number(f"H{r}"),
                }
                for r in rows
            ],
            "sediment_release_example": {
                "year": sheet.year("P10"),
                "kg_per_year": sheet.number("Q23"),
                "lb_per_year": sheet.number("Q24"),
            },
            "defined_names": [
                {"name": n.name, "scope": n.scope, "refers_to": n.refers_to} for n in names
            ],
        },
    )
