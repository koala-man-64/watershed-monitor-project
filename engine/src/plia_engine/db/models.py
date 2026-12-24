"""The canonical store: 9 WQX 3.0 core tables and 11 local extension tables.

Mirrors both ERDs in nmwc/docs/system-design.md section 4. Columns beyond the ERDs exist
only where a WQX submission or a design invariant needs them:

* ``activity.activity_identifier``: WQX requires a stable activity ID per organization.
* ``activity.activity_relative_depth``: without it, surface, mid and bottom samples from the
  same day are indistinguishable.
* ``activity.hydrologic_event``: keeps storm samples separable from routine ones.
* ``result.result_value_type``: separates measured values from calculated ones, such as the
  volume-weighted lake phosphorus.
* ``threshold.unit_id``: a limit of 8.0 means nothing without a unit.
* ``import_batch.file_sha256`` and the approve/publish columns: every mutation records identity.

Models declare foreign keys but no ``relationship()``; flush parents before children.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from geoalchemy2 import Geometry
from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    Numeric,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

REVIEW_STATES = ("staged", "approved", "published")
VISIBILITIES = ("public", "partner_only", "embargoed")
BATCH_STATUSES = ("staged", "accepted", "rejected")
MATCH_STATUSES = ("auto_matched", "confirmed", "needs_review")
VOCAB_DOMAINS = ("characteristic", "unit", "method", "taxon", "detection_condition")
MEMBER_STATUSES = ("invited", "active", "disabled")
RESULT_VALUE_TYPES = ("Actual", "Calculated", "Estimated")

SRID_WGS84 = 4326

#: Every station in scope is in the Eastern time zone.
LOCAL_TZ = ZoneInfo("America/Detroit")


def local_midnight(day: dt.date) -> dt.datetime:
    """Timestamp for a sample whose source gives a date but no time of day."""
    return dt.datetime.combine(day, dt.time.min, tzinfo=LOCAL_TZ)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class UtcDateTime(TypeDecorator[dt.datetime]):
    """Timezone-aware timestamp. SQLite has no such type, so it stores naive UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: dt.datetime | None, dialect: Any) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; attach a timezone before storing it")
        value = value.astimezone(dt.UTC)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value: dt.datetime | None, dialect: Any) -> dt.datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


class ExactNumeric(TypeDecorator[float]):
    """NUMERIC that round-trips Python floats exactly.

    PostgreSQL keeps only 15 significant digits when it casts float8 to numeric, which would
    alter source values such as 11.471160190911505. Binding the float's repr avoids the cast.
    """

    impl = Numeric(asdecimal=False)
    cache_ok = True

    def process_bind_param(self, value: float | None, dialect: Any) -> float | Decimal | None:
        if value is None:
            return None
        number = float(value)
        return number if dialect.name == "sqlite" else Decimal(repr(number))

    def process_result_value(self, value: Any, dialect: Any) -> float | None:
        # SQLite's NUMERIC affinity hands 8.0 back as the integer 8, which would bake differently.
        return None if value is None else float(value)


class _PostgisWkt(Geometry):
    """PostGIS geometry read back as WKT text instead of a WKBElement."""

    as_binary = "ST_AsText"
    cache_ok = True

    def result_processor(self, dialect: Any, coltype: Any) -> None:
        return None


class WktGeometry(TypeDecorator[str]):
    """WGS84 geometry exchanged as WKT: native PostGIS on PostgreSQL, plain text on SQLite."""

    impl = Text
    cache_ok = True
    #: Read by GeoAlchemy2's create_all hook. The GiST indexes are declared on the tables instead,
    #: so that the migration and the models agree.
    spatial_index = False

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect is None:
            # The same hook asks without a dialect.
            return Text()
        if dialect.name == "postgresql":
            return dialect.type_descriptor(_PostgisWkt(srid=SRID_WGS84, spatial_index=False))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
        if value is None or dialect.name != "postgresql" or value.upper().startswith("SRID="):
            return value
        return f"SRID={SRID_WGS84};{value}"


