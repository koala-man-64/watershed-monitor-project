"""Canale Version 9 models: lake TP, septic plume, sediment, mass balance and parcel screening.

Three sources of expected values, none of them the port itself:

1. cells of the audited workbook, read at test time (these tests skip where the file is absent);
2. ``RECALCULATED``: the workbook's own formulas, re-evaluated by a separate formula engine (pycel)
   after changing one input cell. They need no workbook, so CI checks the what-if controls too;
3. the figures shown on the ``Watershed Mass Bal`` sheet for 2024, typed out below.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import openpyxl
import pytest

from plia_engine.contracts import LakeProbeRecord, RemediatedDataset
from plia_engine.extract import extract_workbook
from plia_engine.models import (
    LakeTpParameters,
    LakeTpScenario,
    MassBalanceCoefficients,
    MassBalanceInputs,
    TriageThresholds,
    annual_sediment_release,
    build_subbasin_schematic,
    calibrate,
    compute_mass_balance,
    estimate_parcel_impact,
    fit_loss_rate,
    observed_lake_tp,
    run_lake_tp_model,
    run_mass_balance,
)
from plia_engine.models.lake_tp import (
    LEGACY_CALIBRATION_LAST_YEAR,
    OBSERVED_LAKE_TP_UG_L,
    SOURCE_LOADS,
    SepticParameters,
    breakthrough_fraction,
    septic_lake_load,
    volume_weighted_tp,
)
from plia_engine.models.mass_balance import STATION_ORDER, Rating
from plia_engine.remediate import remediate_workbook

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
PARITY = 1e-4  # 0.01 %
LEGACY = LakeTpScenario(use_remediated_sediment_avg=False)


@pytest.fixture(scope="module")
def workbook_path() -> Path:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    local = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else local
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run workbook parity")
    return path


@pytest.fixture(scope="module")
def dataset(workbook_path: Path) -> RemediatedDataset:
    return remediate_workbook(
        extract_workbook(workbook_path, extracted_at=datetime(2026, 12, 24, tzinfo=UTC))
    )


# --- lake TP model, no workbook needed -----------------------------------------------------------

# Lake TP Model!O47, O65, O89, O109, C89, C109, N109, P109 and K89.
RECALCULATED_CELLS = (
    (2008, "modeled_tp_ug_l"),
    (2026, "modeled_tp_ug_l"),
    (2050, "modeled_tp_ug_l"),
    (2070, "modeled_tp_ug_l"),
    (2050, "septic_load_lb"),
    (2070, "septic_load_lb"),
    (2070, "modeled_tp_low_ug_l"),
    (2070, "modeled_tp_high_ug_l"),
    (2050, "total_load_lb"),
)
# The workbook multiplies its own point-load input by 'Lake TP Model'!F194 before adding it.
POINT_LOAD_LB = 300 * 1.0039332362964382
RECALCULATED = {
    "baseline": (
        {},
        (7.6710282339610645, 7.864007547605891, 8.124308365785364, 8.28834319509233,
         623.3993249848833, 711.1503486168916, 7.650651969208392, 8.88721003916639,
         7161.7702153168775),
    ),
    "septic cut by half": (  # F11 = -50
        {"septic_reduction_pct": 50},
        (7.6710282339610645, 7.864007547605891, 8.123890017297127, 8.200913107714701,
         623.0305408856362, 634.0786561709698, 7.548792964612724, 8.809585106339881,
         7161.4014312176305),
    ),
    "septic removed": (  # F11 = -100
        {"septic_reduction_pct": 100},
        (7.6710282339610645, 7.864007547605891, 8.12347166880889, 8.113483020337073,
         622.6617567863899, 557.0069637250461, 7.4469339600170565, 8.731960173513368,
         7161.0326471183835),
    ),
    "new point load": (  # L13 = 300
        {"external_load_lb": POINT_LOAD_LB},
        (7.6710282339610645, 8.205665948187749, 8.46596676636722, 8.630001595674186,
         623.3993249848832, 711.1503486168924, 8.04869554481073, 9.190551957152016,
         7462.950186205809),
    ),
    "true sediment average": (  # Annual Averages!E43 = 172.1294
        {"use_remediated_sediment_avg": True},
        (7.634193615743661, 7.827172929388489, 8.08747374756796, 8.251508576874926,
         623.3993249848832, 711.1503486168924, 7.60773839495928, 8.85450636871864,
         7129.299627081583),
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", RECALCULATED)
def test_scenarios_match_the_recalculated_workbook(case: str) -> None:
    controls, expected = RECALCULATED[case]
    scenario = LakeTpScenario(**{"use_remediated_sediment_avg": False} | controls)
    result = run_lake_tp_model(scenario=scenario)
    actual = [getattr(result.year(year), field) for year, field in RECALCULATED_CELLS]
    assert actual == pytest.approx(expected, rel=1e-7)


def test_no_growth_matches_the_recalculated_workbook() -> None:
    params = LakeTpParameters(lower_development_pct_yr=0, upper_development_pct_yr=0)
    result = run_lake_tp_model(params, LEGACY)
    actual = [result.year(y).modeled_tp_ug_l for y in (2026, 2050, 2070)]
    assert actual == pytest.approx(
        [7.8618627818443345, 8.062353374776963, 8.161898089835686], rel=1e-7
    )


def test_calibration_covers_every_observed_year() -> None:
    result = run_lake_tp_model(scenario=LEGACY)
    legacy_window = calibrate(result, LEGACY_CALIBRATION_LAST_YEAR)
    assert legacy_window.sse == pytest.approx(3.451431859982987, rel=1e-9)  # cached Q46
    assert (legacy_window.first_year, legacy_window.last_year) == (2008, 2023)
    full = result.calibration
    assert (full.first_year, full.last_year, full.n_years) == (2008, 2026, 19)
    # Q46 plus the three squared errors its range leaves out (Q63:Q65).
    assert full.sse == pytest.approx(
        3.451431859982987 + 0.4786599577630502 + 0.00962256828811923 + 0.43032609759803647
    )


def test_years_without_observation_are_none_not_errors() -> None:
    result = run_lake_tp_model()
    assert [y.year for y in result.years] == list(range(1940, 2071))
    for year in range(2027, 2071):  # the workbook shows #REF! for 2063-2070
        assert result.year(year).observed_tp_ug_l is None
        assert result.year(year).squared_error is None
    before = result.year(2007)
    assert before.modeled_tp_ug_l is None and before.total_load_lb is None
    assert before.septic_load_lb > 0
    with pytest.raises(ValueError, match="1940-2070"):
        result.year(1939)


def test_calibration_without_observations_is_none() -> None:
    assert run_lake_tp_model(observed={}).calibration is None
    with pytest.raises(ValueError, match="observed"):
        fit_loss_rate(observed={})


def test_history_is_untouched_by_scenarios() -> None:
    base = run_lake_tp_model()
    changed = run_lake_tp_model(
        scenario=LakeTpScenario(
            septic_reduction_pct=80,
            watershed_bmp_pct=25,
            hatchery_load_lb=175,
            anoxia_multiplier=2,
            external_load_lb=100,
        )
    )
    assert changed.years[: 2026 - 1940] == base.years[: 2026 - 1940]
    assert changed.year(2026) != base.year(2026)


@pytest.mark.parametrize(
    ("controls", "expected_load_change"),
    [
        ({"hatchery_load_lb": 175.0}, 175.0 - 59.856875),
        ({"hatchery_load_lb": 0.0}, -59.856875),
        ({"anoxia_multiplier": 1.5}, 0.5 * 172.12941176470588),
        ({"external_load_lb": 300.0}, 300.0),
    ],
)
def test_load_controls_change_the_load_by_their_amount(
    controls: dict[str, float], expected_load_change: float
) -> None:
    base, changed = run_lake_tp_model(), run_lake_tp_model(scenario=LakeTpScenario(**controls))
    for year in (2026, 2070):
        before, after = base.year(year), changed.year(year)
        assert after.total_load_lb - before.total_load_lb == pytest.approx(expected_load_change)
        assert after.modeled_tp_ug_l - before.modeled_tp_ug_l == pytest.approx(
            expected_load_change * LakeTpParameters().tp_per_lb()
        )


def test_bmp_cuts_only_nonpoint_load() -> None:
    base = run_lake_tp_model().year(2040)
    cut = run_lake_tp_model(scenario=LakeTpScenario(watershed_bmp_pct=20)).year(2040)
    nonpoint = base.lower_nonpoint_load_lb + base.upper_nonpoint_load_lb
    assert base.total_load_lb - cut.total_load_lb == pytest.approx(0.2 * nonpoint)
    assert cut.septic_load_lb == base.septic_load_lb


def test_scenario_rejects_impossible_values() -> None:
    for bad in ({"septic_reduction_pct": 101}, {"watershed_bmp_pct": -1}, {"bmp_pct": 5}):
        with pytest.raises(ValueError):
            LakeTpScenario(**bad)


def test_attainment_needs_a_mean_well_below_eight() -> None:
    params = LakeTpParameters()
    assert params.attainment_pct(params.mean_tp_for_attainment) == pytest.approx(95)
    assert 6.6 < params.mean_tp_for_attainment < 6.8
    assert params.attainment_pct(8.0) < 60
    assert params.attainment_pct(20) == 0 and params.attainment_pct(0) == 100


def test_volume_weights() -> None:
    assert volume_weighted_tp(8, 8, 8) == pytest.approx(8)
    assert volume_weighted_tp(100, 0, 0) == pytest.approx(12.617987, abs=1e-5)
    assert volume_weighted_tp(0, 0, 100) == pytest.approx(1.808853, abs=1e-5)


# --- septic plume --------------------------------------------------------------------------------


def test_retardation_factor() -> None:
    assert SepticParameters().retardation == pytest.approx(170.93974358974359, rel=1e-12)


def test_breakthrough_rises_from_none_to_all() -> None:
    septic = SepticParameters()
    fraction = breakthrough_fraction(np.array([0, 1, 20, 58, 130, 1000]), septic)
    assert fraction[0] == 0 and fraction[-1] == pytest.approx(1)
    assert np.all(np.diff(fraction) >= 0)
    # The front travels 74 / 171 m a year and passes 25 m in 57.7 years. Half has arrived by then,
    # plus a little that dispersion carried ahead.
    assert 0.5 < fraction[3] < 0.6


def test_breakthrough_is_finite_where_the_workbook_formula_overflows() -> None:
    fraction = breakthrough_fraction(np.array([1.0, 5000.0]), SepticParameters(), 2000.0)
    assert np.all(np.isfinite(fraction)) and np.all((fraction >= 0) & (fraction <= 1))


def test_septic_convolution_conserves_a_steady_discharge() -> None:
    """With a constant discharge the lake load must equal discharge times breakthrough."""
    steady = SepticParameters(growth_rate=0.0, distance_m=5.0)
    discharge, load = septic_lake_load(steady)
    assert np.ptp(discharge) == 0
    lag = np.arange(131.0)
    lag[0] = 0.1
    assert load == pytest.approx(discharge * breakthrough_fraction(lag, steady))
    assert load[-1] == pytest.approx(discharge[-1], rel=1e-3)


# --- lake TP model against the workbook ----------------------------------------------------------


def test_lake_model_parity_with_the_workbook(dataset: RemediatedDataset) -> None:
    params = LakeTpParameters.from_dataset(dataset)
    result = run_lake_tp_model(params, LEGACY, observed_lake_tp(dataset))
    records = dataset.extract.lake_tp_model
    assert [r.year for r in records] == list(range(1940, 2071))
    pairs = {
        "modeled_tp_ug_l": "modeled_tp",
        "modeled_tp_low_ug_l": "modeled_tp_low",
        "modeled_tp_high_ug_l": "modeled_tp_high",
        "total_load_lb": "total_load",
        "lower_nonpoint_load_lb": "lower_nonpoint_load",
        "upper_nonpoint_load_lb": "upper_nonpoint_load",
        "observed_tp_ug_l": "observed_tp",
        "squared_error": "squared_error",
        "septic_load_lb": "septic_load",
    }
    compared = 0
    for record in records:
        row = result.year(record.year)
        for field, source in pairs.items():
            expected, actual = getattr(record, source, None), getattr(row, field)
            if expected is None:
                assert actual is None, (record.year, field)
                continue
            # Before about 1950 the plume has not arrived and the loads are below 1e-9 lb.
            assert actual == pytest.approx(expected, rel=PARITY / 100, abs=1e-9), (
                record.year,
                field,
            )
            compared += 1
        if record.year >= 2008:
            assert row.modeled_attainment_pct == pytest.approx(
                100 * record.modeled_attainment, rel=PARITY / 100
            )
    assert compared == 131 + 63 * 6 + 19 * 2


def test_default_parameters_are_the_workbook_values(dataset: RemediatedDataset) -> None:
    defaults, fresh = LakeTpParameters(), LakeTpParameters.from_dataset(dataset)
    for name in LakeTpParameters.model_fields.keys() - {"septic"}:
        assert getattr(defaults, name) == pytest.approx(getattr(fresh, name), rel=1e-8), name
    assert OBSERVED_LAKE_TP_UG_L == observed_lake_tp(dataset)


def test_transcribed_constants_match_their_cells(workbook_path: Path) -> None:
    """Values that the extract does not carry, checked against the sheet itself."""
    book = openpyxl.load_workbook(workbook_path, data_only=True, read_only=True)
    sheet = book["Lake TP Model"]
    rows = {i: row for i, row in enumerate(sheet.iter_rows(1, 313, 1, 30, values_only=True), 1)}

    def cell(ref: str) -> float:
        column, row = ref.rstrip("0123456789"), int(ref.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
        index = 0
        for letter in column:
            index = index * 26 + ord(letter) - 64
        return rows[row][index - 1]

    params, septic = LakeTpParameters(), SepticParameters()
    assert (params.lower_development_pct_yr, params.upper_development_pct_yr) == (
        cell("L10"),
        cell("Q10"),
    )
    assert params.attainment_slope == cell("W44") and params.attainment_intercept == cell("W45")
    for row in range(47, 110):
        assert params.loss_rate_m_yr == (cell(f"Z{row}"), cell(f"AA{row}"), cell(f"AB{row}"))
    assert septic.lb_per_capita_year == cell("F10")
    assert septic.household_mix == tuple(
        (cell(f"B{r}"), cell(f"C{r}"), cell(f"D{r}")) for r in (302, 303, 304)
    )
    assert [
        septic.vadose_removal,
        septic.growth_rate,
        septic.growth_shape,
        septic.houses_start,
        septic.houses_max,
    ] == [cell(f"C{r}") for r in (307, 310, 311, 312, 313)]
    assert [
        septic.distance_m,
        septic.retardation,
        septic.pore_velocity_m_yr,
        septic.dispersion_m2_yr,
        septic.porosity,
        septic.soil_density_kg_l,
        septic.sorption_l_kg,
    ] == pytest.approx([cell(f"I{r}") for r in (306, 307, 308, 309, 310, 311, 313)], rel=1e-12)
    assert len(SOURCE_LOADS) == 13
    for row, source in zip(range(200, 213), SOURCE_LOADS.values(), strict=True):
        assert (source.total_lb, source.upper_lb) == (cell(f"C{row}"), cell(f"J{row}")), row
        assert (source.total_acres, source.upper_acres) == (
            cell(f"D{row}") or 0,
            cell(f"K{row}") or 0,
        ), row
    book.close()


# --- sediment release ----------------------------------------------------------------------------


def _profile(day: date, oxygen: float) -> list[LakeProbeRecord]:
    return [
        LakeProbeRecord(sample_date=day, depth_ft=depth, do_mg_l=oxygen, row_num=1)
        for depth in (0, 45, 60, 75, 90)
    ]


def test_sediment_release_counts_interpolated_low_oxygen_days() -> None:
    # Oxygen falls 10 -> 0 over ten days (below 2 on days 9 and 10), then stays 0 for ten more.
    probes = [
        *_profile(date(2024, 7, 1), 10),
        *_profile(date(2024, 7, 11), 0),
        *_profile(date(2024, 7, 21), 0),
        *_profile(date(2023, 7, 1), 0),  # a single profile gives no interval to interpolate
    ]
    releases = annual_sediment_release(probes)
    assert releases.keys() == {2024}
    assert set(releases[2024].low_do_days.values()) == {12}
    per_day = 0.411 * (1_149_270 + 1_023_821 + 473_467) + 1.547 * 105_215
    assert releases[2024].release_lb == round(12 * per_day * 2.204e-6, 1)


def test_sediment_release_reproduces_every_workbook_year(dataset: RemediatedDataset) -> None:
    releases = annual_sediment_release(dataset.extract.lake_probe)
    stored = {r.year: r.sediment_release for r in dataset.extract.annual_averages}
    assert stored.keys() == set(range(2010, 2027))
    assert {year: releases[year].release_lb for year in stored} == stored
    # Support!P15:P21, the sheet's own worked example.
    assert releases[2023].low_do_days == {45: 2, 60: 42, 75: 56, 90: 61}


def test_typed_sediment_averages_are_single_years(dataset: RemediatedDataset) -> None:
    """The macro writes year Y to row Y - 2010 + 48, so 2005 lands on the average row 43."""
    releases = annual_sediment_release(dataset.extract.lake_probe)
    params = LakeTpParameters.from_dataset(dataset)
    assert params.legacy_sediment_release_avg_lb == releases[2005].release_lb == 204.6
    assert releases[2000].release_lb == 172.5  # the stray value in E38
    assert params.sediment_release_lb.mean == pytest.approx(172.1294, abs=1e-4)


# --- mass balance, no workbook needed ------------------------------------------------------------

COEFFICIENTS = MassBalanceCoefficients(
    ratings={
        "Stone": Rating(0.5164108668624183, -3.730656790907247),
        "BC Old Res": Rating(0.12814486624442128, -2.786838651487214),
        "Vet's": Rating(0.7201234896726996, -7.031786159909814),
        "Carter": Rating(0.08609729386088522, -3.5326501025698214),
        "Pioneer": Rating(1.1215911634975677, -33.88465230891519),
        "Collison": Rating(0.0854796478768711, -8.939794937373694),
        "Dead": Rating(0.18216850576339652, 1.0976019389054628),
        "M22": Rating(1.3328453995335932, -14.458690379797105),
        "M 665": Rating(0.24995645863570393, -27.88243638122884),
        "Reynolds": Rating(0.3557600672208521, -18.00590581401463),
        "Burnt Mill": Rating(0.44317396985556673, -9.730531370754171),
    },
    storm_tp_ug_l={
        "stone": 50.943809523809534,
        "brundage": 79.16064102564104,
        "usgs": 53.752975206611545,
    },
    direct_load=Rating(5.817502872462657, -361.5354270394483),
)
INPUTS_2024 = MassBalanceInputs(
    year=2024,
    usgs_flow_cfs=104.86065573770493,
    storm_days=15,
    storm_flow_cfs=121.26666666666667,
    base_flow_cfs=104.15754098360658,
    station_tp_ug_l={
        "Stone": 10.196532276096963,
        "Vet's": 13.296717874766353,
        "Haze": 12.886003546442709,
        "Carter": 12.37619930078796,
        "Pioneer": 13.510520823420586,
        "Collison": 14.510485544172932,
        "USGS": 14.587444927460208,
        "North Branch": 13.463761407981412,
    },
    brundage_intake_cfs=7.711795,
    brundage_tp_ug_l=10.516,
    brundage_intake_load_lb=159.14,
    hatchery_flow_cfs=11.471005,
    hatchery_tp_ug_l=14.8,
    hatchery_load_lb=330.325,
    lost_fish_load_lb=118.58,
    atmospheric_load_lb=190.08124196435784,
    sediment_release_lb=257.6,
    lake_tp_ug_l=7.15,
)


def test_2024_matches_every_box_on_the_sheet() -> None:
    result = compute_mass_balance(INPUTS_2024, COEFFICIENTS)
    loads = {name: station.load_lb for name, station in result.stations.items()}
    expected_loads = {
        "Stone": 1204.3191739842312,
        "Vet's": 2051.7801290786383,
        "Carter": 168.2330235583021,
        "Pioneer": 2542.115615821731,
        "Collison": 0.8188729776384223,
        "USGS": 3395.553430807806,
        "North Branch": 606.2350621280723,
    }
    assert {name: loads[name] for name in expected_loads} == pytest.approx(expected_loads)
    assert result.brundage_load_lb == pytest.approx(288.88979777352)
    assert result.stations["Haze"].status == "no_flow"  # TP but no rating

    reaches = {r.downstream: r for r in result.reaches}
    assert reaches["Vet's"].nonpoint_load_lb == pytest.approx(387.3861573208871)
    assert reaches["Vet's"].flow_cfs == pytest.approx(3.6505837886079764)
    assert reaches["Vet's"].nonpoint_tp_ug_l == pytest.approx(53.9036569066101)
    assert reaches["Pioneer"].nonpoint_load_lb == pytest.approx(322.1024631847905)
    assert reaches["USGS"].nonpoint_load_lb == pytest.approx(852.6189420084365)
    assert result.total_tp_inputs_lb == pytest.approx(2191.2342568235745)
    assert result.nps_inputs_lb == pytest.approx(1562.107562514114)

    lake = result.lake
    assert result.status == "complete" and result.missing_inputs == []
    assert lake.direct_shoreline_load_lb == pytest.approx(248.49173892296795)
    assert lake.total_load_lb == pytest.approx(4816.541473823204)
    assert lake.outflow_load_lb == pytest.approx(1764.3334179483961)
    assert lake.net_groundwater_flow_cfs == pytest.approx(0.24378556656076)
    assert lake.retained_fraction == pytest.approx(0.6336928836724145)
    assert lake.loss_rate_m_yr == pytest.approx(18.947405854259248)


def test_missing_collison_does_not_stop_the_year() -> None:
    inputs = INPUTS_2024.model_copy(
        update={"station_tp_ug_l": INPUTS_2024.station_tp_ug_l | {"Collison": None}}
    )
    full = compute_mass_balance(INPUTS_2024, COEFFICIENTS)
    result = compute_mass_balance(inputs, COEFFICIENTS)
    assert result.status == "complete"
    assert "Collison" in result.unmonitored_stations
    assert result.stations["Collison"].load_lb is None  # unknown, not 0
    assert result.lake == full.lake
    reach, full_reach = result.reaches[-1], full.reaches[-1]
    assert reach.note == "includes unmonitored Collison" and full_reach.note == ""
    assert reach.nonpoint_load_lb == pytest.approx(
        full_reach.nonpoint_load_lb + full.stations["Collison"].load_lb
    )


def test_missing_river_flow_is_reported_not_raised() -> None:
    inputs = INPUTS_2024.model_copy(update={"usgs_flow_cfs": None})
    result = compute_mass_balance(inputs, COEFFICIENTS)
    assert result.status == "partial" and result.missing_inputs == ["usgs_flow_cfs"]
    assert result.lake.total_load_lb is None and result.nps_inputs_lb is None
    assert result.stations["Stone"].base_tp_ug_l == pytest.approx(10.196532276096963)
    json.dumps(build_subbasin_schematic(result), allow_nan=False)


def test_flow_ratings_never_go_negative() -> None:
    low_flow = INPUTS_2024.model_copy(update={"usgs_flow_cfs": 90.0, "base_flow_cfs": 89.0})
    result = compute_mass_balance(low_flow, COEFFICIENTS)
    assert result.stations["M 665"].flow_cfs == 0
    assert result.stations["Collison"].flow_cfs == 0 == result.stations["Collison"].load_lb


def test_schematic_reaches_from_the_headwater_to_the_outlet() -> None:
    upstream = {"M 665": 13.3, "Reynolds": 7.3, "Burnt Mill": 10.9}
    inputs = INPUTS_2024.model_copy(
        update={"station_tp_ug_l": INPUTS_2024.station_tp_ug_l | upstream}
    )
    result = compute_mass_balance(inputs, COEFFICIENTS)
    drawing = json.loads(json.dumps(build_subbasin_schematic(result), allow_nan=False))
    assert drawing["station_order"] == [
        "M 665", "Reynolds", "Burnt Mill", "Stone", "Vet's", "Haze", "Carter", "Pioneer", "USGS",
        "Platte Lake", "M22",
    ]  # fmt: skip
    nodes = {node["id"]: node for node in drawing["nodes"]}
    assert set(STATION_ORDER) <= nodes.keys()
    assert len({(n["x"], n["y"]) for n in nodes.values()}) == len(nodes)
    width, height = drawing["view_box"][2:]
    assert all(0 <= n["x"] <= width and 0 <= n["y"] <= height for n in nodes.values())
    assert all(e["source"] in nodes and e["target"] in nodes for e in drawing["edges"])

    # Walk the river edges: every main-stem station once, side branches not among them.
    step = {e["source"]: e["target"] for e in drawing["edges"] if e["kind"] in ("river", "outflow")}
    walk = ["M 665"]
    while walk[-1] in step:
        walk.append(step[walk[-1]])
    assert walk == [s for s in STATION_ORDER if s != "Carter"]
    inflow = sum(e["load_lb"] for e in drawing["edges"] if e["target"] == "Platte Lake")
    assert inflow == pytest.approx(result.lake.total_load_lb)
    # The three new upstream reaches and Stone add up.
    gains = sum(r.nonpoint_load_lb for r in result.reaches[:3])
    assert gains + result.stations["M 665"].load_lb == pytest.approx(
        result.stations["Stone"].load_lb
    )


# --- mass balance against the workbook -----------------------------------------------------------

# The macro pasted each year's results when that year was run, with the storm TP and back-filled
# averages of that moment. 2010-2023 were run before the June 2025 storm samples were entered.
LAST_PASTED_WITH_OLD_STORM_TP = 2023
OLD_STORM_SAMPLES_THROUGH = date(2024, 12, 31)
# Back-fill averages at that moment. The cells now hold 14.0930 and 15.0912, because averages of
# later years moved them. Each was solved from the 2013 row only; the other years test it.
OLD_CARTER_BACKFILL, OLD_COLLISON_BACKFILL = 13.95374, 15.20946
STALE_YEAR_TABLE_ROW = 2024


def test_mass_balance_parity_2013_to_2025(dataset: RemediatedDataset) -> None:
    extract = dataset.extract
    current = MassBalanceCoefficients.from_dataset(dataset)
    old = MassBalanceCoefficients.from_dataset(dataset, OLD_STORM_SAMPLES_THROUGH)
    table = {r.year: r.metrics for r in extract.mass_balance}
    records = {r.year: r for r in extract.annual_averages}
    assert table.keys() == set(range(2013, 2026))
    for year in table:
        inputs = MassBalanceInputs.from_dataset(dataset, year)
        if "Carter" in inputs.backfilled_stations:
            inputs.station_tp_ug_l["Carter"] = OLD_CARTER_BACKFILL
        if "Collison" in inputs.backfilled_stations:
            inputs.station_tp_ug_l["Collison"] = OLD_COLLISON_BACKFILL
        result = compute_mass_balance(
            inputs, old if year <= LAST_PASTED_WITH_OLD_STORM_TP else current
        )
        record = records[year]
        stored, lake, stations = record.subbasin_loads, result.lake, result.stations
        expected = {
            "total": record.total_load_lb,
            "loss rate": record.lake_loss_rate,
            "direct": stored["Direct"],
            "north branch": stored["NBranch"],
            "usgs": stored["USGS"],
            "stone": stored["Stone"],
            "collison": stored["Collison"],
            "carter": stored["Carter"],
        }
        actual = {
            "total": lake.total_load_lb,
            "loss rate": lake.loss_rate_m_yr,
            "direct": lake.direct_shoreline_load_lb,
            "north branch": lake.north_branch_load_lb,
            "usgs": lake.platte_river_load_lb,
            "stone": stations["Stone"].load_lb,
            "collison": stations["Collison"].load_lb,
            "carter": stations["Carter"].load_lb,
        }
        if year != STALE_YEAR_TABLE_ROW:
            expected |= table[year]
            actual |= {
                "total_tp_inputs": result.total_tp_inputs_lb,
                "nps_inputs": result.nps_inputs_lb,
                "measured_load": result.measured_load_lb,
            }
        assert actual == pytest.approx(expected, rel=PARITY), year


def test_2024_year_table_row_disagrees_with_the_sheet_itself(dataset: RemediatedDataset) -> None:
    """AF22 is typed as 2145.5, but the same sheet, showing 2024, computes 2191.2 in AA12."""
    typed = next(r for r in dataset.extract.mass_balance if r.year == STALE_YEAR_TABLE_ROW)
    result = run_mass_balance(dataset, [STALE_YEAR_TABLE_ROW])[0]
    assert result.total_tp_inputs_lb == pytest.approx(2191.2342568235745)
    assert typed.metrics["total_tp_inputs"] == pytest.approx(2145.49210407741)


def test_one_consistent_vintage_moves_results_little(dataset: RemediatedDataset) -> None:
    """The default uses today's storm TP for all years; that stays within 0.2 % of the old totals."""
    stored = {r.year: r.total_load_lb for r in dataset.extract.annual_averages}
    results = run_mass_balance(dataset, range(2013, 2026))
    assert [r.year for r in results] == list(range(2013, 2026))
    for result in results:
        assert result.lake.total_load_lb == pytest.approx(stored[result.year], rel=2e-3)


