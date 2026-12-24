"""Canonical serialization and the golden-master manifest that pins an extraction."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date
from math import fsum
from typing import Any

from ..contracts import WorkbookExtract

MANIFEST_VERSION = "1.0.0"
MODEL_CHECKPOINT_YEARS = range(2008, 2027)


def canonical_json(extract: WorkbookExtract) -> str:
    """Byte-stable JSON of everything except the run timestamp."""
    payload = extract.model_dump(mode="json", exclude={"extracted_at"})
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def canonical_sha256(extract: WorkbookExtract) -> str:
    return hashlib.sha256(canonical_json(extract).encode("utf-8")).hexdigest()


def vol_wt_tp_parity(extract: WorkbookExtract) -> dict[str, Any]:
    """Recompute C36*Sur + D36*Mid + E36*Bot for every row and compare with Excel's cached column F."""
    summary = extract.metadata["lake_chemistry_summary"]
    weights = [summary[ref]["value"] for ref in ("C36", "D36", "E36")]
    rows: dict[int, dict[str, float | None]] = defaultdict(dict)
    for record in extract.lake_chemistry:
        if record.parameter in ("vol_wt_tp", "sur_tp", "mid_tp", "bot_tp"):
            rows[record.row_num][record.parameter] = record.value

    worst, worst_row, compared = 0.0, None, 0
    for row, values in sorted(rows.items()):
        layers = [values.get(name) for name in ("sur_tp", "mid_tp", "bot_tp")]
        cached = values.get("vol_wt_tp")
        if not cached or None in layers:
            continue
        compared += 1
        # Written out like Excel's formula: float sum() rounds differently before Python 3.12.
        expected = weights[0] * layers[0] + weights[1] * layers[1] + weights[2] * layers[2]
        error = abs(expected - cached) / abs(cached)
        if error > worst:
            worst, worst_row = error, row
    return {
        "weights": dict(zip(("sur", "mid", "bot"), weights, strict=True)),
        "rows_total": len(rows),
        "rows_compared": compared,
        "max_relative_error": worst,
        "max_relative_error_row": worst_row,
    }


def build_manifest(extract: WorkbookExtract) -> dict[str, Any]:
    """Counts, checkpoints and hash of one extraction. Contains nothing that varies between runs."""
    dumped = extract.model_dump(mode="json")
    constants = dumped["reference_constants"]
    calibration = dumped["lake_tp_calibration_meta"]
    sediment = [
        r.sediment_release for r in extract.annual_averages if r.sediment_release is not None
    ]
    return {
        "manifest_version": MANIFEST_VERSION,
        "schema_version": extract.schema_version,
        "source": {
            "filename": extract.source_filename,
            "sha256": extract.source_sha256,
            "size_bytes": extract.metadata["workbook"]["size_bytes"],
        },
        "canonical_sha256": canonical_sha256(extract),
        "totals": {
            "sheets": len(extract.sheet_summaries),
            "charts": len(extract.charts),
            "chart_series": sum(chart.series_count for chart in extract.charts),
            "controls": extract.metadata["workbook"]["control_count"],
            "error_cells": len(extract.raw_error_cells),
            "defined_names": constants["defined_names_total"],
            "broken_defined_names": len(constants["broken_defined_names"]),
        },
        "sheets": [
            {
                key: summary[key]
                for key in (
                    "index",
                    "name",
                    "max_row",
                    "max_col",
                    "non_empty_cells",
                    "formula_cells",
                    "error_cells",
                    "chart_count",
                    "control_count",
                )
            }
            for summary in dumped["sheet_summaries"]
        ],
        "record_counts": {
            "warnings": len(extract.warnings),
            "lake_chemistry": _series((r.parameter, r.sample_date) for r in extract.lake_chemistry),
            "lake_probe": {
                "records": len(extract.lake_probe),
                "profiles": len({r.sample_date for r in extract.lake_probe}),
                "by_depth_ft": {
                    f"{depth:g}": count
                    for depth, count in sorted(
                        Counter(r.depth_ft for r in extract.lake_probe).items()
                    )
                },
            },
            "stream_chemistry": _series((r.site, r.sample_date) for r in extract.stream_chemistry),
            "stream_probe": _series((r.site, r.sample_date) for r in extract.stream_probe),
            "flow_rain": {
                "records": len(extract.flow_rain),
                "flow_values": sum(r.usgs_flow_cfs is not None for r in extract.flow_rain),
                "rain_values": sum(r.rain_avg_in is not None for r in extract.flow_rain),
                "first_date": min(r.record_date for r in extract.flow_rain).isoformat(),
                "last_date": max(r.record_date for r in extract.flow_rain).isoformat(),
            },
            "wet_weather": _series((r.site, r.sample_date) for r in extract.wet_weather),
            "trib_regressions": {r.site: r.n_points for r in extract.trib_regressions},
            "annual_averages": len(extract.annual_averages),
            "mass_balance": len(extract.mass_balance),
            "lake_tp_model": len(extract.lake_tp_model),
            "moving_average_anomalies": len(extract.moving_average_anomalies),
            "long_term_trend_errors": len(extract.long_term_trend_errors),
            "cell_comments": len(extract.metadata["cell_comments"]),
            "blank_measurements": len(extract.metadata["blank_measurements"]),
        },
        "checkpoints": {
            "vol_wt_tp": vol_wt_tp_parity(extract),
            "main_menu": [
                {
                    key: warning[key]
                    for key in (
                        "label",
                        "last_value",
                        "last_date",
                        "yellow_threshold",
                        "red_threshold",
                        "status",
                    )
                }
                for warning in dumped["warnings"]
            ],
            "annual_averages": [
                {
                    "year": record.year,
                    "lake_tp": record.lake_tp,
                    "pct_attainment": record.pct_attainment,
                }
                for record in extract.annual_averages
            ],
            "sediment_release_average": {
                "cached_e43": extract.annual_summary_cells["E43"]["value"],
                "stray_e38": extract.annual_summary_cells["E38"]["value"],
                "true_mean": fsum(sediment) / len(sediment),
            },
            "lake_tp_model": [
                {
                    "year": record.year,
                    "modeled_tp": record.modeled_tp,
                    "observed_tp": record.observed_tp,
                    "squared_error": record.squared_error,
                }
                for record in extract.lake_tp_model
                if record.year in MODEL_CHECKPOINT_YEARS
            ],
            "lake_tp_calibration": {
                key: calibration[key]
                for key in (
                    "formula",
                    "value",
                    "recomputed_value",
                    "last_year",
                    "value_with_all_observed_years",
                )
            },
            "support_constants": {
                key: constants[key]
                for key in ("lake_volume_m3", "vol_weights", "sediment_release_rates_mg_m2_day")
            },
            "lake_probe_bloat": {
                key: extract.metadata["lake_probe_bloat"][key]
                for key in ("total_cells", "bounded_cells", "orphan_cells")
            },
        },
    }


def _series(rows: Iterable[tuple[str, date | None]]) -> dict[str, dict[str, Any]]:
    """Record count and date span per series, in workbook order."""
    grouped: dict[str, list[date | None]] = defaultdict(list)
    for name, day in rows:
        grouped[name].append(day)
    result = {}
    for name, days in grouped.items():
        known = [day for day in days if day is not None]
        result[name] = {
            "records": len(days),
            "first_date": min(known).isoformat() if known else None,
            "last_date": max(known).isoformat() if known else None,
        }
    return result
