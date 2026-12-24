"""The one-way bake: governance, artifact content, integrity, and determinism."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import make_url, select, text, true
from sqlalchemy.orm import Session

from alembic import command
from plia_engine.bake import BakeError, bake, publication_gate
from plia_engine.bake.baker import attainment
from plia_engine.bake.cli import main
from plia_engine.bake.publication_gate import GovernanceViolation
from plia_engine.contracts import (
    BakedManifest,
    CorrectionLog,
    DefectEntry,
    LakeChemistryRecord,
    LakeProbeRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    StreamProbeRecord,
    WorkbookExtract,
)
from plia_engine.db.loader import (
    amend_result,
    approve_batch,
    load_remediated_dataset,
    publish_batch,
)
from plia_engine.db.models import (
    Activity,
    Base,
    Characteristic,
    Correction,
    ImportBatch,
    MonitoringLocation,
    Result,
    Threshold,
    Unit,
    Waterbody,
)
from plia_engine.db.seed import seed_reference_data
from plia_engine.db.session import create_db_engine
from plia_engine.stations import StationPosition

ENGINE_DIR = Path(__file__).resolve().parents[1]
ADMIN = "admin@example.org"
VERSION = "2026.12.04-p0"
GENERATED = dt.datetime(2026, 12, 10, 15, tzinfo=dt.UTC)

# Copied from the header of a live WQX 3.0 download, https://www.waterqualitydata.us/wqx3/
# (dataProfile=fullPhysChem), limited to the columns this store can fill.
WQX3_HEADER = [
    "Org_Identifier",
    "Org_FormalName",
    "Project_Identifier",
    "Project_Name",
    "Location_Identifier",
    "Location_Name",
    "Location_Type",
    "Location_Description",
    "Location_HUCEightDigitCode",
    "Location_Latitude",
    "Location_Longitude",
    "Location_HorzCoordReferenceSystemDatum",
    "Activity_ActivityIdentifier",
    "Activity_TypeCode",
    "Activity_Media",
    "Activity_StartDate",
    "Activity_StartTime",
    "Activity_StartTimeZone",
    "Activity_ActivityRelativeDepth",
    "Activity_HydrologicEvent",
    "Result_ResultDetectionCondition",
    "Result_Characteristic",
    "Result_SampleFraction",
    "ResultDepthHeight_Measure",
    "ResultDepthHeight_MeasureUnit",
    "Result_MeasureIdentifier",
    "Result_Measure",
    "Result_MeasureUnit",
    "Result_MeasureStatusIdentifier",
    "Result_MeasureType",
    "ResultAnalyticalMethod_Identifier",
    "ResultAnalyticalMethod_IdentifierContext",
    "ResultAnalyticalMethod_Name",
]


# --- Fixtures ---------------------------------------------------------------------------------


def volume_weighted_tp(day: dt.date, value: float, row: int) -> LakeChemistryRecord:
    return LakeChemistryRecord(
        sample_date=day,
        parameter="vol_wt_tp",
        value=value,
        raw_value=repr(value),
        row_num=row,
        source_ref=f"Lake Chemistry!F{row}",
    )


def stream_tp(site: str, day: dt.date, value: float | None, cell: str, **extra: Any) -> Any:
    return StreamChemistryRecord(
        site=site,
        sample_date=day,
        tp_ug_l=value,
        raw_value=extra.pop("raw_value", repr(value)),
        row_num=int("".join(filter(str.isdigit, cell))),
        source_ref=f"Stream Chemistry!{cell}",
        **extra,
    )


def make_dataset(
    sha256: str = "a" * 64, *, entries: list[DefectEntry] | None = None, **extract: Any
) -> RemediatedDataset:
    if not extract:
        extract = {
            "lake_chemistry": [
                volume_weighted_tp(dt.date(2026, 1, 1), 7.0, 40),
                volume_weighted_tp(dt.date(2026, 1, 11), 9.0, 41),
            ],
            "lake_probe": [
                LakeProbeRecord(
                    sample_date=dt.date(2026, 1, 11),
                    depth_ft=depth,
                    do_mg_l=oxygen,
                    row_num=row,
                    source_ref=f"Lake Probe!B{row}:H{row}",
                )
                for depth, oxygen, row in ((0.0, 13.25, 50), (90.0, 1.75, 57))
            ],
            "stream_chemistry": [
                stream_tp("USGS", dt.date(2026, 1, 11), 14.7333, "R900"),
                stream_tp("Stone", dt.date(2026, 1, 11), None, "C521", raw_value="ND"),
            ],
            "stream_probe": [
                StreamProbeRecord(
                    site="Reynolds",
                    sample_date=dt.date(2026, 1, 11),
                    do_mg_l=10.21,
                    raw_do="1900-01-10T05:02:24",
                    row_num=40,
                    source_ref="Stream Probe!BJ40:BN40",
                )
            ],
        }
        entries = entries or [defect("DEF-01", "Stream Probe", ["BJ40:BN59"], action="repaired")]
    entries = entries or []
    return RemediatedDataset(
        extract=WorkbookExtract(
            source_filename=f"PLIA-{sha256[:4]}.xlsm",
            source_sha256=sha256,
            extracted_at=GENERATED,
            **extract,
        ),
        correction_log=CorrectionLog(
            dataset_version=VERSION,
            source_filename=f"PLIA-{sha256[:4]}.xlsm",
            source_sha256=sha256,
            generated_at=GENERATED,
            total_defects=len(entries),
            total_affected_records=len(entries),
            entries=entries,
        ),
    )


def defect(defect_id: str, sheet: str, cells: list[str], **changes: Any) -> DefectEntry:
    fields: dict[str, Any] = {
        "defect_id": defect_id,
        "title": f"{defect_id} title",
        "sheet": sheet,
        "cell_refs": cells,
        "severity": "medium",
        "action": "flagged",
        "affected_count": 1,
        "raw_sample": f"{defect_id} raw",
        "remediated_sample": f"{defect_id} fixed",
        "rationale": f"{defect_id} rationale",
    }
    return DefectEntry(**{**fields, **changes})


@contextmanager
def seeded_session(url: str = "sqlite://") -> Iterator[Session]:
    engine = create_db_engine(url)
    try:
        if engine.dialect.name == "sqlite":
            Base.metadata.create_all(engine)
        with Session(engine) as session:
            seed_reference_data(session, program_admin_email=ADMIN)
            yield session
    finally:
        engine.dispose()


@pytest.fixture
def session() -> Iterator[Session]:
    with seeded_session() as session:
        yield session


def load(session: Session, dataset: RemediatedDataset, *, until: str = "published") -> ImportBatch:
    batch = load_remediated_dataset(session, dataset, ADMIN)
    if until in ("approved", "published"):
        approve_batch(session, batch.id, ADMIN)
    if until == "published":
        publish_batch(session, batch.id, ADMIN)
    return batch


def files_under(out_dir: Path) -> dict[str, bytes]:
    return {
        path.relative_to(out_dir).as_posix(): path.read_bytes()
        for path in sorted(out_dir.rglob("*"))
        if path.is_file()
    }


def read_json(out_dir: Path, name: str) -> dict[str, Any]:
    (path,) = (out_dir / "assets").glob(f"{name}.*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(out_dir: Path, name: str) -> list[dict[str, str]]:
    (path,) = (out_dir / "assets").glob(f"{name}.*.csv")
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# --- Governance -------------------------------------------------------------------------------

DAY = dt.date(2026, 2, 3)
#: Each value is unique, so finding its digits anywhere in the output identifies the leak.
PUBLIC_VALUE = 61.60101
RESTRICTED = {
    ("staged", "public"): (71.70102, "Stone"),
    ("approved", "public"): (72.70203, "Haze"),
    ("published", "partner_only"): (73.70304, "Carter"),
    ("published", "embargoed"): (74.70405, "Collison"),
    ("staged", "embargoed"): (75.70506, "Burnt Mill"),
}


def _load_every_state(session: Session) -> None:
    """One public row, plus one row in each non-public state with a correction attached."""
    cells = iter(range(100, 200))
    load(
        session,
        make_dataset(
            "0" * 64,
            stream_chemistry=[stream_tp("USGS", DAY, PUBLIC_VALUE, f"R{next(cells)}")],
        ),
    )
    for index, ((state, visibility), (value, site)) in enumerate(RESTRICTED.items(), start=1):
        batch = load(
            session,
            make_dataset(
                f"{index}" * 64,
                stream_chemistry=[stream_tp(site, DAY, value, f"C{next(cells)}")],
                entries=[
                    defect("DEF-06", "Stream Chemistry", ["C1:C999"], raw_sample=f"SAMPLE {value}"),
                    defect("DEF-14", "Lake TP Model", ["Q46"], raw_sample=f"MODEL {value}"),
                ],
            ),
            until=state,
        )
        result = session.scalars(select(Result).filter_by(import_batch_id=batch.id)).one()
        assert result.review_state == state
        result.visibility = visibility
        session.add(
            Correction(
                result_id=result.id,
                version=1,
                corrected_at=GENERATED,
                prior_values={"result_value": value + 0.5},
                reason=f"REASON {value}",
            )
        )
    session.flush()


def _restricted_values() -> list[bytes]:
    """The measured value and its correction's prior value, for every restricted row."""
    return [repr(v + offset).encode() for v, _ in RESTRICTED.values() for offset in (0, 0.5)]


