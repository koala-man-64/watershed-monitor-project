"""Part 117 site audit, buffer distances, record requests and lake sensitivity.

Isolation distances are typed out here from MCL 324.11710(c), independently of the module's table.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from plia_engine.extract import extract_workbook
from plia_engine.models import LakeTpParameters, LakeTpScenario, observed_lake_tp, run_lake_tp_model
from plia_engine.remediate import remediate_workbook
from plia_engine.septage import (
    MapFeature,
    Part117Site,
    audit_site,
    build_foia_checklist,
    estimate_septage_load,
    evaluate_buffer_zones,
    run_septic_recalibration_sensitivity,
)
from plia_engine.septage.part117 import distance_ft

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"

# MCL 324.11710(c): surface application, injection.
STATUTE_FT = {
    "type_i_public_well": (2000, 2000),
    "type_iia_public_well": (2000, 2000),
    "type_iib_public_well": (800, 800),
    "type_iii_public_well": (800, 150),
    "private_drinking_well": (800, 150),
    "other_water_well": (800, 150),
    "home_or_commercial_building": (800, 150),
    "surface_water": (500, 150),
    "road_or_property_line": (200, 150),
}

LON, LAT = -86.0, 44.7
# One degree at 44.7 N on WGS 84: 111,126.3 m of latitude and 79,258.7 m of longitude.
FT_LAT, FT_LON = 111_126.3 / 0.3048, 79_258.7 / 0.3048


def at(east_ft: float, north_ft: float) -> list[float]:
    return [LON + east_ft / FT_LON, LAT + north_ft / FT_LAT]


def point(east_ft: float, north_ft: float) -> dict:
    return {"type": "Point", "coordinates": at(east_ft, north_ft)}


def polygon(*corners: tuple[float, float]) -> dict:
    ring = [at(*corner) for corner in corners]
    return {"type": "Polygon", "coordinates": [[*ring, ring[0]]]}


def line(*vertices: tuple[float, float]) -> dict:
    return {"type": "LineString", "coordinates": [at(*vertex) for vertex in vertices]}


FIELD = polygon((0, 0), (1000, 0), (1000, 1000), (0, 1000))


def site(**changes) -> Part117Site:
    values = {
        "site_id": "BZ-1",
        "county": "Benzie",
        "method": "surface",
        "geometry": FIELD,
        "acres": 20.0,
        "gallons_per_year": 100_000.0,
        "slope_pct": 3.0,
        "water_table_depth_in": 48.0,
        "soil_test_date": date(2025, 9, 1),
        "soil_test_method": "bray_p1",
        "last_application_date": date(2026, 5, 1),
        "applied_to_frozen_ground": False,
        "incorporated_within_hours": 4.0,
        "pathogen_treated": False,
    }
    return Part117Site(**(values | changes))


# --- distances -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("geometry", "expected"),
    [
        (point(1500, 500), 500),  # beside an edge
        (point(1300, 1400), 500),  # off a corner: 300-400-500 triangle
        (point(500, 500), 0),  # inside
        (line((1200, -5000), (1200, 5000)), 200),  # nearest point is not a vertex
        (line((-500, 500), (1500, 500)), 0),  # passes through without a vertex inside
        (polygon((2000, 0), (3000, 0), (3000, 1000), (2000, 1000)), 1000),
        (polygon((-5000, -5000), (5000, -5000), (5000, 5000), (-5000, 5000)), 0),  # surrounds
    ],
)
def test_distance_from_a_field(geometry: dict, expected: float) -> None:
    for measured in (distance_ft(FIELD, geometry), distance_ft(geometry, FIELD)):
        assert measured == pytest.approx(expected, rel=2e-3, abs=0.5)


def test_a_hole_in_a_polygon_is_outside() -> None:
    outer = [at(*c) for c in ((0, 0), (3000, 0), (3000, 3000), (0, 3000), (0, 0))]
    hole = [at(*c) for c in ((1000, 1000), (2000, 1000), (2000, 2000), (1000, 2000), (1000, 1000))]
    ring = {"type": "Polygon", "coordinates": [outer, hole]}
    assert distance_ft(point(1500, 1500), ring) == pytest.approx(500, rel=2e-3)
    assert distance_ft(point(500, 500), ring) == 0


def test_unsupported_geometry_is_refused() -> None:
    with pytest.raises(ValueError, match="GeometryCollection"):
        distance_ft(FIELD, {"type": "GeometryCollection", "coordinates": []})


# --- buffer zones --------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "column"), [("surface", 0), ("injection", 1)])
@pytest.mark.parametrize("kind", STATUTE_FT)
def test_isolation_distances_follow_the_statute(kind: str, method: str, column: int) -> None:
    required = STATUTE_FT[kind][column]

    def status(gap: float) -> str:
        feature = MapFeature(kind=kind, geometry=point(1000 + gap, 500))
        checks = evaluate_buffer_zones(site(method=method), [feature])
        [found] = [c for c in checks if c.kind == kind]
        assert found.required_ft == required
        assert found.margin_ft == pytest.approx(gap - required, abs=5)
        assert {c.status for c in checks if c.kind != kind} == {"unknown"}
        return found.status

    assert status(required + 10) == "pass"
    assert status(required - 10) == "fail"


def test_nearest_feature_decides() -> None:
    wells = [
        MapFeature(kind="private_drinking_well", name="far", geometry=point(3000, 500)),
        MapFeature(kind="private_drinking_well", name="near", geometry=point(1600, 500)),
    ]
    found = next(
        c for c in evaluate_buffer_zones(site(), wells) if c.kind == "private_drinking_well"
    )
    assert (found.nearest_name, found.status) == ("near", "fail")
    assert found.nearest_ft == pytest.approx(600, rel=2e-3)


# --- audit ---------------------------------------------------------------------------------------


def distant_features() -> list[MapFeature]:
    return [MapFeature(kind=kind, geometry=point(5000, 500)) for kind in STATUTE_FT]


def test_a_fully_documented_site_passes() -> None:
    audit = audit_site(site(), distant_features())
    assert audit.status == "pass" and audit.records_needed == []


def test_missing_records_are_unknown_never_a_pass() -> None:
    bare = Part117Site(site_id="GT-9", county="Grand Traverse", method="surface")
    audit = audit_site(bare)
    assert audit.status == "unknown"
    assert {c.status for c in audit.checks} == {"unknown"}
    assert {b.status for b in audit.buffers} == {"unknown"}
    assert len(audit.records_needed) == len(audit.checks) + len(STATUTE_FT)


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({"slope_pct": 6.1}, "slope"),
        ({"water_table_depth_in": 29.0}, "water_table"),
        ({"soil_test_date": date(2025, 4, 1)}, "soil_test"),  # 13 months old
        ({"soil_test_date": date(2026, 6, 1)}, "soil_test"),  # taken after the application
        ({"applied_to_frozen_ground": True}, "frozen_ground"),
        ({"incorporated_within_hours": 7.0}, "incorporation"),
    ],
)
def test_each_violation_fails_its_own_rule(change: dict, rule: str) -> None:
    audit = audit_site(site(**change), distant_features())
    assert audit.status == "fail"
    assert [c.rule for c in audit.checks if c.status == "fail"] == [rule]


def test_injection_has_its_own_limits() -> None:
    audit = audit_site(site(method="injection", slope_pct=11.0), distant_features())
    assert audit.status == "pass"
    assert not {"frozen_ground", "incorporation"} & {c.rule for c in audit.checks}
    assert audit_site(site(method="injection", slope_pct=13.0)).status == "fail"


@pytest.mark.parametrize(
    ("hours", "treated", "status"),
    [
        (None, True, "pass"),
        (30.0, True, "pass"),
        (30.0, None, "unknown"),
        (None, False, "unknown"),
        (30.0, False, "fail"),
    ],
)
def test_incorporation_or_treatment(hours: float | None, treated: bool | None, status: str) -> None:
    audit = audit_site(site(incorporated_within_hours=hours, pathogen_treated=treated))
    assert next(c.status for c in audit.checks if c.rule == "incorporation") == status


# --- load estimate -------------------------------------------------------------------------------


def test_load_estimate_arithmetic() -> None:
    estimate = estimate_septage_load(site(), delivery_fraction=0.1)
    # 100,000 gal * 3.785411784 L * 210 mg / 453,592.37 mg per lb
    applied = 100_000 * 3.785411784 * 210 / 453_592.37
    assert estimate.applied_p_lb_yr == pytest.approx(applied, rel=1e-6)
    assert estimate.applied_p_lb_per_acre_yr == pytest.approx(applied / 20, rel=1e-6)
    assert estimate.lake_load_lb_yr == pytest.approx(applied * 0.1, rel=1e-6)


def test_crops_cannot_remove_more_than_was_applied() -> None:
    estimate = estimate_septage_load(site(), 0.5, crop_removal_lb_per_acre=50)
    assert estimate.crop_removal_lb_yr == estimate.applied_p_lb_yr
    assert estimate.lake_load_lb_yr == 0


def test_load_needs_a_volume_and_a_sane_fraction() -> None:
    with pytest.raises(ValueError, match="volume"):
        estimate_septage_load(site(gallons_per_year=None), 0.1)
    with pytest.raises(ValueError, match="delivery_fraction"):
        estimate_septage_load(site(), 1.5)
    with pytest.raises(ValueError, match="acreage"):
        estimate_septage_load(site(acres=None), 0.1, crop_removal_lb_per_acre=5)


# --- FOIA checklist ------------------------------------------------------------------------------


def test_checklist_covers_each_county_once() -> None:
    items = build_foia_checklist()
    assert {i.county for i in items} == {"Benzie", "Grand Traverse", "Leelanau"}
    assert len({(i.county, i.record) for i in items}) == len(items) == 24
    assert all(i.citation.startswith("MCL 324.117") and i.why for i in items)
    offices = {i.county: i.request_from[1] for i in items}
    assert offices["Benzie"] == offices["Leelanau"] != offices["Grand Traverse"]
    assert {i.county for i in build_foia_checklist(["Benzie"])} == {"Benzie"}


# --- lake sensitivity ----------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sensitivity():
    return run_septic_recalibration_sensitivity(LakeTpParameters(), [0, 50, 150, 300, 500])


def test_sensitivity_moves_the_whole_trajectory(sensitivity) -> None:
    per_lb = LakeTpParameters().tp_per_lb()
    assert [s.septage_load_lb_yr for s in sensitivity.scenarios] == [0, 50, 150, 300, 500]
    for scenario in sensitivity.scenarios:
        assert [p.year for p in scenario.trajectory] == list(range(2026, 2071))
        for p in scenario.trajectory:
            assert p.delta_tp_ug_l == pytest.approx(scenario.septage_load_lb_yr * per_lb, abs=1e-12)
    json.dumps(sensitivity.model_dump(mode="json"), allow_nan=False)


def test_no_septage_is_the_model_itself(sensitivity) -> None:
    model = run_lake_tp_model()
    zero = sensitivity.scenarios[0]
    assert all(
        p.modeled_tp_ug_l == model.year(p.year).modeled_tp_ug_l and p.delta_tp_ug_l == 0
        for p in zero.trajectory
    )


def test_more_septage_means_earlier_and_longer_exceedance(sensitivity) -> None:
    first = [s.first_year_above_standard for s in sensitivity.scenarios]
    within = [s.years_at_or_below_standard for s in sensitivity.scenarios]
    assert first == [2042, 2036, 2027, 2026, 2026]
    assert within == [16, 10, 1, 0, 0]


def test_headroom_is_the_load_that_reaches_the_standard(sensitivity) -> None:
    load = sensitivity.headroom_lb_yr[2026]
    assert 150 < load < 155
    model = run_lake_tp_model(scenario=LakeTpScenario(external_load_lb=load))
    assert model.year(2026).modeled_tp_ug_l == pytest.approx(8.0)
    assert sensitivity.headroom_lb_yr[2070] < 0  # already above without any septage


def test_a_hidden_load_would_bias_the_settling_rate(sensitivity) -> None:
    rates = [s.recalibrated_loss_rate_m_yr for s in sensitivity.scenarios]
    assert rates == sorted(rates) and rates[-1] - rates[0] > 2
    baseline = run_lake_tp_model().calibration.sse
    for scenario in sensitivity.scenarios:
        # Refitting absorbs the load, so the record alone cannot reveal it.
        assert scenario.recalibrated_sse < baseline
        assert scenario.recalibrated_sse == pytest.approx(
            sensitivity.scenarios[0].recalibrated_sse, rel=0.01
        )


def test_sensitivity_refuses_bad_input() -> None:
    with pytest.raises(ValueError, match="0 or more"):
        run_septic_recalibration_sensitivity(septage_load_scenarios_lb=[-1])
    with pytest.raises(ValueError, match="external load"):
        run_septic_recalibration_sensitivity(base_scenario=LakeTpScenario(external_load_lb=10))


def test_sensitivity_on_the_workbook_record(sensitivity) -> None:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    local = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else local
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run workbook parity")
    dataset = remediate_workbook(
        extract_workbook(path, extracted_at=datetime(2026, 12, 24, tzinfo=UTC))
    )
    fresh = run_septic_recalibration_sensitivity(
        LakeTpParameters.from_dataset(dataset), observed=observed_lake_tp(dataset)
    )
    for expected, actual in zip(sensitivity.scenarios, fresh.scenarios, strict=True):
        assert actual.trajectory[-1].modeled_tp_ug_l == pytest.approx(
            expected.trajectory[-1].modeled_tp_ug_l, rel=1e-9
        )
        assert actual.recalibrated_loss_rate_m_yr == pytest.approx(
            expected.recalibrated_loss_rate_m_yr, rel=1e-4
        )
