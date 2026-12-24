"""The WQX 3.0 store: schema, reference data, loading, and the publication lifecycle."""

from __future__ import annotations

import datetime as dt
import os
import uuid
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import Engine, func, inspect, make_url, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alembic import command
from plia_engine.contracts import (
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
    LifecycleError,
    LoadError,
    NotAuthorizedError,
    amend_result,
    approve_batch,
    load_remediated_dataset,
    publish_batch,
    reject_batch,
)
from plia_engine.db.models import (
    Activity,
    AppUser,
    Base,
    Characteristic,
    Correction,
    ImportBatch,
    LocationAlias,
    Method,
    MonitoringLocation,
    Organization,
    Result,
    Role,
    Threshold,
    Unit,
    Waterbody,
    local_midnight,
)
from plia_engine.db.seed import grant_role, seed_reference_data
from plia_engine.db.session import create_db_engine, get_database_url

ENGINE_DIR = Path(__file__).resolve().parents[1]
ADMIN = "admin@example.org"
STEWARD = "steward@example.org"

# Transcribed from both ERDs in nmwc/docs/system-design.md section 4, not from the models.
ERD_COLUMNS = {
    "organization": "org_identifier org_name org_type",
    "project": "organization_id project_identifier project_name description",
    "monitoring_location": (
        "organization_id waterbody_id location_identifier location_name location_type"
        " latitude longitude"
    ),
    "activity": (
        "project_id monitoring_location_id parent_activity_id activity_type start_datetime"
        " qapp_fingerprint"
    ),
    "result": (
        "activity_id characteristic_id unit_id method_id import_batch_id subject_taxon_id"
        " result_value_text result_value detection_condition result_depth_m review_state"
        " visibility source_system source_record_id"
    ),
    "characteristic": "characteristic_name sample_fraction characteristic_group",
    "unit": "unit_code description",
    "method": "method_identifier method_context method_name grandfathered",
    "taxon": "taxon_name taxon_rank",
    "waterbody": "waterbody_name waterbody_type county huc_code geom public_slug",
    "location_alias": (
        "monitoring_location_id source_system alias_text match_status adjudicated_by"
    ),
    "vocab_alias": "vocab_domain source_system source_term canonical_id notes",
    "import_batch": (
        "organization_id run_by source_system source_dataset imported_at qc_report batch_status"
        " file_sha256"
    ),
    "document": (
        "organization_id waterbody_id doc_type title egle_approval_status blob_path published_on"
    ),
    "threshold": "characteristic_id waterbody_id min_value max_value status_label basis",
    "site_assessment": (
        "waterbody_id organization_id assessment_type assessed_on payload geom summary_score"
    ),
    "correction": "result_id corrected_by version corrected_at prior_values reason rebake_done",
    "app_user": "email display_name auth_provider last_login_at",
    "role": "role_name description",
    "org_membership": "app_user_id organization_id role_id member_status granted_at",
}


# --- Fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_db_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        seed_reference_data(session, program_admin_email=ADMIN)
        grant_role(session, STEWARD, "steward")
        session.commit()
        yield session