def _restricted_markers() -> list[bytes]:
    """Everything that would betray a restricted row: values, stations, and source files."""
    markers = _restricted_values()
    for index, (_, site) in enumerate(RESTRICTED.values(), start=1):
        markers += [
            f"PLIA-{site.replace(' ', '').upper()}".encode(),
            (f"{index}" * 64).encode(),
            f"PLIA-{index}{index}{index}{index}.xlsm".encode(),
        ]
    return markers


def test_only_published_public_rows_reach_any_file(session: Session, tmp_path: Path) -> None:
    _load_every_state(session)
    result = bake(session, tmp_path, VERSION)

    files = files_under(tmp_path)
    assert len(files) == 6  # one waterbody, summary, corrections, two CSVs, and the manifest
    leaks = [
        (name, marker)
        for name, content in files.items()
        for marker in _restricted_markers()
        if marker in content
    ]
    assert leaks == []
    assert result.manifest.published_result_count == 1
    for csv_name in ("results", "wqx3_results"):
        assert len(read_csv(tmp_path, csv_name)) == 1

    # The search works: the public row's value is found in every file that carries values.
    marker = repr(PUBLIC_VALUE).encode()
    carriers = {
        Path(name).name.split(".")[0] for name, content in files.items() if marker in content
    }
    assert carriers == {"waterbody_platte-river", "summary_latest", "results", "wqx3_results"}


