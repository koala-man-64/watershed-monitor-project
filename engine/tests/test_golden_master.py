"""Golden master for the audited 2026-12-04 PLIA workbook.

Two independent links pin the extractor to the audit:

1. the figures in ``docs/phase0_audit_spec.md``, typed out here, against the committed manifest
   (needs no workbook, so CI runs it);
2. the committed manifest against a fresh extraction of the real workbook. The 7.5 MB file is not in
   git, so these tests skip where it is unavailable.

After an intended extractor change, regenerate the manifest and review its diff::

    python -m plia_engine.extract <workbook.xlsm> --out <extract.json> \
        --manifest engine/fixtures/golden_master_manifest.json
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from plia_engine.contracts import WorkbookExtract
from plia_engine.extract import build_manifest, canonical_json, canonical_sha256, extract_workbook
from plia_engine.extract.manifest import vol_wt_tp_parity

ENGINE_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ENGINE_ROOT / "fixtures" / "golden_master_manifest.json"
WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
MAX_EXTRACTION_SECONDS = 15.0

# name, charts, errors
SPEC_SHEETS = [
    ("Main Menu", 0, {}),
    ("Import Data", 0, {}),
    ("Lake Chemistry", 2, {"#DIV/0!": 1}),
    ("Lake Probe", 4, {}),
    ("Stream Chemistry", 2, {}),
    ("Stream Probe", 2, {}),
    ("Flow & Rain Data", 0, {}),
    ("Flow-Rain-TP Comparison", 3, {"#REF!": 97}),
    ("Wet Weather TP", 2, {}),
    ("Trib Flow Corr", 14, {"#DIV/0!": 6}),
    ("Annual Averages", 10, {}),
    ("Moving Average", 2, {}),
    ("Long-Term Trends", 4, {"#DIV/0!": 2, "#N/A": 364}),
    ("Watershed Mass Bal", 0, {}),
    ("Lake TP Model", 8, {"#REF!": 24}),
    ("Support", 2, {}),
    ("Miscellaneous", 3, {}),
]
SPEC_LAKE_CHEMISTRY = {
    "vol_wt_tp": 742,
    "sur_tp": 742,
    "mid_tp": 742,
    "bot_tp": 742,
    "no3": 163,
    "chl": 555,
    "secchi_ft": 1260,
    "tdp": 152,  # not in the audit spec; the sheet's own COUNT in R37
}
SPEC_STREAM_CHEMISTRY = {
    "Stone": 482,
    "Vet's": 285,
    "Haze": 270,
    "Carter": 189,
    "Pioneer": 213,
    "USGS": 886,
    "Ind Hill": 169,
    "Dead": 857,
    "Collison": 73,
    "M 665": 20,
    "Reynolds": 21,
    "Burnt Mill": 21,
    "NewSite4": 1,
}
# The sheet's own COUNT cells in row 37.
SHEET_STREAM_PROBE = {
    "Stone": 242,
    "Vet's": 215,
    "Haze": 217,
    "Carter": 202,
    "Pioneer": 224,
    "USGS": 256,
    "Ind Hill": 14,
    "Dead": 255,
    "Collison": 81,
    "M 665": 20,
    "Reynolds": 21,
    "Burnt Mill": 21,
}


def find_workbook() -> Path | None:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    candidates = [
        *([Path(configured)] if configured else []),
        ENGINE_ROOT.parent / ".local_ref" / WORKBOOK_NAME,
        Path.home() / "Downloads" / WORKBOOK_NAME,
    ]
    return next((path for path in candidates if path.is_file()), None)


class GoldenRun(NamedTuple):
    first: WorkbookExtract
    second: WorkbookExtract
    seconds: float


@pytest.fixture(scope="module")
def run() -> GoldenRun:
    path = find_workbook()
    if path is None:
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run the golden master")
    started = time.perf_counter()
    first = extract_workbook(path)
    seconds = time.perf_counter() - started
    return GoldenRun(first, extract_workbook(path), seconds)


@pytest.fixture(scope="module")
def extract(run: GoldenRun) -> WorkbookExtract:
    return run.first


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


# --- committed manifest vs audit spec (always runs) ----------------------------------------------


def test_manifest_describes_the_audited_workbook(manifest: dict[str, Any]) -> None:
    assert manifest["source"] == {
        "filename": WORKBOOK_NAME,
        "sha256": "4df2f41950d6c0d3a5a24cad5ea17a49a5c1a792318e62b2bdd2070ae7313c34",
        "size_bytes": 7531035,
    }
    totals = manifest["totals"]
    assert (totals["sheets"], totals["charts"], totals["controls"]) == (17, 58, 101)
    assert totals["error_cells"] == 1 + 97 + 6 + 2 + 364 + 24
    assert (totals["defined_names"], totals["broken_defined_names"]) == (29, 24)


def test_manifest_sheets_match_the_audit(manifest: dict[str, Any]) -> None:
    sheets = manifest["sheets"]
    assert [(s["name"], s["chart_count"], s["error_cells"]) for s in sheets] == SPEC_SHEETS
    assert sum(s["chart_count"] for s in sheets) == 58


def test_manifest_record_counts_match_the_audit(manifest: dict[str, Any]) -> None:
    counts = manifest["record_counts"]

    def records(dataset: str) -> dict[str, int]:
        return {name: series["records"] for name, series in counts[dataset].items()}

    assert records("lake_chemistry") == SPEC_LAKE_CHEMISTRY
    assert records("stream_chemistry") == SPEC_STREAM_CHEMISTRY
    assert records("stream_probe") == SHEET_STREAM_PROBE
    assert counts["warnings"] == 13
    assert counts["lake_probe"]["records"] == 476 * 8
    assert set(counts["lake_probe"]["by_depth_ft"].values()) == {476}
    assert len(counts["trib_regressions"]) == 14
    assert counts["annual_averages"] == len(range(2010, 2027))
    assert counts["mass_balance"] == len(range(2013, 2026))
    assert counts["lake_tp_model"] == len(range(1940, 2071))
    assert counts["moving_average_anomalies"] == 11
    # Daily since 1991; 1990 has 280 days on file.
    assert counts["flow_rain"]["flow_values"] == 280 + (date(2026, 1, 1) - date(1991, 1, 1)).days
    assert counts["flow_rain"]["rain_values"] == (date(2026, 1, 1) - date(2010, 1, 1)).days
    assert counts["flow_rain"]["last_date"] == "2025-12-31"


def test_manifest_checkpoints_match_the_audit(manifest: dict[str, Any]) -> None:
    points = manifest["checkpoints"]
    assert points["lake_probe_bloat"] == {
        "total_cells": 158604,
        "bounded_cells": 39008,
        "orphan_cells": 119596,
    }
    support = points["support_constants"]
    assert support["lake_volume_m3"] == pytest.approx(82_031_567, abs=1)
    assert support["vol_weights"] == pytest.approx(
        {"sur": 0.12617987, "mid": 0.85573160, "bot": 0.01808853}, abs=5e-9
    )
    assert support["sediment_release_rates_mg_m2_day"] == {"oxic": 0.411, "anoxic": 1.547}
    sediment = points["sediment_release_average"]
    assert (sediment["cached_e43"], sediment["stray_e38"]) == (204.6, 172.5)
    assert sediment["true_mean"] == pytest.approx(172.1, abs=0.05)
    calibration = points["lake_tp_calibration"]
    assert (calibration["formula"], calibration["last_year"]) == ("=SUM(Q47:Q62)", 2023)


# --- fresh extraction vs manifest (needs the workbook) -------------------------------------------


def test_extraction_matches_the_manifest_exactly(
    extract: WorkbookExtract, manifest: dict[str, Any]
) -> None:
    fresh = json.loads(json.dumps(build_manifest(extract)))
    # Section by section first: a hash mismatch alone would not say what moved.
    for section in manifest.keys() - {"canonical_sha256"}:
        assert fresh[section] == manifest[section], section
    assert fresh == manifest


def test_two_runs_are_identical(run: GoldenRun) -> None:
    assert canonical_json(run.first) == canonical_json(run.second)
    assert canonical_sha256(run.first) == canonical_sha256(run.second)


def test_extraction_is_fast(run: GoldenRun) -> None:
    assert run.seconds < MAX_EXTRACTION_SECONDS


def test_vol_wt_tp_parity(extract: WorkbookExtract) -> None:
    parity = vol_wt_tp_parity(extract)
    assert parity["rows_total"] == parity["rows_compared"] == 742
    assert parity["max_relative_error"] < 1e-4  # 0.01 %


def test_lake_model_errors_agree_with_its_own_inputs(extract: WorkbookExtract) -> None:
    observed = [r for r in extract.lake_tp_model if r.observed_tp is not None]
    assert [r.year for r in observed] == list(range(2008, 2027))
    for record in observed:
        expected = (record.modeled_tp - record.observed_tp) ** 2
        assert record.squared_error == pytest.approx(expected, rel=1e-9), record.year
    annual = {r.year: r.lake_tp for r in extract.annual_averages}
    assert all(annual[r.year] == r.observed_tp for r in observed if r.year in annual)


def test_charts_are_all_attributed_and_readable(extract: WorkbookExtract) -> None:
    assert len(extract.charts) == len({c.part for c in extract.charts}) == 58
    assert Counter(c.sheet for c in extract.charts) == {
        name: charts for name, charts, _ in SPEC_SHEETS if charts
    }
    assert all(c.chart_type != "unknown" for c in extract.charts)
    assert all(c.series_count == len(c.series_formulas) > 0 for c in extract.charts)


# --- audited defects must survive extraction unrepaired ------------------------------------------


def test_reynolds_oxygen_dates_are_preserved(extract: WorkbookExtract) -> None:
    disguised = [r for r in extract.stream_probe if "do_mg_l_date_formatted" in r.flags]
    assert {r.site for r in disguised} == {"Reynolds"}
    assert [r.row_num for r in disguised] == list(range(40, 60))
    assert all(r.do_mg_l is None and r.raw_do.startswith("1900-01-") for r in disguised)
    assert disguised[0].do_mg_l_date_serial == 11.56


def test_moving_average_dates_are_preserved(extract: WorkbookExtract) -> None:
    cells = [a["cell"] for a in extract.moving_average_anomalies]
    assert cells == [f"K{row}" for row in range(134, 145)]


def test_unformatted_new_site_date_is_preserved(extract: WorkbookExtract) -> None:
    flagged = [r for r in extract.stream_chemistry if r.sample_date is None]
    assert [(r.site, r.raw_date) for r in flagged] == [("NewSite4", "46127")]


def test_pasted_duplicate_keeps_every_digit(extract: WorkbookExtract) -> None:
    pasted = {r.site for r in extract.stream_chemistry if r.raw_value == "11.471160190911505"}
    assert pasted == {"Stone", "Burnt Mill"}


def test_duplicate_secchi_rows_are_preserved(extract: WorkbookExtract) -> None:
    seen = Counter(
        (r.sample_date, r.value) for r in extract.lake_chemistry if r.parameter == "secchi_ft"
    )
    repeats = Counter(day.year for (day, _), count in seen.items() for _ in range(count - 1))
    assert repeats == {2004: 37, 2022: 2}


def test_unmonitored_zero_padding_is_preserved(extract: WorkbookExtract) -> None:
    padded = {
        (r.year, site)
        for r in extract.annual_averages
        for site, value in r.stream_tp_by_site.items()
        if value == 0
    }
    assert padded == {(2026, "Collison"), (2025, "NB Ind Hill"), (2026, "NB Ind Hill")}


def test_reference_errors_are_located(extract: WorkbookExtract) -> None:
    located = {(e["sheet"], e["cell"]) for e in extract.raw_error_cells}
    expected = {("Flow-Rain-TP Comparison", f"DS{r}") for r in range(8, 105)}
    expected |= {("Trib Flow Corr", f"{col}{r}") for col in ("AZ", "BD") for r in (41, 42, 43)}
    expected |= {("Lake TP Model", f"{col}{r}") for col in "QT" for r in range(102, 110)}
    expected |= {("Lake TP Model", f"JQ{r}") for r in range(195, 203)}
    expected |= {("Lake Chemistry", "BS1"), ("Long-Term Trends", "AI16")}
    assert expected <= located
    title_errors = [e["cell"] for e in extract.long_term_trend_errors if e["is_chart_title"]]
    assert title_errors == ["AI16"]


def test_total_load_is_pounds_in_the_workbook(extract: WorkbookExtract) -> None:
    """Watershed Mass Bal labels its boxes "Load Lbs", and they add up to Annual Averages!X."""
    snapshot = extract.metadata["mass_balance_snapshot"]
    totals, sites = snapshot["totals"], snapshot["sites"]
    inputs = (
        totals["Lost Fish"],
        totals["Direct Shoreline Load"],
        totals["Atmospheric Load"],
        totals["Bottom Sediemnt Release"],  # sic
        sites["North Branch"]["load_lb"],
        sites["USGS"]["load_lb"],
    )
    annual = next(r for r in extract.annual_averages if r.year == snapshot["year"])
    assert annual.total_load_lb == pytest.approx(sum(inputs), rel=1e-9)
    assert annual.total_load_kg == pytest.approx(annual.total_load_lb / 2.20462262, rel=1e-6)