def make_dataset(sha256: str = "a" * 64, **extract: Any) -> RemediatedDataset:
    """A dataset shaped like the extractor's and remediator's real output."""
    day = dt.date(2026, 4, 15)
    extract.setdefault(
        "lake_chemistry",
        [
            LakeChemistryRecord(
                sample_date=day,
                parameter=parameter,
                depth_label=label,
                value=value,
                raw_value=str(value),
                row_num=40,
                source_ref=f"Lake Chemistry!{cell}",
            )
            for parameter, label, value, cell in (
                ("sur_tp", "Sur", 7.9, "C40"),
                ("mid_tp", "Mid (7.5-60)", 8.9, "D40"),
                ("bot_tp", "Bot (75-90)", 12.34, "E40"),
                ("vol_wt_tp", "Vol Wt TP", 8.836044657457002, "F40"),
                ("tdp", "Sur", 4.0833, "R40"),
                ("tdp", "Bot", 4.5467, "R41"),
                ("secchi_ft", "Sur", 18.0, "O40"),
            )
        ],
    )
    extract.setdefault(
        "lake_probe",
        [
            LakeProbeRecord(
                sample_date=day,
                depth_ft=7.5,
                temp_f=41.0,
                do_mg_l=12.1,
                orp_mv=210.0,
                ph=8.29,
                row_num=50,
                source_ref="Lake Probe!B50:H50",
            )
        ],
    )
    extract.setdefault(
        "stream_chemistry",
        [
            StreamChemistryRecord(
                site="Bilxer Creek",
                sample_date=day,
                raw_date="46127",
                raw_site="NewSite4",
                tp_ug_l=21.7871,
                raw_value="21.7871",
                row_num=40,
                source_ref="Stream Chemistry!AM40",
            ),
            StreamChemistryRecord(
                site="USGS",
                sample_date=day,
                tp_ug_l=31.5,
                raw_value="31.5",
                row_num=900,
                source_ref="Stream Chemistry!R900",
                is_storm=True,
            ),
        ],
    )
    extract.setdefault(
        "stream_probe",
        [
            StreamProbeRecord(
                site="Reynolds",
                sample_date=day,
                do_mg_l=10.21,
                raw_do="1900-01-10T05:02:24",
                temp_f=48.0,
                row_num=40,
                source_ref="Stream Probe!BJ40:BN40",
            )
        ],
    )
    quarantined = extract.pop("quarantined_records", [])
    entries = extract.pop(
        "entries",
        [
            _defect("DEF-01", "Stream Probe", ["BJ40:BN59"], "repaired"),
            _defect("DEF-02", "Stream Chemistry", ["AM40"], "repaired"),
            _defect("DEF-08", "Lake Probe", ["B50:H57"], "stripped"),
        ],
    )
    generated = dt.datetime(2026, 12, 10, 15, tzinfo=dt.UTC)
    return RemediatedDataset(
        extract=WorkbookExtract(
            source_filename="PLIA.xlsm", source_sha256=sha256, extracted_at=generated, **extract
        ),
        correction_log=CorrectionLog(
            dataset_version="2026.12.04-p0",
            source_filename="PLIA.xlsm",
            source_sha256=sha256,
            generated_at=generated,
            total_defects=len(entries),
            total_affected_records=len(entries),
            entries=entries,
        ),
        quarantined_records=quarantined,
    )


def _defect(defect_id: str, sheet: str, cells: list[str], action: str) -> DefectEntry:
    return DefectEntry(
        defect_id=defect_id,
        title=f"{defect_id} title",
        sheet=sheet,
        cell_refs=cells,
        severity="medium",
        action=action,
        affected_count=1,
        raw_sample="raw",
        remediated_sample="fixed",
        rationale="Because.",
    )


def results_by_id(session: Session) -> dict[str, tuple[Result, Activity]]:
    rows = session.execute(
        select(Result, Activity).join(Activity, Activity.id == Result.activity_id)
    )
    return {result.source_record_id: (result, activity) for result, activity in rows}


# --- Schema -----------------------------------------------------------------------------------


def test_schema_has_exactly_the_20_erd_tables_and_their_columns(engine: Engine) -> None:
    inspector = inspect(engine)
    assert len(ERD_COLUMNS) == 20
    assert set(inspector.get_table_names()) == set(ERD_COLUMNS)
    for table, expected in ERD_COLUMNS.items():
        columns = {column["name"] for column in inspector.get_columns(table)}
        missing = {"id", *expected.split()} - columns
        assert not missing, f"{table} lacks {missing}"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("review_state", "draft"),
        ("review_state", "Published"),
        ("visibility", "partner-only"),
        ("visibility", "secret"),
        ("result_value_type", "Guessed"),
        ("result_depth_m", -1.0),
    ],
)
def test_check_constraints_reject_invalid_values(
    session: Session, column: str, value: object
) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    with pytest.raises(IntegrityError, match="CHECK"):
        session.execute(text(f"UPDATE result SET {column} = :value"), {"value": value})


@pytest.mark.parametrize(
    "column", ["source_system", "source_record_id", "import_batch_id", "method_id", "activity_id"]
)
def test_result_provenance_is_mandatory(session: Session, column: str) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    with pytest.raises(IntegrityError, match="NOT NULL"):
        session.execute(text(f"UPDATE result SET {column} = NULL"))