@pytest.mark.parametrize("state", list(RESTRICTED), ids="-".join)
def test_each_restricted_state_alone_bakes_nothing(
    session: Session, tmp_path: Path, state: tuple[str, str]
) -> None:
    review_state, visibility = state
    batch = load(session, make_dataset(), until=review_state)
    session.execute(
        text("UPDATE result SET visibility = :v WHERE import_batch_id = :b"),
        {"v": visibility, "b": batch.id.hex},
    )
    with pytest.raises(BakeError, match="no published, public results"):
        bake(session, tmp_path, VERSION)
    assert files_under(tmp_path) == {}


def test_a_broken_filter_stops_the_bake(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If someone weakens the query, the row-level check refuses to write anything."""
    _load_every_state(session)
    monkeypatch.setattr(publication_gate, "IS_PUBLIC", true())
    with pytest.raises(GovernanceViolation):
        bake(session, tmp_path, VERSION)
    assert files_under(tmp_path) == {}


def test_embargoing_a_row_removes_files_that_already_showed_it(
    session: Session, tmp_path: Path
) -> None:
    load(session, make_dataset())
    bake(session, tmp_path, "v1")
    keep = tmp_path / "assets" / "notes.txt"
    keep.write_text("not ours", encoding="utf-8")
    secret = b"14.7333"
    assert any(secret in content for content in files_under(tmp_path).values())

    row = session.scalars(select(Result).where(Result.result_value == 14.7333)).one()
    row.visibility = "embargoed"
    session.flush()
    manifest = bake(session, tmp_path, "v2").manifest

    files = files_under(tmp_path)
    assert not any(secret in content for content in files.values())
    listed = {artifact.relative_path for artifact in manifest.artifacts}
    assert set(files) == {"manifest.json", "assets/notes.txt", *listed}


def test_correction_log_withholds_defects_that_touch_restricted_rows(
    session: Session, tmp_path: Path
) -> None:
    """An entry quotes raw cells, and a repair's reason quotes the entry's rationale."""
    sites = (("Stone", 41.1, "C41"), ("Haze", 42.2, "I41"))
    batch = load(
        session,
        make_dataset(
            stream_chemistry=[stream_tp(site, DAY, value, cell) for site, value, cell in sites],
            entries=[
                defect(
                    "DEF-02",
                    "Stream Chemistry",
                    ["C41", "I41"],
                    action="repaired",
                    raw_sample="Haze was 42.2",
                    rationale="Haze was 42.2",
                ),
                defect("DEF-14", "Lake TP Model", ["Q46"]),
            ],
        ),
    )
    before = bake(session, tmp_path / "open", VERSION)
    (log,) = read_json(tmp_path / "open", "correction_log")["workbook_corrections"]
    assert [entry["defect_id"] for entry in log["entries"]] == ["DEF-02", "DEF-14"]
    assert before.withheld_defect_ids == []

    haze = session.scalars(select(Result).where(Result.result_value == 42.2)).one()
    haze.visibility = "partner_only"
    session.flush()
    after = bake(session, tmp_path / "restricted", VERSION)

    # DEF-14 names no loaded row, so it could describe anything in the batch and is held too.
    assert after.withheld_defect_ids == ["DEF-02", "DEF-14"]
    log = read_json(tmp_path / "restricted", "correction_log")
    assert log["workbook_corrections"][0]["entries"] == []
    (correction,) = log["result_corrections"]
    assert correction["site"] == "PLIA-STONE"
    assert correction["reason"] == "DEF-02: corrected during workbook remediation"
    assert not any(b"42.2" in content for content in files_under(tmp_path / "restricted").values())
    assert batch.batch_status == "accepted"


def test_public_files_never_name_the_operator(session: Session, tmp_path: Path) -> None:
    load(session, make_dataset())
    result = session.scalars(select(Result).where(Result.result_value == 14.7333)).one()
    amend_result(session, result.id, actor_email=ADMIN, reason="Lab reissue", result_value=14.8)
    bake(session, tmp_path, VERSION)
    assert not any(b"admin@example.org" in content for content in files_under(tmp_path).values())


# --- Artifacts --------------------------------------------------------------------------------


@pytest.fixture
def baked(session: Session, tmp_path: Path) -> Path:
    load(session, make_dataset())
    bake(session, tmp_path, VERSION)
    return tmp_path


def test_manifest_describes_every_file_exactly(baked: Path) -> None:
    files = files_under(baked)
    manifest = BakedManifest.model_validate_json(files.pop("manifest.json"))
    assert {artifact.relative_path for artifact in manifest.artifacts} == set(files)
    for artifact in manifest.artifacts:
        content = files[artifact.relative_path]
        digest = hashlib.sha256(content).hexdigest()
        assert artifact.sha256 == digest
        assert artifact.byte_size == len(content)
        name, short_hash, extension = artifact.relative_path.removeprefix("assets/").split(".")
        assert (name, short_hash) == (artifact.name, digest[:8])
        assert artifact.content_type == {"json": "application/json", "csv": "text/csv"}[extension]

    counts = {artifact.name: artifact.record_count for artifact in manifest.artifacts}
    # 2 volume-weighted TP + 2 oxygen depths on the lake; 2 stream TP + 1 oxygen on the river.
    assert counts == {
        "waterbody_platte-lake": 4,
        "waterbody_platte-river": 3,
        "summary_latest": 5,
        "correction_log": 2,
        "results": 7,
        "wqx3_results": 7,
    }
    assert manifest.published_result_count == 7
    assert manifest.dataset_version == VERSION
    assert manifest.source_sha256 == "a" * 64
    assert [w["slug"] for w in manifest.waterbodies] == ["platte-lake", "platte-river"]
    assert {w["artifact"] for w in manifest.waterbodies} < set(files)


def test_wqx3_export_uses_epa_columns_and_vocabulary(baked: Path) -> None:
    rows = read_csv(baked, "wqx3_results")
    assert list(rows[0]) == WQX3_HEADER
    by_id = {row["Result_MeasureIdentifier"]: row for row in rows}

    gauge = by_id["Stream Chemistry!R900@USGS#tp_ug_l"]
    assert gauge["Result_Characteristic"] == "Phosphorus"
    assert gauge["Result_SampleFraction"] == "Total"
    assert (gauge["Result_Measure"], gauge["Result_MeasureUnit"]) == ("14.7333", "ug/L")
    assert gauge["Activity_StartDate"] == "2026-01-11"
    assert (gauge["Activity_StartTime"], gauge["Activity_StartTimeZone"]) == ("", "")
    assert gauge["Location_Type"] == "River/Stream"
    assert gauge["Location_Latitude"] == "44.6680551"
    assert gauge["Activity_TypeCode"] == "Sample-Routine"

    oxygen = by_id["Lake Probe!B57:H57@90ft#do_mg_l"]
    assert oxygen["Result_Characteristic"] == "Dissolved oxygen (DO)"
    assert oxygen["Activity_TypeCode"] == "Field Msr/Obs"
    assert (oxygen["ResultDepthHeight_Measure"], oxygen["ResultDepthHeight_MeasureUnit"]) == (
        "27.432",
        "m",
    )
    non_detect = by_id["Stream Chemistry!C521@Stone#tp_ug_l"]
    assert non_detect["Result_Measure"] == ""
    assert non_detect["Result_ResultDetectionCondition"] == "Not Detected"
    calculated = by_id["Lake Chemistry!F40#vol_wt_tp"]
    assert calculated["Result_MeasureType"] == "Calculated"


def test_wqx3_export_marks_positions_nobody_surveyed(session: Session, tmp_path: Path) -> None:
    load(session, make_dataset())
    typed = StationPosition(44.5, -86.1, "UNKWN", "Miscellaneous!I12:J12", "44 30.000, 86 6.000")
    positions = {
        "PLIA-USGS": StationPosition(44.6680551, -86.0348123, "NAD83", "USGS 04126740"),
        "PLIA-STONE": typed,
        "PLIA-REYNOLDS": typed._replace(doubt="it lies in the lake"),
    }
    surveyed = session.scalars(
        select(MonitoringLocation).filter_by(location_identifier="PLIA-LAKE")
    ).one()
    surveyed.latitude, surveyed.longitude = 44.69, -86.09
    positions["PLIA-LAKE"] = typed
    session.flush()
    bake(session, tmp_path, VERSION, positions=positions)

    located = {
        row["Location_Identifier"]: (
            row["Location_Latitude"],
            row["Location_Longitude"],
            row["Location_HorzCoordReferenceSystemDatum"],
            row["Location_Description"],
        )
        for row in read_csv(tmp_path, "wqx3_results")
    }
    assert located == {
        "PLIA-USGS": ("44.6680551", "-86.0348123", "NAD83", ""),
        "PLIA-STONE": (
            "44.5",
            "-86.1",
            "UNKWN",
            "Position typed in the PLIA workbook (Miscellaneous!I12:J12); not surveyed",
        ),
        "PLIA-REYNOLDS": (
            "",
            "",
            "",
            "Position left out: the PLIA workbook (Miscellaneous!I12:J12) types one, but it lies in "
            "the lake",
        ),
        "PLIA-LAKE": ("44.69", "-86.09", "", ""),  # the store's own position always wins
    }


def test_results_csv_carries_attribution_on_every_row(baked: Path) -> None:
    rows = read_csv(baked, "results")
    for row in rows:
        assert row["dataset_version"] == VERSION
        assert row["organization_name"] == "Platte Lake Improvement Association"
        assert (row["source_system"], row["source_dataset"]) == ("PLIA", "PLIA-aaaa.xlsm")
        assert row["source_file_sha256"] == "a" * 64
        assert row["source_record_id"] and row["method_identifier"]
        assert row["method_grandfathered"] == "true"
    # As text: SQLite hands whole numbers back as integers, which would print "7", not "7.0".
    values = {row["source_record_id"]: row["result_value"] for row in rows}
    assert values["Lake Chemistry!F40#vol_wt_tp"] == "7.0"
    repaired = [row for row in rows if row["correction_version"] != "0"]
    assert [row["site_identifier"] for row in repaired] == ["PLIA-REYNOLDS"]


def test_waterbody_json_feeds_a_chart_with_caveats(baked: Path) -> None:
    lake = read_json(baked, "waterbody_platte-lake")
    assert lake["organizations"][0]["name"] == "Platte Lake Improvement Association"
    assert all(method["grandfathered"] and method["caveat"] for method in lake["methods"])
    (limit,) = lake["thresholds"]
    assert (limit["max_value"], limit["unit"]) == (8.0, "ug/L")

    series = {item["characteristic"]: item for item in lake["series"]}
    assert series["Phosphorus"]["points"] == [
        {"date": "2026-01-01", "value": 7.0},
        {"date": "2026-01-11", "value": 9.0},
    ]
    assert series["Dissolved oxygen (DO)"]["points"] == [
        {"date": "2026-01-11", "value": 13.25, "depth_m": 0.0},
        {"date": "2026-01-11", "value": 1.75, "depth_m": 27.432},
    ]
    river = read_json(baked, "waterbody_platte-river")
    stone = next(item for item in river["series"] if item["site"] == "PLIA-STONE")
    assert stone["points"] == [
        {
            "date": "2026-01-11",
            "value": None,
            "detection_condition": "Not Detected",
            "value_text": "ND",
        }
    ]
    # The phosphorus limit applies to the lake, not its tributaries.
    assert river["thresholds"] == []


def test_a_waterbody_threshold_overrides_the_regional_default(
    session: Session, tmp_path: Path
) -> None:
    load(session, make_dataset())
    phosphorus = session.scalars(
        select(Characteristic).filter_by(characteristic_name="Phosphorus", sample_fraction="Total")
    ).one()
    session.add(
        Threshold(
            characteristic_id=phosphorus.id,
            unit_id=session.scalars(select(Unit.id).filter_by(unit_code="ug/L")).one(),
            max_value=20.0,
            status_label="good",
            basis="Regional default",
        )
    )
    session.flush()
    bake(session, tmp_path, VERSION)
    lake = read_json(tmp_path, "waterbody_platte-lake")["thresholds"]
    river = read_json(tmp_path, "waterbody_platte-river")["thresholds"]
    assert [t["max_value"] for t in lake] == [8.0]
    assert [t["max_value"] for t in river] == [20.0]


def test_qc_samples_stay_out_of_series_but_in_the_downloads(
    session: Session, tmp_path: Path
) -> None:
    """A field blank near zero must not count as a day of attainment."""
    load(session, make_dataset())
    blank = session.scalars(
        select(Activity)
        .join(MonitoringLocation, MonitoringLocation.id == Activity.monitoring_location_id)
        .join(Waterbody, Waterbody.id == MonitoringLocation.waterbody_id)
        .where(Waterbody.public_slug == "platte-lake", Activity.activity_type == "Sample-Routine")
        .order_by(Activity.start_datetime)
        .limit(1)
    ).one()
    blank.activity_type = "Quality Control Sample-Field Blank"
    session.flush()
    bake(session, tmp_path, VERSION)

    judgment = read_json(tmp_path, "summary_latest")["consent_judgment"]
    assert judgment["rolling_windows"][0]["sample_count"] == 1
    lake = read_json(tmp_path, "waterbody_platte-lake")
    assert sum(len(item["points"]) for item in lake["series"]) == 3
    assert len(read_csv(tmp_path, "results")) == 7


# --- Consent Judgment -------------------------------------------------------------------------


def test_attainment_counts_days_not_samples(baked: Path) -> None:
    """7.0 rising to 9.0 over ten days: 7.0, 7.2 ... 8.0 is six days at or below, five above."""
    judgment = read_json(baked, "summary_latest")["consent_judgment"]
    assert (judgment["limit"], judgment["unit"]) == (8.0, "ug/L")
    assert judgment["target_attainment_pct"] == 95.0
    assert judgment["latest"] == {"date": "2026-01-11", "value": 9.0, "exceeds_limit": True}
    (year,) = judgment["calendar_years"]
    assert (year["year"], year["days_in_period"]) == (2026, 365)
    assert (year["days_evaluated"], year["days_attained"]) == (11, 6)
    assert year["attainment_pct"] == 54.55
    assert not year["meets_target"]
    assert year["mean"] == 8.0
    assert [w["window_days"] for w in judgment["rolling_windows"]] == [365, 1095, 1825, 3650]


def test_attainment_splits_years_and_drops_days_outside_the_window() -> None:
    samples = [(dt.date(2024, 1, 1), 10.0), (dt.date(2025, 12, 31), 10.0)]
    samples += [(dt.date(2026, 1, 1), 5.0), (dt.date(2026, 12, 31), 5.0)]
    stats = attainment(samples, 8.0)
    assert [
        (y["year"], y["days_evaluated"], y["attainment_pct"]) for y in stats["calendar_years"]
    ] == [
        (2024, 366, 0.0),
        (2025, 365, 0.0),
        (2026, 365, 100.0),
    ]
    one_year, three_years, *_ = stats["rolling_windows"]
    assert (one_year["start_date"], one_year["attainment_pct"]) == ("2026-01-01", 100.0)
    assert one_year["meets_target"]
    assert (three_years["days_evaluated"], three_years["days_attained"]) == (1095, 365)


# --- Determinism and versioning ---------------------------------------------------------------


def test_repeated_bakes_are_byte_identical(session: Session, tmp_path: Path) -> None:
    load(session, make_dataset())
    bake(session, tmp_path / "one", VERSION)
    bake(session, tmp_path / "two", VERSION)
    first = files_under(tmp_path / "one")
    assert first == files_under(tmp_path / "two")
    bake(session, tmp_path / "one", VERSION)
    assert files_under(tmp_path / "one") == first


def test_a_rebuilt_database_bakes_the_same_assets(tmp_path: Path) -> None:
    """Row IDs and load times differ between the two databases; the public files must not."""
    for name in ("one", "two"):
        with seeded_session() as session:
            load(session, make_dataset())
            bake(session, tmp_path / name, VERSION)
    one, two = files_under(tmp_path / "one"), files_under(tmp_path / "two")
    one.pop("manifest.json"), two.pop("manifest.json")  # generated_at is the publish time
    assert one == two


def test_a_correction_needs_a_new_dataset_version(session: Session, tmp_path: Path) -> None:
    load(session, make_dataset())
    bake(session, tmp_path, "v1")
    before = files_under(tmp_path)
    result = session.scalars(select(Result).where(Result.result_value == 14.7333)).one()
    amend_result(session, result.id, actor_email=ADMIN, reason="Lab reissue", result_value=14.8)

    with pytest.raises(BakeError, match="already baked with different content"):
        bake(session, tmp_path, "v1")
    assert files_under(tmp_path) == before

    bake(session, tmp_path, "v2")
    amended = [
        item
        for item in read_json(tmp_path, "correction_log")["result_corrections"]
        if item["reason"] == "Lab reissue"
    ]
    assert len(amended) == 1
    assert amended[0]["version"] == 1
    assert amended[0]["prior_values"]["result_value"] == 14.7333
    assert amended[0]["current_value"] == 14.8


def test_an_empty_bake_must_be_deliberate(session: Session, tmp_path: Path) -> None:
    load(session, make_dataset())
    bake(session, tmp_path, "v1")
    session.execute(text("UPDATE result SET visibility = 'embargoed'"))
    with pytest.raises(BakeError):
        bake(session, tmp_path, "v2")
    manifest = bake(session, tmp_path, "v3", allow_empty=True).manifest
    assert manifest.published_result_count == 0
    assert read_csv(tmp_path, "results") == []


# --- Command line -----------------------------------------------------------------------------


def test_cli_bakes_and_marks_corrections_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    url = f"sqlite:///{(tmp_path / 'store.db').as_posix()}"
    with seeded_session(url) as session:
        load(session, make_dataset())
        held = session.scalars(select(Result).where(Result.result_value == 14.7333)).one()
        held.visibility = "embargoed"
        session.commit()
    monkeypatch.setenv("DATABASE_URL", url)
    arguments = ["--out-dir", str(tmp_path / "baked"), "--dataset-version", VERSION]

    assert main([*arguments, "--license", "CC-BY-4.0"]) == 0

    output = capsys.readouterr().out
    assert "Baked 6 results" in output
    assert "Held back 1 results" in output
    assert read_csv(tmp_path / "baked", "results")[0]["license"] == "CC-BY-4.0"
    with seeded_session(url) as session:
        assert set(session.scalars(select(Correction.rebake_done))) == {True}

    assert main(arguments) == 1  # same version, but without the license the content differs
    assert "Bake refused" in capsys.readouterr().err


# --- PostgreSQL -------------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get("PLIA_INTEGRATION_DATABASE_URL"),
    reason="PLIA_INTEGRATION_DATABASE_URL is not set",
)
def test_postgresql_and_sqlite_bake_the_same_assets(tmp_path: Path) -> None:
    server_url = os.environ["PLIA_INTEGRATION_DATABASE_URL"]
    name = f"plia_test_{uuid.uuid4().hex}"
    url = make_url(server_url).set(database=name).render_as_string(hide_password=False)
    server = create_db_engine(server_url, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        config = Config(ENGINE_DIR / "alembic.ini")
        config.attributes["database_url"] = url
        command.upgrade(config, "head")
        for dialect, database_url in (("postgresql", url), ("sqlite", "sqlite://")):
            with seeded_session(database_url) as session:
                _load_every_state(session)
                load(session, make_dataset("f" * 64))
                bake(session, tmp_path / dialect, VERSION)
    finally:
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        server.dispose()

    postgresql, sqlite = files_under(tmp_path / "postgresql"), files_under(tmp_path / "sqlite")
    leaks = [value for value in _restricted_values() for c in postgresql.values() if value in c]
    assert leaks == []
    postgresql.pop("manifest.json"), sqlite.pop("manifest.json")
    assert len(postgresql) == 6
    assert postgresql == sqlite