JsonDocument = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
    type_annotation_map = {
        str: Text,
        float: ExactNumeric,
        dt.datetime: UtcDateTime,
        dict[str, Any]: JsonDocument,
    }

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4, sort_order=-1)


def _one_of(column: str, allowed: tuple[str, ...]) -> CheckConstraint:
    values = ", ".join(f"'{value}'" for value in allowed)
    return CheckConstraint(f"{column} IN ({values})", name=column)


def _fk(target: str, *, nullable: bool = False) -> Any:
    return mapped_column(ForeignKey(target), nullable=nullable, index=True)


# --- WQX 3.0 core -----------------------------------------------------------------------------


class Organization(Base):
    __tablename__ = "organization"

    org_identifier: Mapped[str] = mapped_column(unique=True)
    org_name: Mapped[str]
    org_type: Mapped[str | None]


class Project(Base):
    __tablename__ = "project"
    __table_args__ = (UniqueConstraint("organization_id", "project_identifier"),)

    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    project_identifier: Mapped[str]
    project_name: Mapped[str]
    description: Mapped[str | None]


class MonitoringLocation(Base):
    __tablename__ = "monitoring_location"
    __table_args__ = (
        UniqueConstraint("organization_id", "location_identifier"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude"),
    )

    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    waterbody_id: Mapped[uuid.UUID] = _fk("waterbody.id")
    location_identifier: Mapped[str]
    location_name: Mapped[str]
    location_type: Mapped[str]
    #: Null until surveyed. WQX needs coordinates, so a null blocks EPA submission.
    latitude: Mapped[float | None]
    longitude: Mapped[float | None]


class Activity(Base):
    __tablename__ = "activity"
    __table_args__ = (
        UniqueConstraint("project_id", "activity_identifier"),
        CheckConstraint("parent_activity_id <> id", name="not_own_parent"),
    )

    project_id: Mapped[uuid.UUID] = _fk("project.id")
    monitoring_location_id: Mapped[uuid.UUID] = _fk("monitoring_location.id")
    #: Links a QC blank or duplicate to the sampling event it checks.
    parent_activity_id: Mapped[uuid.UUID | None] = _fk("activity.id", nullable=True)
    activity_identifier: Mapped[str]
    activity_type: Mapped[str]
    #: Local midnight means the source recorded no time of day; see ``local_midnight``.
    start_datetime: Mapped[dt.datetime] = mapped_column(index=True)
    activity_relative_depth: Mapped[str | None]
    hydrologic_event: Mapped[str | None]
    qapp_fingerprint: Mapped[str | None]


class Characteristic(Base):
    __tablename__ = "characteristic"
    __table_args__ = (
        # NULLs are distinct in a plain unique constraint, which would admit duplicate rows for
        # characteristics that have no sample fraction.
        Index(
            "uq_characteristic_name_fraction",
            "characteristic_name",
            text("coalesce(sample_fraction, '')"),
            unique=True,
        ),
    )

    characteristic_name: Mapped[str]
    sample_fraction: Mapped[str | None]
    characteristic_group: Mapped[str]


class Unit(Base):
    __tablename__ = "unit"

    unit_code: Mapped[str] = mapped_column(unique=True)
    description: Mapped[str | None]


class Method(Base):
    __tablename__ = "method"
    __table_args__ = (UniqueConstraint("method_context", "method_identifier"),)

    method_identifier: Mapped[str]
    method_context: Mapped[str]
    method_name: Mapped[str]
    grandfathered: Mapped[bool] = mapped_column(default=False)


class Taxon(Base):
    __tablename__ = "taxon"

    taxon_name: Mapped[str] = mapped_column(unique=True)
    taxon_rank: Mapped[str | None]


class Result(Base):
    __tablename__ = "result"
    __table_args__ = (
        _one_of("review_state", REVIEW_STATES),
        _one_of("visibility", VISIBILITIES),
        _one_of("result_value_type", RESULT_VALUE_TYPES),
        CheckConstraint(
            "result_value IS NOT NULL OR result_value_text IS NOT NULL"
            " OR detection_condition IS NOT NULL",
            name="has_observation",
        ),
        CheckConstraint("result_depth_m >= 0", name="result_depth_m"),
        UniqueConstraint("import_batch_id", "source_record_id"),
        # The PLIA workbook is cumulative, so next year's file repeats all of history. This stops
        # a second batch from publishing the same source cell again and doubling every series.
        Index(
            "uq_result_published_source_record",
            "source_system",
            "source_record_id",
            unique=True,
            postgresql_where=text("review_state = 'published'"),
            sqlite_where=text("review_state = 'published'"),
        ),
        Index("ix_result_publication", "review_state", "visibility"),
    )

    activity_id: Mapped[uuid.UUID] = _fk("activity.id")
    characteristic_id: Mapped[uuid.UUID] = _fk("characteristic.id")
    unit_id: Mapped[uuid.UUID | None] = _fk("unit.id", nullable=True)
    method_id: Mapped[uuid.UUID] = _fk("method.id")
    import_batch_id: Mapped[uuid.UUID] = _fk("import_batch.id")
    subject_taxon_id: Mapped[uuid.UUID | None] = _fk("taxon.id", nullable=True)
    #: Censored triple: text as received, canonical number, detection condition. A non-detect has
    #: no number, so it can never be read as zero or as its own detection limit.
    result_value_text: Mapped[str | None]
    result_value: Mapped[float | None]
    detection_condition: Mapped[str | None]
    result_value_type: Mapped[str] = mapped_column(default="Actual", server_default="Actual")
    result_depth_m: Mapped[float | None]
    review_state: Mapped[str] = mapped_column(default="staged", server_default="staged")
    visibility: Mapped[str] = mapped_column(default="public", server_default="public")
    source_system: Mapped[str]
    source_record_id: Mapped[str]


# --- Local extensions -------------------------------------------------------------------------


class Waterbody(Base):
    __tablename__ = "waterbody"
    __table_args__ = (Index("ix_waterbody_geom", "geom", postgresql_using="gist"),)

    waterbody_name: Mapped[str]
    waterbody_type: Mapped[str]
    county: Mapped[str | None]
    huc_code: Mapped[str | None]
    geom: Mapped[str | None] = mapped_column(WktGeometry)
    public_slug: Mapped[str] = mapped_column(unique=True)


class LocationAlias(Base):
    __tablename__ = "location_alias"
    __table_args__ = (
        UniqueConstraint("source_system", "alias_text"),
        _one_of("match_status", MATCH_STATUSES),
        CheckConstraint(
            "match_status <> 'confirmed' OR adjudicated_by IS NOT NULL", name="confirmed_by"
        ),
    )

    monitoring_location_id: Mapped[uuid.UUID] = _fk("monitoring_location.id")
    source_system: Mapped[str]
    alias_text: Mapped[str]
    match_status: Mapped[str]
    adjudicated_by: Mapped[str | None]


class VocabAlias(Base):
    __tablename__ = "vocab_alias"
    __table_args__ = (
        UniqueConstraint("vocab_domain", "source_system", "source_term"),
        _one_of("vocab_domain", VOCAB_DOMAINS),
    )

    vocab_domain: Mapped[str]
    source_system: Mapped[str]
    source_term: Mapped[str]
    #: Points at the registry named by ``vocab_domain``, so it cannot carry a foreign key.
    canonical_id: Mapped[uuid.UUID]
    notes: Mapped[str | None]


class ImportBatch(Base):
    __tablename__ = "import_batch"
    __table_args__ = (
        _one_of("batch_status", BATCH_STATUSES),
        # One live batch per file; reject a bad load before loading the same file again.
        Index(
            "uq_import_batch_live_file",
            "organization_id",
            "file_sha256",
            unique=True,
            postgresql_where=text("batch_status <> 'rejected'"),
            sqlite_where=text("batch_status <> 'rejected'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    #: Null when a scheduled job ran the import.
    run_by: Mapped[uuid.UUID | None] = _fk("app_user.id", nullable=True)
    source_system: Mapped[str]
    source_dataset: Mapped[str]
    #: Null for native entry sessions, which have no source file.
    file_sha256: Mapped[str | None]
    imported_at: Mapped[dt.datetime] = mapped_column(default=utcnow)
    qc_report: Mapped[dict[str, Any]] = mapped_column(default=dict)
    batch_status: Mapped[str] = mapped_column(default="staged", server_default="staged")
    approved_by: Mapped[uuid.UUID | None] = _fk("app_user.id", nullable=True)
    approved_at: Mapped[dt.datetime | None]
    published_by: Mapped[uuid.UUID | None] = _fk("app_user.id", nullable=True)
    published_at: Mapped[dt.datetime | None]


class Document(Base):
    __tablename__ = "document"

    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    waterbody_id: Mapped[uuid.UUID | None] = _fk("waterbody.id", nullable=True)
    doc_type: Mapped[str]
    title: Mapped[str]
    egle_approval_status: Mapped[str | None]
    blob_path: Mapped[str]
    published_on: Mapped[dt.date | None]


class Threshold(Base):
    __tablename__ = "threshold"
    __table_args__ = (
        CheckConstraint("min_value IS NOT NULL OR max_value IS NOT NULL", name="has_bound"),
        CheckConstraint("min_value <= max_value", name="ordered_bounds"),
    )

    characteristic_id: Mapped[uuid.UUID] = _fk("characteristic.id")
    #: Null means a regional default that applies to every waterbody.
    waterbody_id: Mapped[uuid.UUID | None] = _fk("waterbody.id", nullable=True)
    unit_id: Mapped[uuid.UUID] = _fk("unit.id")
    min_value: Mapped[float | None]
    max_value: Mapped[float | None]
    status_label: Mapped[str]
    basis: Mapped[str]


class SiteAssessment(Base):
    __tablename__ = "site_assessment"
    __table_args__ = (Index("ix_site_assessment_geom", "geom", postgresql_using="gist"),)

    waterbody_id: Mapped[uuid.UUID] = _fk("waterbody.id")
    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    assessment_type: Mapped[str]
    assessed_on: Mapped[dt.date]
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    geom: Mapped[str | None] = mapped_column(WktGeometry)
    summary_score: Mapped[float | None]


class Correction(Base):
    __tablename__ = "correction"
    __table_args__ = (
        UniqueConstraint("result_id", "version"),
        CheckConstraint("version >= 1", name="version"),
    )

    result_id: Mapped[uuid.UUID] = _fk("result.id")
    #: Null when the import pipeline made the correction without a named operator.
    corrected_by: Mapped[uuid.UUID | None] = _fk("app_user.id", nullable=True)
    version: Mapped[int]
    corrected_at: Mapped[dt.datetime]
    prior_values: Mapped[dict[str, Any]]
    #: Published verbatim in the public correction log.
    reason: Mapped[str]
    rebake_done: Mapped[bool] = mapped_column(default=False)


class AppUser(Base):
    __tablename__ = "app_user"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)

    email: Mapped[str] = mapped_column(unique=True)
    display_name: Mapped[str | None]
    auth_provider: Mapped[str | None]
    last_login_at: Mapped[dt.datetime | None]


class Role(Base):
    __tablename__ = "role"

    role_name: Mapped[str] = mapped_column(unique=True)
    description: Mapped[str | None]


class OrgMembership(Base):
    __tablename__ = "org_membership"
    __table_args__ = (
        UniqueConstraint("app_user_id", "organization_id", "role_id"),
        _one_of("member_status", MEMBER_STATUSES),
    )

    app_user_id: Mapped[uuid.UUID] = _fk("app_user.id")
    organization_id: Mapped[uuid.UUID] = _fk("organization.id")
    role_id: Mapped[uuid.UUID] = _fk("role.id")
    member_status: Mapped[str] = mapped_column(default="invited", server_default="invited")
    granted_at: Mapped[dt.datetime] = mapped_column(default=utcnow)
