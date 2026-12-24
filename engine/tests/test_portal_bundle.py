"""The full portal bundle built from the real workbook, and the command that builds it."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_releases import lab_release

from plia_engine import portal_bundle
from plia_engine.contracts import FlowRainRecord
from plia_engine.hydrology import extend_flow_rain
from plia_engine.portal_bundle import build_portal_bundle


def _find_workbook() -> Path | None:
    candidates = [
        Path(os.environ["PLIA_WORKBOOK_PATH"]) if os.environ.get("PLIA_WORKBOOK_PATH") else None,
        Path(__file__).resolve().parents[2]
        / ".local_ref"
        / "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm",
        Path(r"C:\Users\rdpro\Downloads\12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"),
    ]
    for c in candidates:
        if c and c.exists():
            return c
    return None


def live_days(
    records: Sequence[FlowRainRecord], through: date
) -> tuple[list[FlowRainRecord], dict[str, dict[str, Any]]]:
    """Stands in for the feeds: the gauge as it read around 2026-12-04, and no rain."""
    added = [
        FlowRainRecord(
            record_date=date(2026, 11, 30) + timedelta(days=i), usgs_flow_cfs=q, row_num=0
        )
        for i, q in enumerate((116.0, 115.0, 114.0, 114.0, 122.0))
    ]
    return [*records, *added], {"flow": {"days": 5}, "rain": {"days": 0, "error": "timed out"}}


def test_build_portal_bundle_end_to_end(tmp_path: Path) -> None:
    wb = _find_workbook()
    if wb is None:
        pytest.skip("Reference .xlsm workbook not available in CI")

    out = tmp_path / "bundle"
    # A visit to the lake alone, two weeks after the workbook's last samples.
    layers = {"Lake Sur": 7.0, "Lake Mid": 7.4, "Lake Bot": 7.9}
    lab_release(tmp_path / "releases", "r1", layers)
    manifest = build_portal_bundle(
        wb,
        out,
        parallel_workbooks=[wb],
        extend_flow=live_days,
        releases_dir=tmp_path / "releases",
    )
    (release,) = manifest["releases"]
    assert (release["release_id"], release["samples"]["added"]) == ("r1", 3)
    assert manifest["counts"]["lake_chemistry"] == 5_059 + 4  # with the volume-weighted result
    assert manifest["counts"]["flow_rain_days"] == 13_069
    assert manifest["counts"]["flow_rain_days_from_workbook"] == 13_064
    for artifact in manifest["artifacts"]:
        raw = (out / artifact["relative_path"]).read_bytes()
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (
            artifact["byte_size"],
            artifact["sha256"],
        )
    assert b"\n" not in (out / "overview.json").read_bytes()  # compact: visitors download these

    def load(name: str) -> Any:
        return json.loads((out / name).read_text(encoding="utf-8"))

    # The live days reach every analysis that asks whether a sample was taken in a storm.
    hydrology = load("hydrology.json")
    assert hydrology["live_feeds"]["rain"]["error"] == "timed out"
    storm_list = hydrology["storm_routing"]["samples"]
    assert [(s["site"], s["is_event"]) for s in storm_list if s["sample_date"] == "2026-12-04"] == [
        ("Carter", False),
        ("Haze", False),
    ]
    facts = load("overview.json")["release_facts"]
    assert (facts["release_date"], facts["river"]["sample_date"]) == ("2026-12-18", "2026-12-04")
    assert facts["river"]["flow"]["is_storm"] is False
    with (out / "downloads" / "plia_results.csv").open(encoding="utf-8", newline="") as file:
        files = Counter(row["source_dataset"] for row in csv.DictReader(file))
    assert files["r1.csv"] == 4
    replay, live = load("governance.json")["parallel_run_report"]["cycles"]
    assert (replay.get("live"), live["live"], live["release_id"]) == (None, True, "r1")

    stations = load("stations.json")
    assert [s["site"] for s in stations][1:] == load("streams.json")["longitudinal_order"]
    placed = {s["identifier"]: s["position"] for s in stations if s["position"]}
    assert len(placed) == 10  # the lake and nine stream stations
    assert [name for name, p in placed.items() if p["doubt"]] == ["PLIA-PIONEER"]
    with (out / "downloads" / "plia_wqx3.csv").open(encoding="utf-8", newline="") as file:
        exported = {
            row["Location_Identifier"] for row in csv.DictReader(file) if row["Location_Latitude"]
        }
    assert exported == set(placed) - {"PLIA-PIONEER"}
    # The end-of-life archive has to hold the same files as the site.
    assert load("governance.json")["freeze_drill_report"]["passed"] is True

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


@pytest.mark.parametrize(("options", "asked"), [([], extend_flow_rain), (["--offline"], None)])
def test_the_command_asks_the_live_feeds_unless_told_not_to(
    options: list[str],
    asked: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings: dict[str, Any] = {}
    counts = {"approved": 13, "added": 12, "in_workbook": 0, "replaced": 0, "held": 1}
    held = {"sample": "Carter, 2026-12-18", "reason": "TP has no value"}
    releases = [
        {"release_id": "r1", "samples": counts, "differs_from_workbook": [], "held": [held]}
    ]
    flow = {"days": 5, "last_day": "2026-12-04", "source": "USGS NWIS", "error": None}
    rain = {"days": 0, "last_day": None, "source": None, "error": "timed out"}

    def build(workbook: Path, out: Path, **chosen: Any) -> dict[str, Any]:
        settings.update(chosen)
        report = {"flow": flow, "rain": rain} if chosen["extend_flow"] else None
        (out / "hydrology.json").write_text(json.dumps({"live_feeds": report}), encoding="utf-8")
        return {"counts": {}, "releases": releases}

    monkeypatch.setattr(portal_bundle, "build_portal_bundle", build)
    assert portal_bundle.main([str(tmp_path / "book.xlsm"), "--out", str(tmp_path), *options]) == 0
    assert (settings["extend_flow"], settings["releases_dir"]) == (asked, None)
    printed = capsys.readouterr()
    assert "Release r1: 12 added, 1 held back\n  Carter, 2026-12-18: TP has no value" in printed.out
    assert ("flow: 5 days added, to 2026-12-04, USGS NWIS" in printed.out) is (asked is not None)
    # A feed that failed must not go unnoticed: the charts would just stop early.
    assert ("No rain after the workbook's last day: timed out" in printed.err) is (
        asked is not None
    )
