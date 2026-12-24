"""End-to-end deterministic portal bundle builder compiling all Program 1 datasets for web hosting."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .bake import bake
from .brief import build_release_facts, generate_release_brief, verify_brief_citations
from .contracts import FlowRainRecord
from .correlations import analyze_two_tracer_mixing_and_redox, compute_fdr_correlation_matrix
from .db import (
    Base,
    approve_batch,
    create_db_engine,
    create_session_factory,
    load_remediated_dataset,
    publish_batch,
    seed_reference_data,
)
from .db.seed import RIVER_SLUG
from .exports import export_compliance_pdf, export_macro_free_xlsx
from .extract import extract_workbook
from .hydrology import (
    build_tributary_ratings,
    compute_api,
    extend_flow_rain,
    route_storm_samples,
    separate_hydrograph_canale,
    separate_hydrograph_eckhardt,
)
from .models import (
    LakeTpParameters,
    LakeTpScenario,
    annual_sediment_release,
    build_subbasin_schematic,
    observed_lake_tp,
    run_lake_tp_model,
    run_mass_balance,
)
from .models.mass_balance import FIRST_YEAR
from .parallel_run import run_freeze_at_eol_drill, run_parallel_parity_audit
from .releases import datasets_by_file, join_releases, read_releases
from .remediate import remediate_workbook
from .septage import build_foia_checklist, run_septic_recalibration_sensitivity
from .stations import station_list, station_positions
from .trends import (
    compute_annual_averages,
    compute_long_term_trends,
    compute_moving_averages,
    summarize_annual_averages,
)

#: Carries daily flow and rain on from the workbook's last day: ``extend_flow_rain``, or a stand-in.
FlowExtender = Callable[
    [Sequence[FlowRainRecord], date], tuple[list[FlowRainRecord], dict[str, dict[str, Any]]]
]


def _json_default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, set):
        return sorted(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _write_json(path: Path, payload: Any) -> dict[str, Any]:
    raw = json.dumps(
        payload, default=_json_default, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {
        "relative_path": path.name,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "byte_size": len(raw),
    }


def _file_entry(root: Path, path: Path, content_type: str) -> dict[str, Any]:
    raw = path.read_bytes()
    return {
        "name": path.name,
        "relative_path": path.relative_to(root).as_posix(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "byte_size": len(raw),
        "content_type": content_type,
    }


def build_portal_bundle(
    primary_workbook: Path,
    out_dir: Path,
    *,
    parallel_workbooks: Sequence[Path] | None = None,
    dataset_version: str = "2026.12.04-p1",
    generated_at: datetime | None = None,
    include_freeze_drill: bool = True,
    extend_flow: FlowExtender | None = None,
    releases_dir: Path | None = None,
) -> dict[str, Any]:
    """Run every Program 1 engine on the workbook and write a self-contained static web bundle.

    With ``extend_flow`` the daily flow and rain run on to the build date. With ``releases_dir`` the
    samples approved in the portal join those of the workbook. Without either the bundle holds the
    workbook and nothing else, which is what makes two builds comparable.
    """
    ts = generated_at or datetime.now(UTC)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    downloads_dir = out_dir / "downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    extract = extract_workbook(primary_workbook)
    dataset = remediate_workbook(extract, dataset_version=dataset_version, generated_at=ts)
    workbook_flow_days = len(dataset.extract.flow_rain)
    live_feeds: dict[str, dict[str, Any]] | None = None
    if extend_flow is not None:
        dataset.extract.flow_rain, live_feeds = extend_flow(dataset.extract.flow_rain, ts.date())
    workbook, releases = dataset, read_releases(releases_dir) if releases_dir else []
    dataset, joined = join_releases(workbook, releases)
    stations = station_list(dataset)

    # 1. Overview & Grounded AI Brief
    facts = build_release_facts(dataset)
    brief = generate_release_brief(facts)
    brief_verification = verify_brief_citations(brief, facts)
    if not brief_verification.passed:
        raise RuntimeError(f"Release brief citation verification failed: {brief_verification.mismatches}")

    overview_payload = {
        "dataset_version": dataset_version,
        "generated_at": ts,
        "source_filename": extract.source_filename,
        "source_sha256": extract.source_sha256,
        "sheet_summaries": extract.sheet_summaries,
        "charts_total": len(extract.charts),
        "charts_by_sheet": _group_chart_counts(extract.charts),
        "release_facts": facts,
        "release_brief": brief,
        "brief_verification": brief_verification,
    }

    # 2. Lake Chemistry & 8-Depth Lake Probe
    sediment_by_year = annual_sediment_release(dataset.extract.lake_probe)
    lake_payload = {
        "lake_chemistry": dataset.extract.lake_chemistry,
        "lake_probe": dataset.extract.lake_probe,
        "sediment_release_by_year": {str(y): v for y, v in sorted(sediment_by_year.items())},
        "vol_weights": dataset.extract.reference_constants.vol_weights,
        "lake_chemistry_stats": dataset.extract.metadata.get("lake_chemistry_remediated_stats", {}),
    }

    # 3. Stream Chemistry & Stream Probe
    streams_payload = {
        "stream_chemistry": dataset.extract.stream_chemistry,
        "stream_probe": dataset.extract.stream_probe,
        "longitudinal_order": [s["site"] for s in stations if s["waterbody"] == RIVER_SLUG],
    }

    # 4. Hydrology, Event Separation, Storms & 14 Trib Rating Curves
    flow_records = dataset.extract.flow_rain
    flow_map = {r.record_date: r.usgs_flow_cfs for r in flow_records}
    api_series = compute_api(flow_records)
    # Keep recent 10 years of daily separation for responsive browser charts + full yearly stats
    recent_flows = [r for r in flow_records if r.record_date.year >= 2016]
    recent_flow_map = {r.record_date: r.usgs_flow_cfs for r in recent_flows}
    recent_sample_pairs = [
        (r.sample_date, r.tp_ug_l)
        for r in dataset.extract.stream_chemistry
        if r.sample_date is not None and r.sample_date.year >= 2016
    ]
    canale_sep = separate_hydrograph_canale(
        recent_flow_map, sensitivity_pct=14.0, samples=recent_sample_pairs
    )
    eckhardt_sep = separate_hydrograph_eckhardt(recent_flow_map, samples=recent_sample_pairs)
    storm_routing = route_storm_samples(dataset.extract.stream_chemistry, threshold_ug_l=25.0, flows=flow_map)
    trib_ratings = build_tributary_ratings(dataset)

    hydrology_payload = {
        "flow_rain_recent": recent_flows,
        "flow_rain_total_days": len(flow_records),
        "live_feeds": live_feeds,
        "api_recent": [row for row in api_series if str(row.get("date", "")) >= "2016-01-01"],
        "canale_separation": canale_sep,
        "eckhardt_separation": eckhardt_sep,
        "storm_routing": storm_routing,
        "wet_weather_legacy": dataset.extract.wet_weather,
        "trib_ratings": trib_ratings,
    }

    # 5. Annual Averages, Moving Averages & Long-Term Trends
    annual_rows = compute_annual_averages(dataset)
    annual_summary = summarize_annual_averages(dataset)
    lake_tp_annual_series = [
        (date(int(r["year"]), 7, 1), r["lake_tp"])
        for r in annual_rows
        if r.get("lake_tp") is not None
    ]
    moving_avg_3yr = compute_moving_averages(lake_tp_annual_series, window_years=3)
    moving_avg_5yr = compute_moving_averages(lake_tp_annual_series, window_years=5)
    long_term_trends = compute_long_term_trends(dataset)

    trends_payload = {
        "annual_averages": annual_rows,
        "annual_summary": annual_summary,
        "moving_averages_3yr": moving_avg_3yr,
        "moving_averages_5yr": moving_avg_5yr,
        "long_term_trends": long_term_trends,
    }

    # 6. Canale Version 9 Models (Mass Balance + 1940-2070 Lake TP + SOP §4.9)
    obs_tp = observed_lake_tp(dataset)
    # A balance needs loads that only the workbook has, so a year it has no row for cannot have one.
    mb_results = run_mass_balance(
        dataset, [r.year for r in extract.annual_averages if r.year >= FIRST_YEAR]
    )
    latest_mb = mb_results[-1] if mb_results else None
    schematic = build_subbasin_schematic(latest_mb) if latest_mb else {}
    lake_params = LakeTpParameters()
    lake_tp_remediated = run_lake_tp_model(
        params=lake_params,
        scenario=LakeTpScenario(use_remediated_sediment_avg=True),
        observed=obs_tp,
    )
    lake_tp_legacy = run_lake_tp_model(
        params=lake_params,
        scenario=LakeTpScenario(use_remediated_sediment_avg=False),
        observed=obs_tp,
    )
    models_payload = {
        "mass_balance": mb_results,
        "subbasin_schematic": schematic,
        "lake_tp_parameters": lake_params,
        "lake_tp_remediated": lake_tp_remediated,
        "lake_tp_legacy": lake_tp_legacy,
        "observed_lake_tp": {str(k): v for k, v in sorted(obs_tp.items())},
    }

    # 7. Correlations, Two-Tracer Mixing/Redox & Part 117 Septage
    fdr_raw = compute_fdr_correlation_matrix(dataset, deseasonalize=False)
    fdr_deseason = compute_fdr_correlation_matrix(dataset, deseasonalize=True)
    mixing_redox = analyze_two_tracer_mixing_and_redox(dataset)
    foia_checklist = build_foia_checklist()
    septage_sensitivity = run_septic_recalibration_sensitivity(
        base_params=lake_params,
        septage_load_scenarios_lb=(0.0, 50.0, 150.0, 300.0, 500.0),
        observed=obs_tp,
    )
    science_payload = {
        "fdr_correlations": fdr_raw,
        "fdr_correlations_deseasonalized": fdr_deseason,
        "mixing_redox": mixing_redox,
        "part117_foia_checklist": foia_checklist,
        "part117_sensitivity": septage_sensitivity,
    }

    # 8. Exports, WQX 3.0 Bake, Parallel Run & Freeze-at-EOL Drill
    xlsx_path = downloads_dir / "plia_distribution_macro_free.xlsx"
    pdf_path = downloads_dir / "plia_compliance_packet.pdf"
    export_macro_free_xlsx(dataset, xlsx_path)
    export_compliance_pdf(dataset, facts, pdf_path)

    parallel_report: dict[str, Any] | None = None
    if parallel_workbooks:
        existing_pw = [Path(p) for p in parallel_workbooks if Path(p).exists()]
        if existing_pw:
            parallel_report = run_parallel_parity_audit(existing_pw, releases)

    freeze_report: dict[str, Any] | None = None
    wqx_csv_dest = downloads_dir / "plia_wqx3.csv"
    results_csv_dest = downloads_dir / "plia_results.csv"

    with tempfile.TemporaryDirectory(prefix="plia-bake-") as tmp_str:
        tmp_dir = Path(tmp_str)
        db_url = f"sqlite:///{(tmp_dir / 'plia.db').as_posix()}"
        engine = create_db_engine(db_url)
        Base.metadata.create_all(engine)
        session_factory = create_session_factory(engine)
        admin_email = "admin@plia.local"
        with session_factory() as session:
            seed_reference_data(session, program_admin_email=admin_email)
            for source in (workbook, *datasets_by_file(joined, dataset_version, ts)):
                batch = load_remediated_dataset(session, source, actor_email=admin_email)
                approve_batch(session, batch.id, actor_email=admin_email)
                publish_batch(session, batch.id, actor_email=admin_email)
            session.commit()

            baked_dir = tmp_dir / "baked"
            positions = station_positions(dataset)
            bake_result = bake(
                session, baked_dir, dataset_version=dataset_version, positions=positions
            )
            for art in bake_result.manifest.artifacts:
                src = baked_dir / art.relative_path
                if art.name == "wqx3_results" and src.exists():
                    shutil.copy2(src, wqx_csv_dest)
                elif art.name == "results" and src.exists():
                    shutil.copy2(src, results_csv_dest)

            if include_freeze_drill:
                freeze_dir = tmp_dir / "freeze_archive"
                freeze_report = run_freeze_at_eol_drill(
                    session, baked_dir, freeze_dir, positions=positions
                )
                # Strip local temp paths from public report
                freeze_report = _sanitize_paths(freeze_report)
        engine.dispose()

    governance_payload = {
        "correction_log": dataset.correction_log,
        "quarantined_records": dataset.quarantined_records,
        "support_constants": dataset.extract.reference_constants,
        "charts": dataset.extract.charts,
        "parallel_run_report": _sanitize_paths(parallel_report) if parallel_report else None,
        "freeze_drill_report": freeze_report,
    }

    written_json = {
        "overview.json": overview_payload,
        "lake.json": lake_payload,
        "streams.json": streams_payload,
        "hydrology.json": hydrology_payload,
        "trends.json": trends_payload,
        "models.json": models_payload,
        "science.json": science_payload,
        "governance.json": governance_payload,
        "stations.json": stations,
    }

    artifacts: list[dict[str, Any]] = []
    for filename, payload in written_json.items():
        path = out_dir / filename
        _write_json(path, payload)
        artifacts.append(_file_entry(out_dir, path, "application/json"))

    for dl_path, ctype in [
        (results_csv_dest, "text/csv; charset=utf-8"),
        (wqx_csv_dest, "text/csv; charset=utf-8"),
        (xlsx_path, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        (pdf_path, "application/pdf"),
    ]:
        if dl_path.exists():
            artifacts.append(_file_entry(out_dir, dl_path, ctype))

    manifest = {
        "schema_version": "1.0.0",
        "dataset_version": dataset_version,
        "generated_at": ts.isoformat(),
        "source_filename": extract.source_filename,
        "source_sha256": extract.source_sha256,
        "counts": {
            "sheets": len(extract.sheet_summaries),
            "charts": len(extract.charts),
            "defects_logged": dataset.correction_log.total_defects,
            "quarantined_records": len(dataset.quarantined_records),
            "lake_chemistry": len(dataset.extract.lake_chemistry),
            "lake_probe": len(dataset.extract.lake_probe),
            "stream_chemistry": len(dataset.extract.stream_chemistry),
            "stream_probe": len(dataset.extract.stream_probe),
            "flow_rain_days": len(dataset.extract.flow_rain),
            "flow_rain_days_from_workbook": workbook_flow_days,
            "storm_samples": len(storm_routing.samples),
        },
        "releases": [item.report() for item in joined],
        "artifacts": artifacts,
    }
    _write_json(out_dir / "manifest.json", manifest)
    return manifest


def _group_chart_counts(charts: Sequence[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for ch in charts:
        counts[ch.sheet] = counts.get(ch.sheet, 0) + 1
    return dict(sorted(counts.items()))


def _sanitize_paths(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(v, Path) or (isinstance(v, str) and (":\\" in v or v.startswith("/tmp"))):
                out[k] = Path(v).name
            else:
                out[k] = _sanitize_paths(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_paths(x) for x in obj]
    return obj


def _counted(samples: dict[str, int]) -> str:
    kinds = {
        "added": "added",
        "in_workbook": "already in the workbook",
        "replaced": "replaced by a newer release",
        "held": "held back",
    }
    return ", ".join(f"{samples[kind]} {text}" for kind, text in kinds.items() if samples[kind])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build full PLIA portal data bundle from workbook.")
    parser.add_argument("workbook", type=Path, help="Primary .xlsm workbook path")
    parser.add_argument("--out", type=Path, required=True, help="Output directory for portal bundle")
    parser.add_argument("--parallel", type=Path, nargs="*", default=[], help="Workbooks for 3-cycle parallel run")
    parser.add_argument("--version", default="2026.12.04-p1", help="Dataset version tag")
    parser.add_argument(
        "--offline", action="store_true", help="Stop flow and rain where the workbook stops"
    )
    parser.add_argument(
        "--releases", type=Path, help="Folder of releases published in the portal, one folder each"
    )
    args = parser.parse_args(argv)
    manifest = build_portal_bundle(
        args.workbook,
        args.out,
        parallel_workbooks=args.parallel or [args.workbook],
        dataset_version=args.version,
        extend_flow=None if args.offline else extend_flow_rain,
        releases_dir=args.releases,
    )
    print(json.dumps(manifest["counts"], indent=2))
    for release in manifest["releases"]:
        print(f"Release {release['release_id']}: {_counted(release['samples'])}")
        for note in (*release["differs_from_workbook"], *release["held"]):
            print(f"  {note['sample']}: {note['reason']}")
    hydrology = json.loads((args.out / "hydrology.json").read_text(encoding="utf-8"))
    for name, feed in (hydrology["live_feeds"] or {}).items():
        if feed["error"]:
            print(f"No {name} after the workbook's last day: {feed['error']}", file=sys.stderr)
        else:
            print(f"{name}: {feed['days']} days added, to {feed['last_day']}, {feed['source']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