def test_2026_is_partial_and_names_what_is_missing(dataset: RemediatedDataset) -> None:
    result = run_mass_balance(dataset)[-1]
    assert (result.year, result.status) == (2026, "partial")
    assert result.unmonitored_stations == ["Collison"]
    assert "usgs_flow_cfs" in result.missing_inputs
    for station in ("M 665", "Reynolds", "Burnt Mill", "Stone", "USGS"):
        assert result.stations[station].base_tp_ug_l > 0, station
    json.dumps(build_subbasin_schematic(result), allow_nan=False)


def test_2026_completes_once_flow_and_hatchery_data_arrive(dataset: RemediatedDataset) -> None:
    inputs = MassBalanceInputs.from_dataset(dataset, 2026).model_copy(
        update={
            "usgs_flow_cfs": 120.0,
            "storm_days": 15,
            "storm_flow_cfs": 160.0,
            "base_flow_cfs": 118.3,
            "lost_fish_load_lb": 110.0,
            "atmospheric_load_lb": 230.0,
        }
    )
    result = compute_mass_balance(inputs, MassBalanceCoefficients.from_dataset(dataset))
    assert result.status == "complete" and result.lake.loss_rate_m_yr > 0
    assert result.stations["Collison"].status == "not_monitored"


def test_station_means_from_samples_expose_stale_annual_cells(dataset: RemediatedDataset) -> None:
    pasted = MassBalanceInputs.from_dataset(dataset, 2023).station_tp_ug_l
    sampled = MassBalanceInputs.from_dataset(dataset, 2023, "samples").station_tp_ug_l
    assert pasted["Vet's"] == pytest.approx(15.23, abs=0.01)
    assert sampled["Vet's"] < 13
    for year in (2024, 2025, 2026):  # recent years were pasted from the current samples
        pasted = MassBalanceInputs.from_dataset(dataset, year).station_tp_ug_l
        sampled = MassBalanceInputs.from_dataset(dataset, year, "samples").station_tp_ug_l
        assert sampled["USGS"] == pytest.approx(pasted["USGS"], rel=1e-9), year