@pytest.mark.parametrize(
    "column", ["activity_id", "characteristic_id", "method_id", "import_batch_id", "unit_id"]
)
def test_foreign_keys_reject_unknown_parents(session: Session, column: str) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    with pytest.raises(IntegrityError, match="FOREIGN KEY"):
        session.execute(text(f"UPDATE result SET {column} = :id"), {"id": uuid.uuid4().hex})


def test_a_result_must_hold_an_observation(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    with pytest.raises(IntegrityError, match="has_observation"):
        session.execute(
            text(
                "UPDATE result SET result_value = NULL, result_value_text = NULL,"
                " detection_condition = NULL"
            )
        )


def test_characteristics_without_a_fraction_are_still_unique(session: Session) -> None:
    session.add(Characteristic(characteristic_name="pH", characteristic_group="chemical"))
    with pytest.raises(IntegrityError, match="UNIQUE"):
        session.flush()


def test_a_qc_activity_links_to_its_parent_event(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    parent = session.scalars(select(Activity).limit(1)).one()
    blank = Activity(
        project_id=parent.project_id,
        monitoring_location_id=parent.monitoring_location_id,
        parent_activity_id=parent.id,
        activity_identifier="BLANK-1",
        activity_type="Quality Control Sample-Field Blank",
        start_datetime=parent.start_datetime,
    )
    session.add(blank)
    session.flush()
    blank.parent_activity_id = blank.id
    with pytest.raises(IntegrityError, match="not_own_parent"):
        session.flush()


def _schema(engine: Engine) -> dict[str, Any]:
    """Every reflected detail of the 20 tables, in a form that compares with ==."""
    inspector = inspect(engine)
    schema: dict[str, Any] = {}
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Skipped unsupported reflection")
        for table in ERD_COLUMNS:
            schema[table] = {
                "columns": {
                    c["name"]: (str(c["type"]), c["nullable"], c["default"])
                    for c in inspector.get_columns(table)
                },
                "primary_key": inspector.get_pk_constraint(table),
                "foreign_keys": {
                    fk["name"]: (fk["constrained_columns"], fk["referred_table"])
                    for fk in inspector.get_foreign_keys(table)
                },
                "unique": {
                    u["name"]: u["column_names"] for u in inspector.get_unique_constraints(table)
                },
                "checks": {c["name"]: c["sqltext"] for c in inspector.get_check_constraints(table)},
                "indexes": {
                    i["name"]: (
                        i["column_names"],
                        bool(i["unique"]),
                        {key: str(value) for key, value in i["dialect_options"].items()},
                    )
                    for i in inspector.get_indexes(table)
                },
            }
    if engine.dialect.name == "sqlite":
        # The inspector skips expression indexes on SQLite, so compare their SQL too.
        with engine.connect() as connection:
            schema["index_sql"] = set(
                connection.scalars(
                    text("SELECT sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")
                )
            )
    return schema


def _alembic_config(url: str) -> Config:
    config = Config(ENGINE_DIR / "alembic.ini")
    config.attributes["database_url"] = url
    return config


def test_migration_builds_the_same_schema_as_the_models(engine: Engine, tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'migrated.db').as_posix()}"
    command.upgrade(_alembic_config(url), "head")
    migrated = create_db_engine(url)
    try:
        assert _schema(migrated) == _schema(engine)
        command.downgrade(_alembic_config(url), "base")
        assert set(inspect(migrated).get_table_names()) == {"alembic_version"}
    finally:
        migrated.dispose()


# --- Types and session ------------------------------------------------------------------------


def test_timestamps_round_trip_with_a_timezone(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    session.expire_all()
    activity = session.scalars(select(Activity).limit(1)).one()
    # Midnight in Detroit is 04:00 UTC during daylight time and 05:00 UTC in winter.
    assert activity.start_datetime == dt.datetime(2026, 4, 15, 4, tzinfo=dt.UTC)
    assert local_midnight(dt.date(2026, 1, 15)).utcoffset() == dt.timedelta(hours=-5)


def test_naive_timestamps_are_refused(session: Session) -> None:
    user = session.scalars(select(AppUser).limit(1)).one()
    user.last_login_at = dt.datetime(2026, 1, 1)
    with pytest.raises(Exception, match="naive datetime"):
        session.flush()


def test_database_url_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        get_database_url()
    for scheme in ("postgres", "postgresql"):
        monkeypatch.setenv("DATABASE_URL", f"{scheme}://u:p@db.example/nmwc")
        assert create_db_engine().url.drivername == "postgresql+psycopg"


# --- Reference data ---------------------------------------------------------------------------


def test_seeding_twice_changes_nothing_and_keeps_curated_edits(session: Session) -> None:
    def counts() -> dict[str, int]:
        return {
            table.name: session.scalar(select(func.count()).select_from(table))
            for table in Base.metadata.sorted_tables
        }

    before = counts()
    stone = session.scalars(
        select(MonitoringLocation).filter_by(location_identifier="PLIA-STONE")
    ).one()
    stone.latitude = 44.7
    session.flush()

    seed_reference_data(session, program_admin_email=ADMIN.upper())

    assert counts() == before
    session.refresh(stone)
    assert stone.latitude == 44.7


def test_seeded_registries(session: Session) -> None:
    characteristics = {
        (c.characteristic_name, c.sample_fraction) for c in session.scalars(select(Characteristic))
    }
    # EPA domain names for the nine parameters PLIA measures, plus ORP from the lake probe.
    assert characteristics == {
        ("Phosphorus", "Total"),
        ("Phosphorus", "Dissolved"),
        ("Dissolved oxygen (DO)", None),
        ("Temperature, water", None),
        ("Depth, Secchi disk depth", None),
        ("Conductivity", None),
        ("pH", None),
        ("Nitrate", None),
        ("Chlorophyll a", None),
        ("Oxidation reduction potential (ORP)", None),
    }
    assert {"ug/L", "mg/L", "deg F", "ft", "uS/cm", "None"} <= set(
        session.scalars(select(Unit.unit_code))
    )
    assert set(session.scalars(select(Role.role_name))) == {
        "program_admin",
        "org_admin",
        "steward",
        "viewer",
    }
    assert all(session.scalars(select(Method.grandfathered)))
    assert set(session.scalars(select(Waterbody.public_slug))) == {"platte-lake", "platte-river"}

    stations = session.execute(
        select(MonitoringLocation.location_identifier, Waterbody.public_slug).join(
            Waterbody, Waterbody.id == MonitoringLocation.waterbody_id
        )
    ).all()
    assert sum(slug == "platte-river" for _, slug in stations) == 15
    assert [name for name, slug in stations if slug == "platte-lake"] == ["PLIA-LAKE"]

    limit = session.scalars(select(Threshold)).one()
    assert limit.max_value == 8.0
    assert session.get(Unit, limit.unit_id).unit_code == "ug/L"
    assert session.get(Waterbody, limit.waterbody_id).public_slug == "platte-lake"


@pytest.mark.parametrize(
    "workbook_name",
    # The 15 Stream Chemistry headers in the audited workbook, as the extractor reports them.
    [
        "Stone",
        "Vet's",
        "Haze",
        "Carter",
        "Pioneer",
        "USGS",
        "Ind Hill",
        "Dead",
        "Collison",
        "M 665",
        "Reynolds",
        "Burnt Mill",
        "Bilxer Creek",
        "New Site 5",
        "New Site 6",
        # Variants: the entry slot name, a curly apostrophe, stray spacing and case.
        "NewSite4",
        "Vet’s",
        " burnt  mill ",
    ],
)
def test_every_workbook_site_name_resolves(session: Session, workbook_name: str) -> None:
    record = StreamChemistryRecord(
        site=workbook_name, sample_date=dt.date(2026, 4, 15), tp_ug_l=9.5, row_num=41
    )
    batch = load_remediated_dataset(session, make_dataset(stream_chemistry=[record]), STEWARD)
    assert batch.qc_report["row_errors"] == []
    assert batch.qc_report["counts"]["Stream Chemistry"] == 1


def test_only_adjudicated_aliases_claim_confirmation(session: Session) -> None:
    confirmed = session.scalars(select(LocationAlias).filter_by(match_status="confirmed")).all()
    assert {alias.alias_text: "DEF-02" in alias.adjudicated_by for alias in confirmed} == {
        "NewSite4": True,
        "New Site 4": True,
        "Lake Ann Rd": False,  # settled by where the workbook files the lab's average
    }


# --- Loading ----------------------------------------------------------------------------------


def test_loading_stages_every_observation_with_provenance(session: Session) -> None:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)
    rows = results_by_id(session)

    # 7 lake chemistry values, 4 of 5 probe readings (conductivity is blank), 2 stream samples,
    # and 2 of 4 stream probe readings.
    assert len(rows) == 7 + 4 + 2 + 2
    assert batch.batch_status == "staged"
    assert batch.file_sha256 == "a" * 64
    assert session.get(AppUser, batch.run_by).email == STEWARD
    for result, _ in rows.values():
        assert (result.review_state, result.visibility) == ("staged", "public")
        assert result.source_system == "PLIA"
        assert result.import_batch_id == batch.id


def test_loaded_values_keep_their_meaning(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    session.expire_all()
    rows = results_by_id(session)

    volume_weighted, activity = rows["Lake Chemistry!F40#vol_wt_tp"]
    assert volume_weighted.result_value == 8.836044657457002
    assert volume_weighted.result_value_type == "Calculated"
    assert activity.activity_relative_depth == "Whole Column"

    depths = {
        key.partition("!")[2]: activity.activity_relative_depth
        for key, (_, activity) in rows.items()
        if key.startswith("Lake Chemistry!")
    }
    assert depths["C40#sur_tp"] == "Surface"
    assert depths["D40#mid_tp"] == "Midwater"
    assert depths["E40#bot_tp"] == "Bottom"
    # Same date and parameter, two depths: these must not collapse into one activity.
    assert (depths["R40#tdp"], depths["R41#tdp"]) == ("Surface", "Bottom")

    temperature, _ = rows["Lake Probe!B50:H50@7.5ft#temp_f"]
    assert temperature.result_depth_m == 2.286
    storm, activity = rows["Stream Chemistry!R900@USGS#tp_ug_l"]
    assert storm.result_value == 31.5
    assert activity.hydrologic_event == "Storm"


@pytest.mark.parametrize(
    ("raw", "value", "condition"),
    [
        ("ND", None, "Not Detected"),
        ("n.d.", 0.0, "Not Detected"),
        ("Non-detect", None, "Not Detected"),
        ("<2.0", 2.0, "Below Detection Limit"),
        ("BDL", None, "Below Detection Limit"),
    ],
)
def test_non_detects_never_become_numbers(
    session: Session, raw: str, value: float | None, condition: str
) -> None:
    record = StreamChemistryRecord(
        site="Stone", sample_date=dt.date(2026, 4, 15), tp_ug_l=value, raw_value=raw, row_num=41
    )
    load_remediated_dataset(session, make_dataset(stream_chemistry=[record]), STEWARD)
    result = session.scalars(
        select(Result).where(Result.source_record_id.contains("Stream Chemistry"))
    ).one()
    assert (result.result_value_text, result.result_value) == (raw, None)
    assert result.detection_condition == condition


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"site": "Atlantis"}, "unknown site"),
        ({"sample_date": None, "raw_date": "soon"}, "no usable sample date"),
        ({"tp_ug_l": None, "raw_value": "spilled"}, "not a finite number"),
        ({"tp_ug_l": float("nan")}, "not a finite number"),
    ],
)
def test_unloadable_rows_are_reported_not_dropped(
    session: Session, changes: dict[str, Any], reason: str
) -> None:
    fields = {"site": "Stone", "sample_date": dt.date(2026, 4, 15), "tp_ug_l": 9.5, "row_num": 41}
    record = StreamChemistryRecord(**{**fields, **changes})
    batch = load_remediated_dataset(session, make_dataset(stream_chemistry=[record]), STEWARD)
    (error,) = batch.qc_report["row_errors"]
    assert reason in error["reason"]
    assert "Stream Chemistry" not in batch.qc_report["counts"]


