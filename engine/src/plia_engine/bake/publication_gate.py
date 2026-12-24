"""The only code that reads result data on behalf of the public.

A row is public when ``review_state = 'published'`` and ``visibility = 'public'``. Everything the
baker writes is derived from what this module returns, so the rule is enforced here and nowhere
else needs to repeat it. Do not query ``result``, ``correction`` or ``import_batch`` from another
bake module.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, fields
from typing import Any

from sqlalchemy import and_, func, not_, select
from sqlalchemy.orm import Session

from ..contracts import DefectEntry
from ..db.models import (
    LOCAL_TZ,
    Activity,
    Characteristic,
    Correction,
    ImportBatch,
    Method,
    MonitoringLocation,
    Organization,
    Project,
    Result,
    Unit,
    Waterbody,
)

IS_PUBLIC = and_(Result.review_state == "published", Result.visibility == "public")

#: Keys of ``correction.prior_values`` that may be published. Anything else stays internal.
_PUBLIC_PRIOR_VALUES = (
    "result_value_text",
    "result_value",
    "detection_condition",
    "result_depth_m",
    "activity_start_date_text",
    "site_text",
    "defect_id",
    "action",
)


class GovernanceViolation(RuntimeError):
    """A row that is not public reached the bake."""


@dataclass(frozen=True, slots=True)
class PublicResult:
    """One published, public result with everything needed to attribute it."""

    result_id: uuid.UUID
    review_state: str
    visibility: str
    source_system: str
    source_record_id: str
    source_dataset: str
    source_file_sha256: str | None
    published_at: dt.datetime | None
    org_identifier: str
    org_name: str
    org_type: str | None
    project_identifier: str
    project_name: str
    waterbody_slug: str
    waterbody_name: str
    waterbody_type: str
    county: str | None
    huc_code: str | None
    location_identifier: str
    location_name: str
    location_type: str
    latitude: float | None
    longitude: float | None
    activity_identifier: str
    activity_type: str
    start_datetime: dt.datetime
    relative_depth: str | None
    hydrologic_event: str | None
    characteristic_name: str
    sample_fraction: str | None
    characteristic_group: str
    unit_code: str | None
    method_identifier: str
    method_context: str
    method_name: str
    method_grandfathered: bool
    result_value_text: str | None
    result_value: float | None
    detection_condition: str | None
    result_value_type: str
    result_depth_m: float | None

    @property
    def date(self) -> dt.date:
        """Calendar date at the station; a UTC date could be off by one."""
        return self.start_datetime.astimezone(LOCAL_TZ).date()

    @property
    def start_time(self) -> dt.time | None:
        """Local time of day, or None when the source recorded only a date."""
        time = self.start_datetime.astimezone(LOCAL_TZ).time()
        return time if time != dt.time.min else None

    @property
    def start_time_zone(self) -> str | None:
        """EST or EDT when a time of day is known, matching EPA's zone codes."""
        return self.start_datetime.astimezone(LOCAL_TZ).tzname() if self.start_time else None

    @property
    def is_quality_control(self) -> bool:
        return self.activity_type.startswith("Quality Control")

    @property
    def sort_key(self) -> tuple[Any, ...]:
        # Sorted in Python because PostgreSQL collation order differs between servers.
        return (
            self.org_identifier,
            self.waterbody_slug,
            self.location_identifier,
            self.date,
            self.activity_identifier,
            self.characteristic_name,
            self.sample_fraction or "",
            -1.0 if self.result_depth_m is None else self.result_depth_m,
            self.source_system,
            self.source_record_id,
        )


@dataclass(frozen=True, slots=True)
class PublicCorrection:
    correction_id: uuid.UUID
    result: PublicResult
    version: int
    corrected_at: dt.datetime
    reason: str
    prior_values: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RemediationLog:
    """The part of one batch's workbook correction log that is safe to publish."""

    batch_id: uuid.UUID
    source_filename: str
    source_sha256: str | None
    dataset_version: str | None
    entries: list[DefectEntry]
    withheld_defect_ids: list[str]


