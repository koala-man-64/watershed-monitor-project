"""Integration test for the full end-to-end portal bundle builder."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from plia_engine.portal_bundle import build_portal_bundle


def _find_workbook() -> Path | None:
    candidates = [
        Path(os.environ["PLIA_WORKBOOK_PATH"]) if os.environ.get("PLIA_WORKBOOK_PATH") else None,
        Path(__file__).resolve().parents[2] / ".local_ref" / "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm",
        Path(r"C:\Users\rdpro\Downloads\12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"),
    ]
    for c in candidates:
        if c and c.exists():
            return c
    return None


def test_build_portal_bundle_end_to_end(tmp_path: Path) -> None:
    wb = _find_workbook()
    if wb is None:
        pytest.skip("Reference .xlsm workbook not available in CI")

    manifest = build_portal_bundle(wb, tmp_path / "bundle", include_freeze_drill=False)
    assert manifest["counts"]["sheets"] == 17
    assert manifest["counts"]["charts"] == 58
    assert manifest["counts"]["defects_logged"] == 14

    expected = {
        "manifest.json",
        "overview.json",
        "lake.json",
        "streams.json",
        "hydrology.json",
        "trends.json",
        "models.json",
        "science.json",
        "governance.json",
    }
    assert expected.issubset({p.name for p in (tmp_path / "bundle").iterdir()})
    assert (tmp_path / "bundle" / "downloads" / "plia_distribution_macro_free.xlsx").exists()
    assert (tmp_path / "bundle" / "downloads" / "plia_compliance_packet.pdf").exists()
    assert (tmp_path / "bundle" / "downloads" / "plia_wqx3.csv").exists()
    assert (tmp_path / "bundle" / "downloads" / "plia_results.csv").exists()

    overview = json.loads((tmp_path / "bundle" / "overview.json").read_text(encoding="utf-8"))
    assert overview["brief_verification"]["passed"] is True