def test_quarantined_rows_are_held_out_of_the_batch(session: Session) -> None:
    """Both sites of a suspected paste duplicate stay unpublishable until BCD decides."""
    duplicate = 11.471160190911505
    records = [
        StreamChemistryRecord(
            site=site,
            sample_date=dt.date(2026, 12, 4),
            tp_ug_l=duplicate,
            raw_value=repr(duplicate),
            row_num=row,
            source_ref=f"Stream Chemistry!{cell}",
            flags=["quarantined_cross_site_duplicate"],
        )
        for site, row, cell in (("Stone", 521, "C521"), ("Burnt Mill", 60, "AJ60"))
    ]
    group = {
        "defect_id": "DEF-06",
        "records": [{"site": r.site, "source_ref": r.source_ref} for r in records],
    }
    clean = StreamChemistryRecord(
        site="Stone", sample_date=dt.date(2026, 5, 1), tp_ug_l=9.5, row_num=520
    )
    batch = load_remediated_dataset(
        session,
        make_dataset(
            stream_chemistry=[*records, clean],
            quarantined_records=[group],
            entries=[_defect("DEF-06", "Stream Chemistry", ["C521", "AJ60"], "flagged")],
        ),
        STEWARD,
    )
    assert batch.qc_report["counts"]["quarantined"] == 2
    assert batch.qc_report["counts"]["Stream Chemistry"] == 1
    assert len(batch.qc_report["quarantined_records"]) == 1
    assert not session.scalar(select(func.count()).where(Result.result_value == duplicate))


