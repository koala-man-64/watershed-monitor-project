"""One call from an ``.xlsm`` path to a validated ``WorkbookExtract``."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from ..contracts import WorkbookExtract
from . import context, sheets
from .charts import extract_charts
from .workbook import Package, read_workbook


def extract_workbook(path: str | Path, *, extracted_at: datetime | None = None) -> WorkbookExtract:
    """Extract all 17 worksheets.

    Identical input bytes give identical output apart from ``extracted_at``. Raises
    ``WorkbookLayoutError`` when a sheet or header is not where the audit found it.
    """
    package = Package(Path(path))
    workbook = read_workbook(package)
    charts = extract_charts(package, workbook)
    sheet = workbook.sheet

    audit = sheets.Audit()
    wet_weather = sheets.extract_wet_weather(sheet("Wet Weather TP"))
    lake_chemistry = sheets.extract_lake_chemistry(sheet("Lake Chemistry"), audit)
    stream_chemistry = sheets.extract_stream_chemistry(
        sheet("Stream Chemistry"), wet_weather, audit
    )
    flow_rain, invalid_days = sheets.extract_flow_rain(sheet("Flow & Rain Data"))
    trend_errors = sheets.long_term_trend_errors(sheet("Long-Term Trends"), charts)
    bloat = context.lake_probe_bloat(workbook)

    return WorkbookExtract(
        source_filename=workbook.filename,
        source_sha256=workbook.sha256,
        extracted_at=extracted_at or datetime.now(UTC),
        sheet_summaries=context.summarize_sheets(workbook, charts, bloat, invalid_days),
        charts=charts,
        warnings=sheets.extract_warnings(sheet("Main Menu")),
        lake_chemistry=lake_chemistry,
        lake_probe=sheets.extract_lake_probe(sheet("Lake Probe")),
        stream_chemistry=stream_chemistry,
        stream_probe=sheets.extract_stream_probe(sheet("Stream Probe")),
        flow_rain=flow_rain,
        wet_weather=wet_weather,
        trib_regressions=sheets.extract_trib_regressions(sheet("Trib Flow Corr")),
        annual_averages=sheets.extract_annual_averages(sheet("Annual Averages")),
        annual_summary_cells=sheets.annual_summary_cells(sheet("Annual Averages")),
        moving_average_anomalies=sheets.moving_average_anomalies(sheet("Moving Average")),
        long_term_trend_errors=trend_errors,
        mass_balance=sheets.extract_mass_balance(sheet("Watershed Mass Bal")),
        lake_tp_model=sheets.extract_lake_tp_model(
            sheet("Lake TP Model"), sheet("Annual Averages")
        ),
        lake_tp_calibration_meta=sheets.lake_tp_calibration(sheet("Lake TP Model")),
        reference_constants=sheets.extract_reference_constants(workbook),
        raw_error_cells=[
            {"sheet": s.name, "cell": ref, "error": code, "formula": s.formula(ref)}
            for s in workbook.sheets
            for ref, code in s.errors()
        ],
        metadata={
            "workbook": {
                "size_bytes": workbook.size_bytes,
                "control_count": sum(s.control_count for s in workbook.sheets),
            },
            "cell_comments": [
                {"sheet": s.name, "cell": ref, "text": text}
                for s in workbook.sheets
                for ref, text in s.comments.items()
            ],
            "blank_measurements": audit.blank_measurements,
            "undated_measurements": audit.undated_measurements,
            "lake_chemistry_summary": context.lake_chemistry_summary(sheet("Lake Chemistry")),
            "lake_probe_bloat": bloat,
            "flow_rain_invalid_days": invalid_days,
            "flow_rain_tp_comparison": context.flow_rain_tp_comparison(
                sheet("Flow-Rain-TP Comparison")
            ),
            "long_term_trends": {"error_counts": Counter(e["error"] for e in trend_errors)},
            "mass_balance_snapshot": context.mass_balance_snapshot(sheet("Watershed Mass Bal")),
            "import_data": context.extract_import_data(sheet("Import Data")),
            "miscellaneous": context.extract_miscellaneous(sheet("Miscellaneous")),
        },
    )