# --- SOP 4.9 parcel screening --------------------------------------------------------------------


def test_unchanged_parcel_has_no_effect() -> None:
    impact = estimate_parcel_impact(10, "woods", "woods", 0, 50, 0, 0)
    assert impact.export_delta_lb_yr == 0 == impact.delta_lake_tp_ug_l
    assert impact.rating == "green"
    assert impact.septic_half_arrival_yr is None


def test_runoff_delta_uses_the_lake_models_unit_loads() -> None:
    # Lake TP Model!H206 and H202 (lb/acre/yr), times the adjustment in F194.
    impact = estimate_parcel_impact(100, "woods", "low-density", 35, 2000, 0, 0)
    expected = 100 * (0.0332921544471303 - 2.9255500591055303e-05) * 1.0039332362964382
    assert impact.runoff_delta_lb_yr == pytest.approx(expected, rel=1e-9)
    assert impact.export_delta_kg_yr == pytest.approx(expected * 0.45359237, rel=1e-9)
    buffered = estimate_parcel_impact(100, "woods", "low-density", 35, 2000, 0, 100)
    assert buffered.runoff_delta_lb_yr == pytest.approx(expected * (1 - 0.719), rel=1e-6)


def test_more_paving_means_more_export() -> None:
    exports = [
        estimate_parcel_impact(5, "woods", "low_density", pct, 1000, 0, 0).export_delta_lb_yr
        for pct in (5, 20, 50, 90)
    ]
    assert exports == sorted(exports) and exports[0] < exports[-1]


