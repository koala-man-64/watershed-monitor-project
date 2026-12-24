"""WQX 3.0 core and local extension tables.

Revision ID: 0001_wqx3_initial
Revises:
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from geoalchemy2 import Geometry
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0001_wqx3_initial"
down_revision = None
branch_labels = None
depends_on = None

# Portable types, spelled out rather than imported so later model edits cannot change history.
TIMESTAMP = sa.DateTime(timezone=True)
JSON_DOCUMENT = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
GEOMETRY = sa.Text().with_variant(Geometry(srid=4326, spatial_index=False), "postgresql")

TABLES = (
    "app_user",
    "characteristic",
    "method",
    "organization",
    "role",
    "taxon",
    "unit",
    "vocab_alias",
    "waterbody",
    "document",
    "import_batch",
    "monitoring_location",
    "org_membership",
    "project",
    "site_assessment",
    "threshold",
    "activity",
    "location_alias",
    "result",
    "correction",
)


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS postgis")

    op.create_table(
        "app_user",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("auth_provider", sa.Text(), nullable=True),
        sa.Column("last_login_at", TIMESTAMP, nullable=True),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_app_user_email_lowercase")),
        sa.PrimaryKeyConstraint("id", name="pk_app_user"),
        sa.UniqueConstraint("email", name="uq_app_user_email"),
    )
    op.create_table(
        "characteristic",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("characteristic_name", sa.Text(), nullable=False),
        sa.Column("sample_fraction", sa.Text(), nullable=True),
        sa.Column("characteristic_group", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_characteristic"),
    )
    op.create_table(
        "method",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("method_identifier", sa.Text(), nullable=False),
        sa.Column("method_context", sa.Text(), nullable=False),
        sa.Column("method_name", sa.Text(), nullable=False),
        sa.Column("grandfathered", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_method"),
        sa.UniqueConstraint(
            "method_context", "method_identifier", name="uq_method_method_context_method_identifier"
        ),
    )
    op.create_table(
        "organization",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_identifier", sa.Text(), nullable=False),
        sa.Column("org_name", sa.Text(), nullable=False),
        sa.Column("org_type", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_organization"),
        sa.UniqueConstraint("org_identifier", name="uq_organization_org_identifier"),
    )
    op.create_table(
        "role",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("role_name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_role"),
        sa.UniqueConstraint("role_name", name="uq_role_role_name"),
    )
    op.create_table(
        "taxon",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("taxon_name", sa.Text(), nullable=False),
        sa.Column("taxon_rank", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_taxon"),
        sa.UniqueConstraint("taxon_name", name="uq_taxon_taxon_name"),
    )
    op.create_table(
        "unit",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("unit_code", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_unit"),
        sa.UniqueConstraint("unit_code", name="uq_unit_unit_code"),
    )
    op.create_table(
        "vocab_alias",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("vocab_domain", sa.Text(), nullable=False),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("source_term", sa.Text(), nullable=False),
        sa.Column("canonical_id", sa.Uuid(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "vocab_domain IN ('characteristic', 'unit', 'method', 'taxon', 'detection_condition')",
            name=op.f("ck_vocab_alias_vocab_domain"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_vocab_alias"),
        sa.UniqueConstraint(
            "vocab_domain",
            "source_system",
            "source_term",
            name="uq_vocab_alias_vocab_domain_source_system_source_term",
        ),
    )
    op.create_table(
        "waterbody",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("waterbody_name", sa.Text(), nullable=False),
        sa.Column("waterbody_type", sa.Text(), nullable=False),
        sa.Column("county", sa.Text(), nullable=True),
        sa.Column("huc_code", sa.Text(), nullable=True),
        sa.Column("geom", GEOMETRY, nullable=True),
        sa.Column("public_slug", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_waterbody"),
        sa.UniqueConstraint("public_slug", name="uq_waterbody_public_slug"),
    )
    op.create_index(
        "ix_waterbody_geom", "waterbody", ["geom"], unique=False, postgresql_using="gist"
    )
    op.create_table(
        "document",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("waterbody_id", sa.Uuid(), nullable=True),
        sa.Column("doc_type", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("egle_approval_status", sa.Text(), nullable=True),
        sa.Column("blob_path", sa.Text(), nullable=False),
        sa.Column("published_on", sa.Date(), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_document_organization_id"
        ),
        sa.ForeignKeyConstraint(
            ["waterbody_id"], ["waterbody.id"], name="fk_document_waterbody_id"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document"),
    )
    op.create_index("ix_document_organization_id", "document", ["organization_id"], unique=False)
    op.create_index("ix_document_waterbody_id", "document", ["waterbody_id"], unique=False)
    op.create_table(
        "import_batch",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("run_by", sa.Uuid(), nullable=True),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("source_dataset", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.Text(), nullable=True),
        sa.Column("imported_at", TIMESTAMP, nullable=False),
        sa.Column("qc_report", JSON_DOCUMENT, nullable=False),
        sa.Column("batch_status", sa.Text(), server_default="staged", nullable=False),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("approved_at", TIMESTAMP, nullable=True),
        sa.Column("published_by", sa.Uuid(), nullable=True),
        sa.Column("published_at", TIMESTAMP, nullable=True),
        sa.CheckConstraint(
            "batch_status IN ('staged', 'accepted', 'rejected')",
            name=op.f("ck_import_batch_batch_status"),
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"], ["app_user.id"], name="fk_import_batch_approved_by"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_import_batch_organization_id"
        ),
        sa.ForeignKeyConstraint(
            ["published_by"], ["app_user.id"], name="fk_import_batch_published_by"
        ),
        sa.ForeignKeyConstraint(["run_by"], ["app_user.id"], name="fk_import_batch_run_by"),
        sa.PrimaryKeyConstraint("id", name="pk_import_batch"),
    )
    op.create_index("ix_import_batch_approved_by", "import_batch", ["approved_by"], unique=False)
    op.create_index(
        "ix_import_batch_organization_id", "import_batch", ["organization_id"], unique=False
    )
    op.create_index("ix_import_batch_published_by", "import_batch", ["published_by"], unique=False)
    op.create_index("ix_import_batch_run_by", "import_batch", ["run_by"], unique=False)
    op.create_index(
        "uq_import_batch_live_file",
        "import_batch",
        ["organization_id", "file_sha256"],
        unique=True,
        postgresql_where=sa.text("batch_status <> 'rejected'"),
        sqlite_where=sa.text("batch_status <> 'rejected'"),
    )
    op.create_table(
        "monitoring_location",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("waterbody_id", sa.Uuid(), nullable=False),
        sa.Column("location_identifier", sa.Text(), nullable=False),
        sa.Column("location_name", sa.Text(), nullable=False),
        sa.Column("location_type", sa.Text(), nullable=False),
        sa.Column("latitude", sa.Numeric(), nullable=True),
        sa.Column("longitude", sa.Numeric(), nullable=True),
        sa.CheckConstraint(
            "latitude BETWEEN -90 AND 90", name=op.f("ck_monitoring_location_latitude")
        ),
        sa.CheckConstraint(
            "longitude BETWEEN -180 AND 180", name=op.f("ck_monitoring_location_longitude")
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_monitoring_location_organization_id"
        ),
        sa.ForeignKeyConstraint(
            ["waterbody_id"], ["waterbody.id"], name="fk_monitoring_location_waterbody_id"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_monitoring_location"),
        sa.UniqueConstraint(
            "organization_id",
            "location_identifier",
            name="uq_monitoring_location_organization_id_location_identifier",
        ),
    )
    op.create_index(
        "ix_monitoring_location_organization_id",
        "monitoring_location",
        ["organization_id"],
        unique=False,
    )
    op.create_index(
        "ix_monitoring_location_waterbody_id", "monitoring_location", ["waterbody_id"], unique=False
    )
    op.create_table(
        "org_membership",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("app_user_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("role_id", sa.Uuid(), nullable=False),
        sa.Column("member_status", sa.Text(), server_default="invited", nullable=False),
        sa.Column("granted_at", TIMESTAMP, nullable=False),
        sa.CheckConstraint(
            "member_status IN ('invited', 'active', 'disabled')",
            name=op.f("ck_org_membership_member_status"),
        ),
        sa.ForeignKeyConstraint(
            ["app_user_id"], ["app_user.id"], name="fk_org_membership_app_user_id"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_org_membership_organization_id"
        ),
        sa.ForeignKeyConstraint(["role_id"], ["role.id"], name="fk_org_membership_role_id"),
        sa.PrimaryKeyConstraint("id", name="pk_org_membership"),
        sa.UniqueConstraint(
            "app_user_id",
            "organization_id",
            "role_id",
            name="uq_org_membership_app_user_id_organization_id_role_id",
        ),
    )
    op.create_index(
        "ix_org_membership_app_user_id", "org_membership", ["app_user_id"], unique=False
    )
    op.create_index(
        "ix_org_membership_organization_id", "org_membership", ["organization_id"], unique=False
    )
    op.create_index("ix_org_membership_role_id", "org_membership", ["role_id"], unique=False)
    op.create_table(
        "project",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("project_identifier", sa.Text(), nullable=False),
        sa.Column("project_name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_project_organization_id"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_project"),
        sa.UniqueConstraint(
            "organization_id",
            "project_identifier",
            name="uq_project_organization_id_project_identifier",
        ),
    )
    op.create_index("ix_project_organization_id", "project", ["organization_id"], unique=False)
    op.create_table(
        "site_assessment",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("waterbody_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("assessment_type", sa.Text(), nullable=False),
        sa.Column("assessed_on", sa.Date(), nullable=False),
        sa.Column("payload", JSON_DOCUMENT, nullable=False),
        sa.Column("geom", GEOMETRY, nullable=True),
        sa.Column("summary_score", sa.Numeric(), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organization.id"], name="fk_site_assessment_organization_id"
        ),
        sa.ForeignKeyConstraint(
            ["waterbody_id"], ["waterbody.id"], name="fk_site_assessment_waterbody_id"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_site_assessment"),
    )
    op.create_index(
        "ix_site_assessment_geom",
        "site_assessment",
        ["geom"],
        unique=False,
        postgresql_using="gist",
    )
    op.create_index(
        "ix_site_assessment_organization_id", "site_assessment", ["organization_id"], unique=False
    )
    op.create_index(
        "ix_site_assessment_waterbody_id", "site_assessment", ["waterbody_id"], unique=False
    )
    op.create_table(
        "threshold",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("characteristic_id", sa.Uuid(), nullable=False),
        sa.Column("waterbody_id", sa.Uuid(), nullable=True),
        sa.Column("unit_id", sa.Uuid(), nullable=False),
        sa.Column("min_value", sa.Numeric(), nullable=True),
        sa.Column("max_value", sa.Numeric(), nullable=True),
        sa.Column("status_label", sa.Text(), nullable=False),
        sa.Column("basis", sa.Text(), nullable=False),
        sa.CheckConstraint("min_value <= max_value", name=op.f("ck_threshold_ordered_bounds")),
        sa.CheckConstraint(
            "min_value IS NOT NULL OR max_value IS NOT NULL", name=op.f("ck_threshold_has_bound")
        ),
        sa.ForeignKeyConstraint(
            ["characteristic_id"], ["characteristic.id"], name="fk_threshold_characteristic_id"
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["unit.id"], name="fk_threshold_unit_id"),
        sa.ForeignKeyConstraint(
            ["waterbody_id"], ["waterbody.id"], name="fk_threshold_waterbody_id"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_threshold"),
    )
    op.create_index(
        "ix_threshold_characteristic_id", "threshold", ["characteristic_id"], unique=False
    )
    op.create_index("ix_threshold_unit_id", "threshold", ["unit_id"], unique=False)
    op.create_index("ix_threshold_waterbody_id", "threshold", ["waterbody_id"], unique=False)
    op.create_table(
        "activity",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("monitoring_location_id", sa.Uuid(), nullable=False),
        sa.Column("parent_activity_id", sa.Uuid(), nullable=True),
        sa.Column("activity_identifier", sa.Text(), nullable=False),
        sa.Column("activity_type", sa.Text(), nullable=False),
        sa.Column("start_datetime", TIMESTAMP, nullable=False),
        sa.Column("activity_relative_depth", sa.Text(), nullable=True),
        sa.Column("hydrologic_event", sa.Text(), nullable=True),
        sa.Column("qapp_fingerprint", sa.Text(), nullable=True),
        sa.CheckConstraint("parent_activity_id <> id", name=op.f("ck_activity_not_own_parent")),
        sa.ForeignKeyConstraint(
            ["monitoring_location_id"],
            ["monitoring_location.id"],
            name="fk_activity_monitoring_location_id",
        ),
        sa.ForeignKeyConstraint(
            ["parent_activity_id"], ["activity.id"], name="fk_activity_parent_activity_id"
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name="fk_activity_project_id"),
        sa.PrimaryKeyConstraint("id", name="pk_activity"),
        sa.UniqueConstraint(
            "project_id", "activity_identifier", name="uq_activity_project_id_activity_identifier"
        ),
    )
    op.create_index(
        "ix_activity_monitoring_location_id", "activity", ["monitoring_location_id"], unique=False
    )
    op.create_index(
        "ix_activity_parent_activity_id", "activity", ["parent_activity_id"], unique=False
    )
    op.create_index("ix_activity_project_id", "activity", ["project_id"], unique=False)
    op.create_index("ix_activity_start_datetime", "activity", ["start_datetime"], unique=False)
    op.create_table(
        "location_alias",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("monitoring_location_id", sa.Uuid(), nullable=False),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("alias_text", sa.Text(), nullable=False),
        sa.Column("match_status", sa.Text(), nullable=False),
        sa.Column("adjudicated_by", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "match_status <> 'confirmed' OR adjudicated_by IS NOT NULL",
            name=op.f("ck_location_alias_confirmed_by"),
        ),
        sa.CheckConstraint(
            "match_status IN ('auto_matched', 'confirmed', 'needs_review')",
            name=op.f("ck_location_alias_match_status"),
        ),
        sa.ForeignKeyConstraint(
            ["monitoring_location_id"],
            ["monitoring_location.id"],
            name="fk_location_alias_monitoring_location_id",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_location_alias"),
        sa.UniqueConstraint(
            "source_system", "alias_text", name="uq_location_alias_source_system_alias_text"
        ),
    )
    op.create_index(
        "ix_location_alias_monitoring_location_id",
        "location_alias",
        ["monitoring_location_id"],
        unique=False,
    )
    op.create_table(
        "result",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("characteristic_id", sa.Uuid(), nullable=False),
        sa.Column("unit_id", sa.Uuid(), nullable=True),
        sa.Column("method_id", sa.Uuid(), nullable=False),
        sa.Column("import_batch_id", sa.Uuid(), nullable=False),
        sa.Column("subject_taxon_id", sa.Uuid(), nullable=True),
        sa.Column("result_value_text", sa.Text(), nullable=True),
        sa.Column("result_value", sa.Numeric(), nullable=True),
        sa.Column("detection_condition", sa.Text(), nullable=True),
        sa.Column("result_value_type", sa.Text(), server_default="Actual", nullable=False),
        sa.Column("result_depth_m", sa.Numeric(), nullable=True),
        sa.Column("review_state", sa.Text(), server_default="staged", nullable=False),
        sa.Column("visibility", sa.Text(), server_default="public", nullable=False),
        sa.Column("source_system", sa.Text(), nullable=False),
        sa.Column("source_record_id", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "result_value_type IN ('Actual', 'Calculated', 'Estimated')",
            name=op.f("ck_result_result_value_type"),
        ),
        sa.CheckConstraint(
            "review_state IN ('staged', 'approved', 'published')",
            name=op.f("ck_result_review_state"),
        ),
        sa.CheckConstraint(
            "visibility IN ('public', 'partner_only', 'embargoed')",
            name=op.f("ck_result_visibility"),
        ),
        sa.CheckConstraint("result_depth_m >= 0", name=op.f("ck_result_result_depth_m")),
        sa.CheckConstraint(
            "result_value IS NOT NULL OR result_value_text IS NOT NULL OR detection_condition IS NOT NULL",
            name=op.f("ck_result_has_observation"),
        ),
        sa.ForeignKeyConstraint(["activity_id"], ["activity.id"], name="fk_result_activity_id"),
        sa.ForeignKeyConstraint(
            ["characteristic_id"], ["characteristic.id"], name="fk_result_characteristic_id"
        ),
        sa.ForeignKeyConstraint(
            ["import_batch_id"], ["import_batch.id"], name="fk_result_import_batch_id"
        ),
        sa.ForeignKeyConstraint(["method_id"], ["method.id"], name="fk_result_method_id"),
        sa.ForeignKeyConstraint(
            ["subject_taxon_id"], ["taxon.id"], name="fk_result_subject_taxon_id"
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["unit.id"], name="fk_result_unit_id"),
        sa.PrimaryKeyConstraint("id", name="pk_result"),
        sa.UniqueConstraint(
            "import_batch_id", "source_record_id", name="uq_result_import_batch_id_source_record_id"
        ),
    )
    op.create_index("ix_result_activity_id", "result", ["activity_id"], unique=False)
    op.create_index("ix_result_characteristic_id", "result", ["characteristic_id"], unique=False)
    op.create_index("ix_result_import_batch_id", "result", ["import_batch_id"], unique=False)
    op.create_index("ix_result_method_id", "result", ["method_id"], unique=False)
    op.create_index("ix_result_publication", "result", ["review_state", "visibility"], unique=False)
    op.create_index("ix_result_subject_taxon_id", "result", ["subject_taxon_id"], unique=False)
    op.create_index("ix_result_unit_id", "result", ["unit_id"], unique=False)
    op.create_index(
        "uq_result_published_source_record",
        "result",
        ["source_system", "source_record_id"],
        unique=True,
        postgresql_where=sa.text("review_state = 'published'"),
        sqlite_where=sa.text("review_state = 'published'"),
    )
    op.create_table(
        "correction",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("result_id", sa.Uuid(), nullable=False),
        sa.Column("corrected_by", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("corrected_at", TIMESTAMP, nullable=False),
        sa.Column("prior_values", JSON_DOCUMENT, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("rebake_done", sa.Boolean(), nullable=False),
        sa.CheckConstraint("version >= 1", name=op.f("ck_correction_version")),
        sa.ForeignKeyConstraint(
            ["corrected_by"], ["app_user.id"], name="fk_correction_corrected_by"
        ),
        sa.ForeignKeyConstraint(["result_id"], ["result.id"], name="fk_correction_result_id"),
        sa.PrimaryKeyConstraint("id", name="pk_correction"),
        sa.UniqueConstraint("result_id", "version", name="uq_correction_result_id_version"),
    )
    op.create_index("ix_correction_corrected_by", "correction", ["corrected_by"], unique=False)
    op.create_index("ix_correction_result_id", "correction", ["result_id"], unique=False)
    op.create_index(
        "uq_characteristic_name_fraction",
        "characteristic",
        ["characteristic_name", sa.text("coalesce(sample_fraction, '')")],
        unique=True,
    )


def downgrade() -> None:
    # Indexes go with their tables. The postgis extension stays: it may predate this migration
    # or serve other schemas.
    for table in reversed(TABLES):
        op.drop_table(table)