def public_results(session: Session) -> list[PublicResult]:
    rows = session.execute(
        select(
            Result.id.label("result_id"),
            Result.review_state,
            Result.visibility,
            Result.source_system,
            Result.source_record_id,
            ImportBatch.source_dataset,
            ImportBatch.file_sha256.label("source_file_sha256"),
            ImportBatch.published_at,
            Organization.org_identifier,
            Organization.org_name,
            Organization.org_type,
            Project.project_identifier,
            Project.project_name,
            Waterbody.public_slug.label("waterbody_slug"),
            Waterbody.waterbody_name,
            Waterbody.waterbody_type,
            Waterbody.county,
            Waterbody.huc_code,
            MonitoringLocation.location_identifier,
            MonitoringLocation.location_name,
            MonitoringLocation.location_type,
            MonitoringLocation.latitude,
            MonitoringLocation.longitude,
            Activity.activity_identifier,
            Activity.activity_type,
            Activity.start_datetime,
            Activity.activity_relative_depth.label("relative_depth"),
            Activity.hydrologic_event,
            Characteristic.characteristic_name,
            Characteristic.sample_fraction,
            Characteristic.characteristic_group,
            Unit.unit_code,
            Method.method_identifier,
            Method.method_context,
            Method.method_name,
            Method.grandfathered.label("method_grandfathered"),
            Result.result_value_text,
            Result.result_value,
            Result.detection_condition,
            Result.result_value_type,
            Result.result_depth_m,
        )
        .join(ImportBatch, ImportBatch.id == Result.import_batch_id)
        .join(Activity, Activity.id == Result.activity_id)
        .join(Project, Project.id == Activity.project_id)
        .join(MonitoringLocation, MonitoringLocation.id == Activity.monitoring_location_id)
        .join(Waterbody, Waterbody.id == MonitoringLocation.waterbody_id)
        # Attribution follows the organization that submitted the data, not the station's owner.
        .join(Organization, Organization.id == ImportBatch.organization_id)
        .join(Characteristic, Characteristic.id == Result.characteristic_id)
        .join(Method, Method.id == Result.method_id)
        .outerjoin(Unit, Unit.id == Result.unit_id)
        .where(IS_PUBLIC)
    ).mappings()
    names = [column.name for column in fields(PublicResult)]
    results = [PublicResult(**{name: row[name] for name in names}) for row in rows]
    for result in results:
        # Guards against a future edit that drops or weakens the filter above.
        if (result.review_state, result.visibility) != ("published", "public"):
            raise GovernanceViolation(f"{result.source_record_id} is not public")
    return sorted(results, key=lambda result: result.sort_key)


def public_corrections(
    session: Session, results: list[PublicResult], logs: list[RemediationLog]
) -> list[PublicCorrection]:
    """Corrections to public results. ``corrected_by`` is a person's account and stays internal.

    A remediation correction quotes its defect's rationale. If that defect was withheld from
    ``logs`` because it also touches a restricted row, the rationale is replaced here too.
    """
    by_id = {result.result_id: result for result in results}
    withheld = {(log.batch_id, defect_id) for log in logs for defect_id in log.withheld_defect_ids}
    rows = session.execute(
        select(Correction, Result.import_batch_id)
        .join(Result, Result.id == Correction.result_id)
        .where(IS_PUBLIC)
    )
    corrections = [
        PublicCorrection(
            correction_id=row.id,
            result=by_id[row.result_id],
            version=row.version,
            corrected_at=row.corrected_at,
            reason=(
                f"{row.prior_values['defect_id']}: corrected during workbook remediation"
                if (batch_id, row.prior_values.get("defect_id")) in withheld
                else row.reason
            ),
            prior_values={
                key: row.prior_values[key]
                for key in _PUBLIC_PRIOR_VALUES
                if row.prior_values.get(key) is not None
            },
        )
        for row, batch_id in rows
    ]
    return sorted(corrections, key=lambda item: (item.result.sort_key, item.version))


def public_remediation_logs(session: Session) -> list[RemediationLog]:
    """Workbook correction logs, minus any entry that could reveal a restricted row.

    Entries quote raw cell values. An entry tied to specific rows is published only if all of
    them are public. An entry tied to no loaded row could describe any of the batch, so it is
    published only if the whole batch is public.
    """
    public_by_batch: dict[uuid.UUID, set[str]] = {}
    public_ids = select(Result.import_batch_id, Result.source_record_id).where(IS_PUBLIC)
    for batch_id, record_id in session.execute(public_ids):
        public_by_batch.setdefault(batch_id, set()).add(record_id)
    restricted_batches = set(
        session.scalars(
            select(Result.import_batch_id).where(not_(IS_PUBLIC)).group_by(Result.import_batch_id)
        )
    )

    logs = []
    for batch in session.scalars(select(ImportBatch).where(ImportBatch.id.in_(public_by_batch))):
        log = batch.qc_report.get("correction_log")
        if not log:
            continue
        linked = batch.qc_report.get("defect_results", {})
        entries, withheld = [], []
        for raw in log["entries"]:
            # Validate, then keep contract fields only: the model accepts arbitrary extras.
            entry = DefectEntry(**{k: v for k, v in raw.items() if k in DefectEntry.model_fields})
            touched = set(linked.get(entry.defect_id, ()))
            clear = (
                touched <= public_by_batch[batch.id]
                if touched
                else batch.id not in restricted_batches
            )
            if clear:
                entries.append(entry)
            else:
                withheld.append(entry.defect_id)
        logs.append(
            RemediationLog(
                batch_id=batch.id,
                source_filename=batch.source_dataset,
                source_sha256=batch.file_sha256,
                dataset_version=log.get("dataset_version"),
                entries=sorted(entries, key=lambda entry: entry.defect_id),
                withheld_defect_ids=sorted(withheld),
            )
        )
    return sorted(logs, key=lambda item: (item.source_filename, item.source_sha256 or ""))


def restricted_result_count(session: Session) -> int:
    """How many rows the gate held back. For the operator only; never bake this number."""
    return session.scalar(select(func.count()).select_from(Result).where(not_(IS_PUBLIC))) or 0