def test_repairs_become_corrections_on_the_right_reading(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    corrections = {
        record_id: correction
        for correction, record_id in session.execute(
            select(Correction, Result.source_record_id).join(
                Result, Result.id == Correction.result_id
            )
        )
    }
    # DEF-01 repaired only the oxygen value, not the temperature in the same row. DEF-08 stripped
    # empty cells and changed no reading.
    assert set(corrections) == {
        "Stream Probe!BJ40:BN40@Reynolds#do_mg_l",
        "Stream Chemistry!AM40@Bilxer Creek#tp_ug_l",
    }
    oxygen = corrections["Stream Probe!BJ40:BN40@Reynolds#do_mg_l"]
    assert oxygen.version == 1
    assert oxygen.prior_values["result_value_text"] == "1900-01-10T05:02:24"
    assert oxygen.reason.startswith("DEF-01")
    renamed = corrections["Stream Chemistry!AM40@Bilxer Creek#tp_ug_l"]
    assert renamed.prior_values["site_text"] == "NewSite4"
    assert renamed.prior_values["activity_start_date_text"] == "46127"


def test_the_same_source_cell_twice_is_an_error(session: Session) -> None:
    record = StreamChemistryRecord(
        site="Stone", sample_date=dt.date(2026, 4, 15), tp_ug_l=9.5, row_num=41
    )
    with pytest.raises(LoadError, match="twice"):
        load_remediated_dataset(session, make_dataset(stream_chemistry=[record, record]), STEWARD)


def test_loading_needs_reference_data(engine: Engine) -> None:
    with Session(engine) as empty, pytest.raises(LoadError, match="seed_reference_data"):
        load_remediated_dataset(empty, make_dataset())


# --- Lifecycle --------------------------------------------------------------------------------


def review_states(session: Session) -> set[str]:
    return set(session.scalars(select(Result.review_state)))


def test_staged_then_approved_then_published(session: Session) -> None:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)

    with pytest.raises(LifecycleError, match="status is 'staged'"):
        publish_batch(session, batch.id, ADMIN)
    assert review_states(session) == {"staged"}

    approve_batch(session, batch.id, ADMIN)
    assert review_states(session) == {"approved"}
    assert batch.batch_status == "accepted"
    with pytest.raises(LifecycleError):
        approve_batch(session, batch.id, ADMIN)

    publish_batch(session, str(batch.id), ADMIN)
    assert review_states(session) == {"published"}
    admin = session.scalars(select(AppUser).filter_by(email=ADMIN)).one()
    assert (batch.approved_by, batch.published_by) == (admin.id, admin.id)
    assert batch.approved_at <= batch.published_at
    with pytest.raises(LifecycleError):
        publish_batch(session, batch.id, ADMIN)


