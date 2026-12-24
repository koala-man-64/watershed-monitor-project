"""False-discovery correlations, two-tracer mixing and redox screening.

Synthetic datasets have a known answer; the workbook tests check the same code on the real record and
skip where the file is absent.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from plia_engine.contracts import (
    CorrectionLog,
    FlowRainRecord,
    LakeChemistryRecord,
    LakeProbeRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    StreamProbeRecord,
    WorkbookExtract,
)
from plia_engine.correlations import (
    MixingSettings,
    analyze_two_tracer_mixing_and_redox,
    compute_fdr_correlation_matrix,
)
from plia_engine.correlations.fdr import (
    benjamini_hochberg,
    collect_series,
    effective_sample_size,
)
from plia_engine.correlations.mixing_redox import oxygen_saturation_mg_l, storm_days
from plia_engine.extract import extract_workbook
from plia_engine.remediate import remediate_workbook

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
START = date(2020, 1, 1)
NOW = datetime(2026, 12, 24, tzinfo=UTC)


@pytest.fixture(scope="module")
def workbook_dataset() -> RemediatedDataset:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    local = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else local
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run on the real record")
    return remediate_workbook(extract_workbook(path, extracted_at=NOW))


def make_dataset(**records: list) -> RemediatedDataset:
    extract = WorkbookExtract(
        source_filename="synthetic", source_sha256="0" * 64, extracted_at=NOW, **records
    )
    log = CorrectionLog(
        dataset_version="test",
        source_filename="synthetic",
        source_sha256="0" * 64,
        generated_at=NOW,
        total_defects=0,
        total_affected_records=0,
    )
    return RemediatedDataset(extract=extract, correction_log=log)


def days(n: int, step: int = 14) -> list[date]:
    return [START + timedelta(days=step * i) for i in range(n)]


def tp_records(
    site: str, values: Iterable[float], flags: tuple[str, ...] = ()
) -> list[StreamChemistryRecord]:
    values = list(values)
    return [
        StreamChemistryRecord(
            site=site, sample_date=day, tp_ug_l=float(v), row_num=i, flags=list(flags)
        )
        for i, (day, v) in enumerate(zip(days(len(values)), values, strict=True))
    ]


# --- statistics ----------------------------------------------------------------------------------


def test_benjamini_hochberg_worked_example() -> None:
    # Sorted p * m / rank = .005, .02, .05, .05, .05; then the running minimum from the right.
    p = [0.04, 0.001, 0.008, 0.05, 0.03]
    assert benjamini_hochberg(p) == pytest.approx([0.05, 0.005, 0.02, 0.05, 0.05])
    assert benjamini_hochberg([]) == []


def test_effective_sample_size_shrinks_with_persistence() -> None:
    rng = np.random.default_rng(1)
    noise = rng.normal(size=400)
    smooth = np.sin(np.arange(400) * 2 * np.pi / 26)
    assert effective_sample_size(noise, rng.normal(size=400)) > 380
    assert effective_sample_size(smooth, smooth) < 60


def test_independent_series_are_not_called_significant() -> None:
    """Under the null, q < 0.05 should be rare. Thirteen unrelated stations give 78 tests."""
    rng = np.random.default_rng(7)
    records = [r for i in range(13) for r in tp_records(f"S{i:02d}", 10 + rng.normal(size=60))]
    matrix = compute_fdr_correlation_matrix(make_dataset(stream_chemistry=records))
    assert matrix.pairs_tested == 78
    assert sum(p.pearson_p < 0.05 for p in matrix.pairs) > 0  # raw p-values do raise false alarms
    assert matrix.pearson_significant == 0 == matrix.spearman_significant


def test_shared_season_alone_disappears_when_deseasonalized() -> None:
    rng = np.random.default_rng(3)
    n = 26 * 5
    season = np.array([np.cos(2 * np.pi * d.timetuple().tm_yday / 365) for d in days(n)])
    records = tp_records("A", 10 + 5 * season + rng.normal(size=n)) + tp_records(
        "B", 10 + 5 * season + rng.normal(size=n)
    )
    dataset = make_dataset(stream_chemistry=records)
    raw = compute_fdr_correlation_matrix(dataset).pairs[0]
    assert raw.pearson_r > 0.8 and raw.n_effective < raw.n / 2
    anomaly = compute_fdr_correlation_matrix(dataset, deseasonalize=True).pairs[0]
    assert abs(anomaly.pearson_r) < 0.2 and not anomaly.pearson_significant


def test_short_series_are_not_deseasonalized() -> None:
    rng = np.random.default_rng(4)
    records = tp_records("A", rng.normal(size=40)) + tp_records("B", rng.normal(size=40))
    dataset = make_dataset(stream_chemistry=records)  # 40 fortnights: two calendar years
    assert compute_fdr_correlation_matrix(dataset).pairs_tested == 1
    assert compute_fdr_correlation_matrix(dataset, deseasonalize=True).pairs_tested == 0


def test_known_correlations_stages_and_heatmap() -> None:
    rng = np.random.default_rng(5)
    base = rng.normal(size=80)
    stream = tp_records("A", 10 + base) + tp_records("B", 10 + base + 0.3 * rng.normal(size=80))
    probe = [
        StreamProbeRecord(site="A", sample_date=d, do_mg_l=float(10 - v), row_num=i)
        for i, (d, v) in enumerate(zip(days(80), base, strict=True))
    ]
    lake = [
        LakeChemistryRecord(sample_date=d, parameter=p, value=float(8 + v), row_num=i)
        for p in ("vol_wt_tp", "bot_tp")
        for i, (d, v) in enumerate(zip(days(80), base, strict=True))
    ]
    matrix = compute_fdr_correlation_matrix(
        make_dataset(stream_chemistry=stream, stream_probe=probe, lake_chemistry=lake)
    )
    pairs = {(p.site_a, p.parameter_a, p.site_b, p.parameter_b): p for p in matrix.pairs}
    within = pairs["A", "do_mg_l", "A", "tp_ug_l"]
    across = pairs["A", "tp_ug_l", "B", "tp_ug_l"]
    to_lake = pairs["A", "tp_ug_l", "Platte Lake", "vol_wt_tp"]
    assert (within.stage, across.stage, to_lake.stage) == (1, 2, 3)
    assert within.pearson_r == pytest.approx(-1) and across.pearson_r > 0.9
    assert all(p.n == 80 for p in matrix.pairs)
    # Not tested: whole-lake TP against the bottom TP it is computed from, and oxygen at A against
    # phosphorus at B.
    tested = {frozenset({(a, b), (c, d)}) for a, b, c, d in pairs}
    assert frozenset({("Platte Lake", "vol_wt_tp"), ("Platte Lake", "bot_tp")}) not in tested
    assert frozenset({("A", "do_mg_l"), ("B", "tp_ug_l")}) not in tested

    heatmap = json.loads(json.dumps(matrix.heatmap, allow_nan=False))
    labels = heatmap["labels"]
    i, j = labels.index("A | tp_ug_l"), labels.index("B | tp_ug_l")
    for name in ("n", "pearson_r", "pearson_q", "spearman_rho", "spearman_q", "stage"):
        table = heatmap[name]
        assert table[i][j] == table[j][i] is not None
        assert table[i][i] is None
    assert heatmap["n"][i][j] == 80 and heatmap["pearson_significant"][i][j] is True


def test_quarantined_copies_and_outliers_are_left_out() -> None:
    rng = np.random.default_rng(9)
    records = tp_records("A", 10 + rng.normal(size=30)) + tp_records("B", 10 + rng.normal(size=30))
    day = START + timedelta(days=5000)
    records += [
        StreamChemistryRecord(
            site=site,
            sample_date=day,
            tp_ug_l=99.0,
            row_num=1,
            flags=["quarantined_cross_site_duplicate"],
        )
        for site in ("A", "B")
    ]
    probe = [
        StreamProbeRecord(site="A", sample_date=START, cond_us_cm=174.8, row_num=1,
                          flags=["cond_outlier_review"]),
        StreamProbeRecord(site="A", sample_date=day, cond_us_cm=0.0, row_num=2),
    ]  # fmt: skip
    dataset = make_dataset(stream_chemistry=records, stream_probe=probe)
    series = collect_series(dataset)
    assert all(day not in values for values in series.values())
    assert not any(key.parameter == "cond_us_cm" for key in series)


def test_too_few_or_constant_pairs_are_skipped() -> None:
    records = tp_records("A", [1, 2, 3]) + tp_records("B", [3, 1, 2])
    records += tp_records("C", [5.0] * 20) + tp_records("D", range(20))
    matrix = compute_fdr_correlation_matrix(make_dataset(stream_chemistry=records))
    assert (matrix.pairs_tested, matrix.pairs_skipped) == (0, 6)
    assert matrix.pairs == [] and matrix.heatmap["labels"] == []


# --- mixing --------------------------------------------------------------------------------------

GROUNDWATER = (360.0, 47.0)  # conductivity, temperature
HEADWATER_COND = 200.0


def lake_temperature(day: date) -> float:
    return 55 + 22 * float(np.cos(2 * np.pi * (day.timetuple().tm_yday - 205) / 365))


def mixing_dataset(fraction: float, n: int = 60) -> RemediatedDataset:
    """One station blended at a known groundwater fraction."""
    probes, lake = [], []
    for i, day in enumerate(days(n)):
        surface_t = lake_temperature(day)
        blends = {"Spring": 1.0, "M 665": 0.0, "Blend": fraction}
        for site, f in blends.items():
            probes.append(
                StreamProbeRecord(
                    site=site,
                    sample_date=day,
                    cond_us_cm=f * GROUNDWATER[0] + (1 - f) * HEADWATER_COND,
                    temp_f=f * GROUNDWATER[1] + (1 - f) * surface_t,
                    row_num=i,
                )
            )
        lake.append(
            LakeProbeRecord(
                sample_date=day, depth_ft=0, temp_f=surface_t, cond_us_cm=310, row_num=i
            )
        )
    return make_dataset(stream_probe=probes, lake_probe=lake)


@pytest.mark.parametrize("fraction", [0.0, 0.25, 0.7, 1.0])
def test_known_blend_is_recovered(fraction: float) -> None:
    analysis = analyze_two_tracer_mixing_and_redox(mixing_dataset(fraction))
    if fraction < 1:  # at 1 both stations are equally steady
        assert analysis.groundwater.source.startswith("Spring")
    assert analysis.groundwater.conductivity_us_cm == pytest.approx(GROUNDWATER[0])
    assert analysis.surface.conductivity_us_cm == pytest.approx(HEADWATER_COND)
    blend = [m for m in analysis.mixing if m.site == "Blend"]
    assert len(blend) == 60
    for record in blend:
        assert record.groundwater_fraction == pytest.approx(fraction, abs=1e-9)
        assert record.groundwater_fraction + record.surface_fraction == pytest.approx(1)
        assert not {"outside_mixing_line", "tracers_disagree"} & set(record.flags)


def test_unmixable_water_is_flagged_not_hidden() -> None:
    dataset = mixing_dataset(0.5)
    odd = next(r for r in dataset.extract.stream_probe if r.site == "Blend")
    odd.cond_us_cm = 90.0  # fresher than either end-member
    analysis = analyze_two_tracer_mixing_and_redox(dataset)
    record = next(m for m in analysis.mixing if (m.site, m.sample_date) == ("Blend", START))
    assert record.raw_groundwater_fraction < 0 and record.groundwater_fraction == 0
    assert "outside_mixing_line" in record.flags


def test_temperature_carries_no_weight_when_both_waters_match() -> None:
    dataset = mixing_dataset(0.5)
    for r in dataset.extract.lake_probe:
        r.temp_f = GROUNDWATER[1]
    for i, r in enumerate(dataset.extract.stream_probe):
        r.temp_f = 80.0 + i % 7 if r.site == "Blend" else r.temp_f
    analysis = analyze_two_tracer_mixing_and_redox(dataset)
    blend = [m for m in analysis.mixing if m.site == "Blend"]
    assert all(m.groundwater_fraction == pytest.approx(0.5) for m in blend)
    assert all("temperature_uninformative" in m.flags for m in blend)


def test_mixing_needs_two_distinct_waters() -> None:
    dataset = mixing_dataset(0.5)
    for r in dataset.extract.stream_probe:
        r.cond_us_cm = 300.0
    with pytest.raises(ValueError, match="undefined"):
        analyze_two_tracer_mixing_and_redox(dataset)


# --- redox ---------------------------------------------------------------------------------------


def test_oxygen_saturation_reference_values() -> None:
    # APHA table 4500-O:I, fresh water at sea level.
    assert oxygen_saturation_mg_l(32.0) == pytest.approx(14.62, abs=0.01)
    assert oxygen_saturation_mg_l(68.0) == pytest.approx(9.09, abs=0.01)


def flows(values: Iterable[float], start: date) -> list[FlowRainRecord]:
    return [
        FlowRainRecord(record_date=start + timedelta(days=i), usgs_flow_cfs=v, row_num=i)
        for i, v in enumerate(values)
    ]


def test_storm_day_rule() -> None:
    storms = storm_days(flows([100, 100, 100, 100, 112, 120, 100], START))
    assert [d for d, stormy in storms.items() if stormy] == [START + timedelta(days=5)]
    assert START - timedelta(days=1) not in storms


def redox_dataset(river: list[FlowRainRecord], **event: float) -> RemediatedDataset:
    dataset = mixing_dataset(0.5)
    rng = np.random.default_rng(2)
    dataset.extract.stream_chemistry = tp_records("Blend", 12 + rng.normal(size=60))
    dataset.extract.flow_rain = river
    probes = [r for r in dataset.extract.stream_probe if r.site == "Blend"]
    for r in probes:
        r.do_mg_l = 11.0
    reading, sample = probes[30], dataset.extract.stream_chemistry[30]
    reading.do_mg_l = event.get("do", 4.0)
    reading.cond_us_cm = event.get("cond", 300.0)
    sample.tp_ug_l = event.get("tp", 30.0)
    return dataset


EVENT_DAY = days(60)[30]
STEADY_RIVER = flows([110.0] * 60, EVENT_DAY - timedelta(days=30))


def test_redox_signature_is_found_and_described() -> None:
    analysis = analyze_two_tracer_mixing_and_redox(redox_dataset(STEADY_RIVER))
    assert analysis.readings_screened == 60
    [anomaly] = analysis.anomalies
    assert (anomaly.site, anomaly.sample_date) == ("Blend", EVENT_DAY)
    assert (anomaly.status, anomaly.conductivity_state) == ("confirmed_dry_weather", "high")
    assert anomaly.groundwater_fraction is not None and anomaly.usgs_flow_cfs == 110
    assert "4.0 mg/L oxygen" in anomaly.summary and "30.0 ug/L" in anomaly.summary
    json.dumps(analysis.model_dump(mode="json"), allow_nan=False)


@pytest.mark.parametrize("change", [{"do": 11.0}, {"tp": 5.0}, {"cond": 150.0}])
def test_every_sign_is_required(change: dict[str, float]) -> None:
    dataset = redox_dataset(STEADY_RIVER, **change)
    assert analyze_two_tracer_mixing_and_redox(dataset).anomalies == []


def test_storm_flow_rules_out_an_anomaly() -> None:
    peak = [110.0] * 60
    peak[30] = 200.0
    storm = flows(peak, EVENT_DAY - timedelta(days=30))
    assert analyze_two_tracer_mixing_and_redox(redox_dataset(storm)).anomalies == []


def test_missing_flow_is_marked_unverified() -> None:
    [anomaly] = analyze_two_tracer_mixing_and_redox(redox_dataset([])).anomalies
    assert anomaly.status == "flow_unverified" and anomaly.usgs_flow_cfs is None


# --- the real record -----------------------------------------------------------------------------


def test_storm_rule_reproduces_the_workbook_event_counts(
    workbook_dataset: RemediatedDataset,
) -> None:
    """Flow-Rain-TP Comparison!O10:O25, one count per year and sensitivity."""
    extract = workbook_dataset.extract
    summary = extract.metadata["flow_rain_tp_comparison"]["event_summary"]
    assert len(summary) == 16
    for row in summary:
        storms = storm_days(extract.flow_rain, row["sensitivity_pct"])
        count = sum(stormy for day, stormy in storms.items() if day.year == row["year"])
        assert count == row["events"], row["year"]


def test_real_correlations(workbook_dataset: RemediatedDataset) -> None:
    matrix = compute_fdr_correlation_matrix(workbook_dataset)
    assert matrix.pairs_tested == len(matrix.pairs) > 700
    assert {p.stage for p in matrix.pairs} == {1, 2, 3}
    pairs = {(p.site_a, p.parameter_a, p.site_b, p.parameter_b): p for p in matrix.pairs}
    # Oxygen dissolves less in warm water; algae cloud the lake.
    warm = pairs["Carter", "do_mg_l", "Carter", "temp_f"]
    algae = pairs["Platte Lake", "chl", "Platte Lake", "secchi_ft"]
    assert warm.pearson_r < -0.9 and warm.spearman_significant
    assert algae.spearman_rho < -0.4 and algae.spearman_significant
    for pair in matrix.pairs:
        assert -1 <= pair.pearson_r <= 1 and pair.n >= 10 and pair.n_effective <= pair.n
        assert pair.pearson_q >= pair.pearson_p and pair.spearman_q >= pair.spearman_p
        assert pair.pearson_significant == (pair.pearson_q < 0.05)
    size = len(matrix.heatmap["labels"])
    assert all(len(row) == size for row in matrix.heatmap["pearson_q"])
    json.dumps(matrix.heatmap, allow_nan=False)


def test_river_and_lake_phosphorus_move_together_once_season_is_removed(
    workbook_dataset: RemediatedDataset,
) -> None:
    def river_to_lake(deseasonalize: bool):
        matrix = compute_fdr_correlation_matrix(workbook_dataset, deseasonalize=deseasonalize)
        return next(
            p
            for p in matrix.pairs
            if {(p.site_a, p.parameter_a), (p.site_b, p.parameter_b)}
            == {("USGS", "tp_ug_l"), ("Platte Lake", "vol_wt_tp")}
        )

    raw, anomaly = river_to_lake(False), river_to_lake(True)
    assert not raw.spearman_significant
    assert anomaly.spearman_significant and 0.2 < anomaly.spearman_rho < 0.4


def test_real_mixing_rises_downstream(workbook_dataset: RemediatedDataset) -> None:
    analysis = analyze_two_tracer_mixing_and_redox(workbook_dataset)
    assert analysis.groundwater.source.startswith("Carter")
    medians = {s.site: s.median_groundwater_fraction for s in analysis.mixing_by_site}
    river = [medians[s] for s in ("M 665", "Reynolds", "Burnt Mill", "Stone", "Vet's", "Pioneer")]
    assert river == sorted(river)
    assert medians["M 665"] < 0.1 and medians["Pioneer"] > 0.8
    assert all(0 <= m.groundwater_fraction <= 1 for m in analysis.mixing)


def test_lake_end_member_cannot_explain_the_headwater(workbook_dataset: RemediatedDataset) -> None:
    """Why the default surface water is M 665 rather than Platte Lake."""

    def outside(source: str) -> int:
        settings = MixingSettings(surface_source=source)
        analysis = analyze_two_tracer_mixing_and_redox(workbook_dataset, settings)
        return sum(s.outside_mixing_line for s in analysis.mixing_by_site)

    assert outside("platte_lake") > 5 * outside("headwater")


def test_real_redox_anomalies_sit_in_the_wetland_stream(
    workbook_dataset: RemediatedDataset,
) -> None:
    analysis = analyze_two_tracer_mixing_and_redox(workbook_dataset)
    assert Counter(a.site for a in analysis.anomalies) == {"Dead": 11, "M 665": 1}
    for anomaly in analysis.anomalies:
        # The gauge record ends in 2025, so nothing later can be called dry weather.
        verified = anomaly.status == "confirmed_dry_weather"
        assert verified == (anomaly.sample_date.year < 2026)
        assert anomaly.tp_ug_l >= anomaly.site_tp_threshold_ug_l
        assert anomaly.do_mg_l < 7 or anomaly.do_saturation_pct < 80