def test_septic_load_arrives_late_but_counts_in_full() -> None:
    impact = estimate_parcel_impact(1, "woods", "low_density", 20, 82.021, 1, 50)  # 25 m
    # 1.7 person-years a house, 1.21 lb each, a quarter lost in the unsaturated zone.
    assert impact.septic_load_lb_yr == pytest.approx(1.7 * 1.21 * 0.75)
    assert impact.septic_retardation == pytest.approx(170.94, abs=0.01)
    assert impact.septic_half_arrival_yr == pytest.approx(56, abs=2)
    fractions = [p.fraction_arriving for p in impact.septic_arrival_curve]
    assert fractions[0] == 0 and fractions == sorted(fractions) and fractions[-1] > 0.99
    assert 0 < impact.delta_lake_tp_2070_ug_l < impact.delta_lake_tp_ug_l
    assert impact.projected_lake_tp_ug_l == pytest.approx(8.52 + impact.delta_lake_tp_ug_l)


def test_parcel_response_agrees_with_the_lake_model() -> None:
    impact = estimate_parcel_impact(40, "woods", "medium_density", 50, 600, 30, 35)
    base = run_lake_tp_model().year(2030).modeled_tp_ug_l
    added = LakeTpScenario(external_load_lb=impact.export_delta_lb_yr)
    changed = run_lake_tp_model(scenario=added).year(2030).modeled_tp_ug_l
    assert impact.delta_lake_tp_ug_l == pytest.approx(changed - base, rel=1e-6)