def test_a_batch_with_mixed_states_cannot_advance(session: Session) -> None:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)
    approve_batch(session, batch.id, ADMIN)
    session.scalars(select(Result).limit(1)).one().review_state = "staged"
    session.flush()
    with pytest.raises(LifecycleError, match="every row must be 'approved'"):
        publish_batch(session, batch.id, ADMIN)


@pytest.mark.parametrize("transition", [approve_batch, publish_batch])
@pytest.mark.parametrize("actor", [STEWARD, "stranger@example.org"])
def test_only_a_program_admin_can_approve_or_publish(
    session: Session, transition: Any, actor: str
) -> None:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)
    if transition is publish_batch:
        approve_batch(session, batch.id, ADMIN)
    before = review_states(session)
    with pytest.raises(NotAuthorizedError, match="program_admin"):
        transition(session, batch.id, actor)
    assert review_states(session) == before


def test_a_disabled_admin_loses_the_privilege(session: Session) -> None:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)
    grant_role(session, ADMIN, "program_admin").member_status = "disabled"
    session.flush()
    with pytest.raises(NotAuthorizedError):
        approve_batch(session, batch.id, ADMIN)


def test_viewers_and_strangers_cannot_load(session: Session) -> None:
    grant_role(session, "viewer@example.org", "viewer")
    for actor in ("viewer@example.org", "stranger@example.org"):
        with pytest.raises(NotAuthorizedError):
            load_remediated_dataset(session, make_dataset(), actor)


def test_a_file_loads_once_until_its_batch_is_rejected(session: Session) -> None:
    first = load_remediated_dataset(session, make_dataset(), STEWARD)
    with pytest.raises(LoadError, match="already loaded"):
        load_remediated_dataset(session, make_dataset(), STEWARD)

    approve_batch(session, first.id, ADMIN)
    reject_batch(session, first.id, ADMIN, "wrong file")
    assert review_states(session) == {"staged"}
    with pytest.raises(LifecycleError):
        approve_batch(session, first.id, ADMIN)

    second = load_remediated_dataset(session, make_dataset(), STEWARD)
    approve_batch(session, second.id, ADMIN)
    publish_batch(session, second.id, ADMIN)
    with pytest.raises(LifecycleError, match="already rejected or published"):
        reject_batch(session, second.id, ADMIN, "too late")


def test_a_newer_workbook_cannot_publish_the_same_history_again(session: Session) -> None:
    first = load_remediated_dataset(session, make_dataset("a" * 64), STEWARD)
    approve_batch(session, first.id, ADMIN)
    publish_batch(session, first.id, ADMIN)

    second = load_remediated_dataset(session, make_dataset("b" * 64), STEWARD)
    approve_batch(session, second.id, ADMIN)
    with pytest.raises(LifecycleError, match="15 source records .* already published"):
        publish_batch(session, second.id, ADMIN)
    # The database refuses too, for code that bypasses publish_batch.
    with pytest.raises(IntegrityError, match="UNIQUE"):
        session.execute(text("UPDATE result SET review_state = 'published'"))


# --- Corrections ------------------------------------------------------------------------------


@pytest.fixture
def published(session: Session) -> Result:
    batch = load_remediated_dataset(session, make_dataset(), STEWARD)
    approve_batch(session, batch.id, ADMIN)
    publish_batch(session, batch.id, ADMIN)
    return session.scalars(
        select(Result).where(Result.source_record_id.endswith("@Reynolds#do_mg_l"))
    ).one()


def test_amendments_are_versioned_and_keep_every_prior_value(
    session: Session, published: Result
) -> None:
    second = amend_result(
        session, published.id, actor_email=ADMIN, reason="Lab sheet says 10.3", result_value=10.3
    )
    third = amend_result(
        session,
        published.id,
        actor_email=ADMIN,
        reason="Below range",
        result_value=None,
        result_value_text="<0.5",
        detection_condition="Below Detection Limit",
    )
    # Version 1 is the DEF-01 repair made at load time.
    assert (second.version, third.version) == (2, 3)
    assert second.prior_values["result_value"] == 10.21
    assert third.prior_values["result_value"] == 10.3
    assert not second.rebake_done
    session.refresh(published)
    assert (published.result_value, published.result_value_text) == (None, "<0.5")
    assert published.review_state == "published"