@pytest.mark.parametrize(
    ("parcel", "rating", "reason"),
    [
        ((1, "woods", "low_density", 20, 1000, 0, 100), "green", "no screening limit"),
        ((1, "woods", "low_density", 20, 300, 1, 50), "amber", "amber limit"),
        ((1, "woods", "low_density", 20, 45, 1, 50), "red", "45 ft from water"),
        ((40, "woods", "medium_density", 50, 900, 30, 50), "red", "red limit"),
        ((10, "cropland", "woods", 0, 100, 0, 0), "green", "no screening limit"),
    ],
)
def test_triage(parcel: tuple, rating: str, reason: str) -> None:
    impact = estimate_parcel_impact(*parcel)
    assert impact.rating == rating
    assert any(reason in r for r in impact.reasons)
    assert impact.rationale.lower().startswith(rating)
    assert "not yet confirmed" in impact.rationale  # until someone checks the SOP text


def test_a_lake_within_its_goal_relaxes_the_rating() -> None:
    parcel = (30, "open_land", "low_density", 10, 1000, 0, 40)
    assert estimate_parcel_impact(*parcel).rating == "amber"
    assert estimate_parcel_impact(*parcel, baseline_lake_tp_ug_l=7.0).rating == "green"


def test_confirmed_thresholds_drop_the_caveat() -> None:
    limits = TriageThresholds(confirmed_against_sop=True)
    impact = estimate_parcel_impact(1, "woods", "woods", 0, 100, 0, 0, thresholds=limits)
    assert "not yet confirmed" not in impact.rationale


@pytest.mark.parametrize(
    "bad",
    [
        (-1, "woods", "low_density", 20, 100, 0, 0),
        (1, "swamp", "low_density", 20, 100, 0, 0),
        (1, "woods", "low_density", 120, 100, 0, 0),
        (1, "woods", "low_density", 20, float("nan"), 0, 0),
        (1, "woods", "low_density", 20, 100, -2, 0),
    ],
)
def test_invalid_parcels_are_refused(bad: tuple) -> None:
    with pytest.raises(ValueError):
        estimate_parcel_impact(*bad)