def test_amendments_need_authority_a_reason_and_a_real_change(
    session: Session, published: Result
) -> None:
    def amend(actor: str = ADMIN, reason: str = "Typo", **changes: Any) -> None:
        amend_result(session, published.id, actor_email=actor, reason=reason, **changes)

    with pytest.raises(NotAuthorizedError):
        amend(STEWARD, result_value=1.0)
    with pytest.raises(ValueError, match="reason"):
        amend(reason=" ", result_value=1.0)
    with pytest.raises(ValueError, match="does not change"):
        amend(result_value=10.21)
    with pytest.raises(ValueError, match="changes must be"):
        amend(review_state="staged")
    assert session.scalar(select(func.count()).where(Correction.result_id == published.id)) == 1


def test_unpublished_results_are_not_amended(session: Session) -> None:
    load_remediated_dataset(session, make_dataset(), STEWARD)
    result = session.scalars(select(Result).limit(1)).one()
    with pytest.raises(LifecycleError, match="Only published"):
        amend_result(session, result.id, actor_email=ADMIN, reason="Typo", result_value=1.0)


# --- PostgreSQL + PostGIS ---------------------------------------------------------------------


@contextmanager
def temporary_database(server_url: str) -> Iterator[str]:
    """A new database on the server, so these tests never migrate or drop an existing one."""
    name = f"plia_test_{uuid.uuid4().hex}"
    admin = create_db_engine(server_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(server_url).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get("PLIA_INTEGRATION_DATABASE_URL"),
    reason="PLIA_INTEGRATION_DATABASE_URL is not set",
)
def test_migration_on_real_postgis() -> None:
    server_url = os.environ["PLIA_INTEGRATION_DATABASE_URL"]
    with temporary_database(server_url) as url, temporary_database(server_url) as model_url:
        command.upgrade(_alembic_config(url), "head")
        engine, from_models = create_db_engine(url), create_db_engine(model_url)
        try:
            with from_models.begin() as connection:
                connection.execute(text("CREATE EXTENSION postgis"))
            Base.metadata.create_all(from_models)
            assert _schema(engine) == _schema(from_models)

            with engine.connect() as connection:
                geometry = connection.execute(
                    text("SELECT f_table_name, srid FROM geometry_columns ORDER BY 1")
                ).all()
                jsonb = set(
                    connection.scalars(
                        text(
                            "SELECT table_name || '.' || column_name FROM information_schema.columns"
                            " WHERE table_schema = 'public' AND data_type = 'jsonb'"
                        )
                    )
                )
            assert geometry == [("site_assessment", 4326), ("waterbody", 4326)]
            assert jsonb == {
                "correction.prior_values",
                "import_batch.qc_report",
                "site_assessment.payload",
            }

            with Session(engine) as session:
                seed_reference_data(session, program_admin_email=ADMIN)
                lake = session.scalars(select(Waterbody).filter_by(public_slug="platte-lake")).one()
                lake.geom = "POLYGON((-86.2 44.6,-86.0 44.6,-86.0 44.7,-86.2 44.7,-86.2 44.6))"
                batch = load_remediated_dataset(session, make_dataset(), ADMIN)
                approve_batch(session, batch.id, ADMIN)
                publish_batch(session, batch.id, ADMIN)
                session.commit()
                session.expire_all()
                assert lake.geom.startswith("POLYGON((-86.2 44.6")
                srid = text("SELECT ST_SRID(geom) FROM waterbody WHERE geom IS NOT NULL")
                assert session.scalar(srid) == 4326
                value = session.scalar(
                    select(Result.result_value).where(
                        Result.source_record_id == "Lake Chemistry!F40#vol_wt_tp"
                    )
                )
                assert value == 8.836044657457002
                assert session.scalar(select(func.count()).select_from(ImportBatch)) == 1
                assert session.scalar(select(func.count()).select_from(Organization)) == 1
                with pytest.raises(IntegrityError, match="ck_result_visibility"):
                    session.execute(text("UPDATE result SET visibility = 'secret'"))

            command.downgrade(_alembic_config(url), "base")
            with engine.connect() as connection:
                left = set(inspect(connection).get_table_names()) & set(ERD_COLUMNS)
            assert left == set()
        finally:
            engine.dispose()
            from_models.dispose()
