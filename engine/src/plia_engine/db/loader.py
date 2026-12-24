"""Load a remediated PLIA dataset and move it through staged -> approved -> published.

Every function flushes and leaves the commit to the caller, so a failure rolls back the whole
step. Rows that cannot be loaded are listed in the batch's ``qc_report``, never dropped silently.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from openpyxl.utils.cell import range_boundaries
from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session, aliased

from ..contracts import DefectEntry, RemediatedDataset, WorkbookExtract
from .models import (
    Activity,
    AppUser,
    Correction,
    ImportBatch,
    LocationAlias,
    MonitoringLocation,
    Organization,
    OrgMembership,
    Project,
    Result,
    Role,
    VocabAlias,
    local_midnight,
    utcnow,
)
from .seed import LAKE_ALIAS, ORG_ADMIN, PLIA, PROGRAM_ADMIN, PROJECT_IDENTIFIER, STEWARD

FEET_TO_METERS = 0.3048

_LAKE_CHEMISTRY = "Lake Chemistry"
_LAKE_PROBE = "Lake Probe"
_STREAM_CHEMISTRY = "Stream Chemistry"
_STREAM_PROBE = "Stream Probe"
_LAKE_PROBE_FIELDS = ("temp_f", "do_mg_l", "orp_mv", "cond_us_cm", "ph")
_STREAM_PROBE_FIELDS = ("do_mg_l", "temp_f", "ph", "cond_us_cm")
_FIELD_READINGS = {"secchi_ft", *_LAKE_PROBE_FIELDS}

_RELATIVE_DEPTH_BY_PARAMETER = {
    "vol_wt_tp": "Whole Column",
    "sur_tp": "Surface",
    "mid_tp": "Midwater",
    "bot_tp": "Bottom",
}
_RELATIVE_DEPTH_BY_LABEL = {
    "sur": "Surface",
    "surface": "Surface",
    "mid": "Midwater",
    "midwater": "Midwater",
    "bot": "Bottom",
    "bottom": "Bottom",
}
_DEPTH_CODES = {"Whole Column": "COL", "Surface": "SUR", "Midwater": "MID", "Bottom": "BOT"}

#: Defects whose repair changed the value, date or site of a loaded result. The rest removed
#: duplicates, flagged rows, or fixed sheets that are not loaded, so no result was amended.
_AMENDING_DEFECTS = {"DEF-01", "DEF-02"}
#: A probe row holds several readings, but these defects concern only one of them.
_DEFECT_FIELD = {"DEF-01": "do_mg_l", "DEF-02": "tp_ug_l", "DEF-09": "cond_us_cm"}

_CENSORED = (
    (re.compile(r"^(n\.?\s*d\.?|non[- ]?detects?|not detected|u)$", re.I), "Not Detected"),
    (
        re.compile(r"^(<\s*\d.*|b\.?d\.?l\.?|below detection( limit)?)$", re.I),
        "Below Detection Limit",
    ),
)


class LoadError(RuntimeError):
    """The dataset cannot be loaded as given."""


class LifecycleError(RuntimeError):
    """The requested transition is not allowed from the current state."""


class NotAuthorizedError(PermissionError):
    """The actor lacks the role this operation needs."""


@dataclass(frozen=True)
class _Observation:
    """One value from one source cell, before vocabulary and site reconciliation."""

    sheet: str
    source_term: str
    location_term: str
    record_id: str
    source_ref: str
    sample_date: dt.date | None
    value: float | None
    raw: str | None
    raw_date: str | None = None
    raw_site: str | None = None
    depth_label: str | None = None
    depth_ft: float | None = None
    is_storm: bool = False
    flags: tuple[str, ...] = ()


@dataclass
class _QcReport:
    counts: Counter[str] = field(default_factory=Counter)
    row_errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    record_flags: dict[str, list[str]] = field(default_factory=dict)
    defect_results: dict[str, list[str]] = field(default_factory=dict)

    def reject(self, observation: _Observation, reason: str) -> None:
        self.counts["rejected"] += 1
        self.row_errors.append(
            {
                "source_record_id": observation.record_id,
                "reason": reason,
                "raw_value": observation.raw,
            }
        )


def load_remediated_dataset(
    session: Session, dataset: RemediatedDataset, actor_email: str | None = None
) -> ImportBatch:
    """Stage every lake and stream observation in ``dataset`` as one import batch.

    Nothing loaded here is public: rows start as ``staged`` and need ``approve_batch`` and then
    ``publish_batch``. Omit ``actor_email`` only for unattended jobs.
    """
    extract = dataset.extract
    organization = session.scalars(
        select(Organization).filter_by(org_identifier=PLIA)
    ).one_or_none()
    if organization is None:
        raise LoadError("Reference data is missing; run seed_reference_data first")
    actor = (
        _authorize(session, actor_email, {STEWARD, ORG_ADMIN}, organization.id)
        if actor_email is not None
        else None
    )
    _refuse_duplicate_file(session, organization.id, extract.source_sha256)

    batch = ImportBatch(
        organization_id=organization.id,
        run_by=actor.id if actor else None,
        source_system=PLIA,
        source_dataset=extract.source_filename,
        file_sha256=extract.source_sha256,
    )
    session.add(batch)
    session.flush()

    report = _QcReport()
    _stage_observations(session, dataset, batch, organization.id, report)
    batch.qc_report = _render_report(dataset, report)
    session.flush()
    return batch


def approve_batch(session: Session, batch_id: uuid.UUID | str, actor_email: str) -> ImportBatch:
    """Record QC approval: every row in the batch moves from staged to approved."""
    actor = _authorize(session, actor_email)
    batch = _lock_batch(session, batch_id)
    _require_status(batch, "staged", "approve")
    _advance_results(session, batch, "staged", "approved")
    batch.batch_status = "accepted"
    batch.approved_by = actor.id
    batch.approved_at = utcnow()
    session.flush()
    return batch


def publish_batch(session: Session, batch_id: uuid.UUID | str, actor_email: str) -> ImportBatch:
    """Publish an approved batch. Rows still need ``visibility = 'public'`` to be baked."""
    actor = _authorize(session, actor_email)
    batch = _lock_batch(session, batch_id)
    _require_status(batch, "accepted", "publish")

    published = aliased(Result)
    already_published = session.scalar(
        select(func.count())
        .select_from(Result)
        .join(
            published,
            (published.source_system == Result.source_system)
            & (published.source_record_id == Result.source_record_id)
            & (published.review_state == "published"),
        )
        .where(Result.import_batch_id == batch.id, Result.review_state == "approved")
    )
    if already_published:
        raise LifecycleError(
            f"{already_published} source records in batch {batch.id} are already published. "
            "Publishing them again would double the public series; correct the published "
            "results with amend_result instead"
        )
    _advance_results(session, batch, "approved", "published")
    batch.published_by = actor.id
    batch.published_at = utcnow()
    session.flush()
    return batch


def reject_batch(
    session: Session, batch_id: uuid.UUID | str, actor_email: str, reason: str
) -> ImportBatch:
    """Close an unpublished batch so a fixed version of the same file can be loaded."""
    actor = _authorize(session, actor_email)
    batch = _lock_batch(session, batch_id)
    if batch.batch_status == "rejected" or batch.published_at is not None:
        raise LifecycleError(f"Batch {batch.id} is already rejected or published")
    session.execute(
        update(Result).where(Result.import_batch_id == batch.id).values(review_state="staged")
    )
    batch.batch_status = "rejected"
    batch.qc_report = {
        **batch.qc_report,
        "rejection": {
            "reason": reason,
            "rejected_by": actor.email,
            "rejected_at": utcnow().isoformat(),
        },
    }
    session.flush()
    return batch


_AMENDABLE = ("result_value_text", "result_value", "detection_condition", "result_depth_m")


def amend_result(
    session: Session,
    result_id: uuid.UUID | str,
    *,
    actor_email: str,
    reason: str,
    **changes: Any,
) -> Correction:
    """Correct a published result, keeping its prior values and a public reason.

    ``changes`` may set any of the censored triple or the depth. The result then needs a re-bake
    under a new dataset version.
    """
    actor = _authorize(session, actor_email)
    unknown = set(changes) - set(_AMENDABLE)
    if unknown or not changes:
        raise ValueError(f"changes must be some of {', '.join(_AMENDABLE)}")
    if not reason.strip():
        raise ValueError("A correction needs a reason; it is published in the correction log")
    result = session.get(Result, _as_uuid(result_id), with_for_update=True, populate_existing=True)
    if result is None:
        raise LookupError(f"No result {result_id}")
    if result.review_state != "published":
        raise LifecycleError("Only published results are amended; reject and reload the batch")

    prior_values = {name: getattr(result, name) for name in _AMENDABLE}
    if all(prior_values[name] == value for name, value in changes.items()):
        raise ValueError("The amendment does not change the result")
    latest = session.scalar(
        select(func.max(Correction.version)).where(Correction.result_id == result.id)
    )
    correction = Correction(
        result_id=result.id,
        corrected_by=actor.id,
        version=(latest or 0) + 1,
        corrected_at=utcnow(),
        prior_values=prior_values,
        reason=reason.strip(),
    )
    session.add(correction)
    for name, value in changes.items():
        setattr(result, name, value)
    session.flush()
    return correction


# --- Staging ----------------------------------------------------------------------------------


def _observations(extract: WorkbookExtract) -> Iterator[_Observation]:
    for chem in extract.lake_chemistry:
        ref = chem.source_ref or f"{_LAKE_CHEMISTRY}!row {chem.row_num}"
        yield _Observation(
            sheet=_LAKE_CHEMISTRY,
            source_term=chem.parameter,
            location_term=LAKE_ALIAS,
            record_id=f"{ref}#{chem.parameter}",
            source_ref=ref,
            sample_date=chem.sample_date,
            value=chem.value,
            raw=chem.raw_value,
            depth_label=chem.depth_label,
            flags=tuple(chem.flags),
        )
    for probe in extract.lake_probe:
        ref = probe.source_ref or f"{_LAKE_PROBE}!row {probe.row_num}"
        for name in _LAKE_PROBE_FIELDS:
            yield _Observation(
                sheet=_LAKE_PROBE,
                source_term=name,
                location_term=LAKE_ALIAS,
                record_id=f"{ref}@{probe.depth_ft:g}ft#{name}",
                source_ref=ref,
                sample_date=probe.sample_date,
                value=getattr(probe, name),
                raw=None,
                depth_ft=probe.depth_ft,
                flags=tuple(probe.flags),
            )
    for stream in extract.stream_chemistry:
        ref = stream.source_ref or f"{_STREAM_CHEMISTRY}!row {stream.row_num}"
        yield _Observation(
            sheet=_STREAM_CHEMISTRY,
            source_term="tp_ug_l",
            location_term=stream.site,
            record_id=f"{ref}@{stream.site}#tp_ug_l",
            source_ref=ref,
            sample_date=stream.sample_date,
            value=stream.tp_ug_l,
            raw=stream.raw_value,
            raw_date=stream.raw_date,
            raw_site=getattr(stream, "raw_site", None),
            is_storm=stream.is_storm,
            flags=tuple(stream.flags),
        )
    for sonde in extract.stream_probe:
        ref = sonde.source_ref or f"{_STREAM_PROBE}!row {sonde.row_num}"
        for name in _STREAM_PROBE_FIELDS:
            yield _Observation(
                sheet=_STREAM_PROBE,
                source_term=name,
                location_term=sonde.site,
                record_id=f"{ref}@{sonde.site}#{name}",
                source_ref=ref,
                sample_date=sonde.sample_date,
                value=getattr(sonde, name),
                raw=sonde.raw_do if name == "do_mg_l" else None,
                flags=tuple(sonde.flags),
            )


def _stage_observations(
    session: Session,
    dataset: RemediatedDataset,
    batch: ImportBatch,
    organization_id: uuid.UUID,
    report: _QcReport,
) -> None:
    project_id = session.scalars(
        select(Project.id).filter_by(
            organization_id=organization_id, project_identifier=PROJECT_IDENTIFIER
        )
    ).one()
    vocabulary = {
        (domain, term): canonical_id
        for domain, term, canonical_id in session.execute(
            select(VocabAlias.vocab_domain, VocabAlias.source_term, VocabAlias.canonical_id).where(
                VocabAlias.source_system == PLIA
            )
        )
    }
    locations = {
        _normalize(alias): (location_id, identifier)
        for alias, location_id, identifier in session.execute(
            select(
                LocationAlias.alias_text,
                MonitoringLocation.id,
                MonitoringLocation.location_identifier,
            )
            .join(MonitoringLocation, MonitoringLocation.id == LocationAlias.monitoring_location_id)
            .where(
                LocationAlias.source_system == PLIA, LocationAlias.match_status != "needs_review"
            )
        )
    }
    # An activity is the sampling event itself, so a reload after a rejected batch reuses it.
    activity_ids = dict(
        session.execute(
            select(Activity.activity_identifier, Activity.id).filter_by(project_id=project_id)
        ).all()
    )
    quarantined = _quarantined_cells(dataset.quarantined_records)

    activities: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    corrections: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in _observations(dataset.extract):
        if item.value is None and not (item.raw or "").strip():
            report.counts["blank"] += 1
            continue
        if item.record_id in seen:
            raise LoadError(f"The extract contains source record {item.record_id} twice")
        seen.add(item.record_id)
        defects = _defects_touching(item, dataset.correction_log.entries)
        for defect in defects:
            report.defect_results.setdefault(defect.defect_id, []).append(item.record_id)
        if (item.source_ref, item.location_term) in quarantined:
            # Held for review: staging it would let a batch approval publish a disputed value.
            report.counts["quarantined"] += 1
            continue
        if item.sample_date is None:
            report.reject(item, f"no usable sample date (raw: {item.raw_date!r})")
            continue
        location = locations.get(_normalize(item.location_term))
        if location is None:
            report.reject(item, f"unknown site {item.location_term!r}")
            continue
        vocabulary_ids = [
            vocabulary.get((domain, item.source_term))
            for domain in ("characteristic", "unit", "method")
        ]
        if None in vocabulary_ids:
            report.reject(item, f"no vocabulary mapping for {item.source_term!r}")
            continue
        value, condition = _interpret(item.value, item.raw)
        if value is None and condition is None:
            report.reject(item, "value is not a finite number or a recognized non-detect")
            continue

        relative_depth = _relative_depth(item, report)
        location_id, location_identifier = location
        activity = _activity_row(item, location_identifier, relative_depth)
        identifier = activity["activity_identifier"]
        if identifier not in activity_ids:
            activity_ids[identifier] = activity["id"] = uuid.uuid4()
            activity |= {"project_id": project_id, "monitoring_location_id": location_id}
            activities.append(activity)

        result_id = uuid.uuid4()
        characteristic_id, unit_id, method_id = vocabulary_ids
        results.append(
            {
                "id": result_id,
                "activity_id": activity_ids[identifier],
                "characteristic_id": characteristic_id,
                "unit_id": unit_id,
                "method_id": method_id,
                "import_batch_id": batch.id,
                "result_value_text": item.raw if item.raw is not None else repr(item.value),
                "result_value": value,
                "detection_condition": condition,
                "result_value_type": "Calculated" if item.source_term == "vol_wt_tp" else "Actual",
                "result_depth_m": (
                    None if item.depth_ft is None else round(item.depth_ft * FEET_TO_METERS, 4)
                ),
                "review_state": "staged",
                "visibility": "public",
                "source_system": PLIA,
                "source_record_id": item.record_id,
            }
        )
        report.counts[item.sheet] += 1
        if item.flags:
            report.record_flags[item.record_id] = list(item.flags)

        amending = [defect for defect in defects if defect.defect_id in _AMENDING_DEFECTS]
        for version, defect in enumerate(amending, start=1):
            corrections.append(
                {
                    "result_id": result_id,
                    "corrected_by": batch.run_by,
                    "version": version,
                    "corrected_at": _aware(dataset.correction_log.generated_at),
                    "prior_values": {
                        "result_value_text": item.raw,
                        "activity_start_date_text": item.raw_date,
                        "site_text": item.raw_site,
                        "defect_id": defect.defect_id,
                        "action": defect.action,
                    },
                    "reason": f"{defect.defect_id}: {defect.title}. {defect.rationale}",
                }
            )

    report.counts["staged"] = len(results)
    report.counts["corrections"] = len(corrections)
    for model, rows in ((Activity, activities), (Result, results), (Correction, corrections)):
        if rows:
            session.execute(insert(model), rows)


def _quarantined_cells(quarantined_records: list[dict[str, Any]]) -> set[tuple[Any, Any]]:
    """(source_ref, site) of every quarantined row, whether listed flat or grouped by defect."""
    rows = [row for item in quarantined_records for row in item.get("records", [item])]
    return {(row.get("source_ref"), row.get("site")) for row in rows}


@cache
def _cell_box(reference: str) -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) of an A1 cell or range, or None for any other text."""
    try:
        left, top, right, bottom = range_boundaries(reference)
    except (TypeError, ValueError):
        return None
    return None if None in (left, top, right, bottom) else (left, top, right, bottom)


def _defects_touching(item: _Observation, entries: list[DefectEntry]) -> list[DefectEntry]:
    """Defects whose cell references overlap the cells this value was read from."""
    box = _cell_box(item.source_ref.rpartition("!")[2])
    if box is None:
        return []
    left, top, right, bottom = box
    touching = []
    for entry in entries:
        if entry.sheet != item.sheet:
            continue
        if _DEFECT_FIELD.get(entry.defect_id, item.source_term) != item.source_term:
            continue
        for other in map(_cell_box, entry.cell_refs):
            if other and (
                left <= other[2] and other[0] <= right and top <= other[3] and other[1] <= bottom
            ):
                touching.append(entry)
                break
    return touching


def _activity_row(
    item: _Observation, location_identifier: str, relative_depth: str | None
) -> dict[str, Any]:
    assert item.sample_date is not None
    is_field_reading = item.source_term in _FIELD_READINGS
    parts = [
        location_identifier,
        item.sample_date.strftime("%Y%m%d"),
        "FIELD" if is_field_reading else "LAB",
    ]
    if relative_depth:
        parts.append(_DEPTH_CODES[relative_depth])
    if item.is_storm:
        parts.append("STORM")
    return {
        "activity_identifier": "-".join(parts),
        "activity_type": "Field Msr/Obs" if is_field_reading else "Sample-Routine",
        "start_datetime": local_midnight(item.sample_date),
        "activity_relative_depth": relative_depth,
        "hydrologic_event": "Storm" if item.is_storm else None,
    }


def _relative_depth(item: _Observation, report: _QcReport) -> str | None:
    if item.source_term in _RELATIVE_DEPTH_BY_PARAMETER:
        return _RELATIVE_DEPTH_BY_PARAMETER[item.source_term]
    if not item.depth_label:
        return None
    depth = _RELATIVE_DEPTH_BY_LABEL.get(item.depth_label.strip().lower())
    if depth is None:
        report.warnings.append(
            {
                "source_record_id": item.record_id,
                "warning": f"unrecognized depth label {item.depth_label!r}",
            }
        )
    return depth


def _interpret(value: float | None, raw: str | None) -> tuple[float | None, str | None]:
    """Return the canonical number and detection condition for one source value."""
    text = (raw or "").strip()
    for pattern, condition in _CENSORED:
        if pattern.match(text):
            # Discard any number: for a non-detect it is the detection limit, not a measurement.
            return None, condition
    if value is None or not math.isfinite(value):
        return None, None
    return float(value), None


def _render_report(dataset: RemediatedDataset, report: _QcReport) -> dict[str, Any]:
    # Pydantic's JSON encoder turns dates into text and NaN into null, which JSONB requires.
    source = json.loads(dataset.model_dump_json(include={"correction_log", "quarantined_records"}))
    entries = dataset.correction_log.entries
    return {
        "dataset_version": dataset.correction_log.dataset_version,
        "counts": dict(sorted(report.counts.items())),
        "row_errors": report.row_errors,
        "warnings": report.warnings,
        "record_flags": report.record_flags,
        "defect_results": report.defect_results,
        "defects_requiring_bcd_review": [e.defect_id for e in entries if e.requires_bcd_review],
        **source,
    }


def _normalize(name: str) -> str:
    return " ".join(name.replace("’", "'").split()).casefold()


def _aware(moment: dt.datetime) -> dt.datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.UTC)


# --- Guards -----------------------------------------------------------------------------------


def _as_uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


def _authorize(
    session: Session,
    email: str,
    org_roles: set[str] | None = None,
    organization_id: uuid.UUID | None = None,
) -> AppUser:
    """Return the actor if active as a program admin, or in ``org_roles`` for the organization."""
    rows = session.execute(
        select(AppUser, Role.role_name, OrgMembership.organization_id)
        .join(OrgMembership, OrgMembership.app_user_id == AppUser.id)
        .join(Role, Role.id == OrgMembership.role_id)
        .where(AppUser.email == email.strip().lower(), OrgMembership.member_status == "active")
    ).all()
    for user, role_name, member_of in rows:
        if role_name == PROGRAM_ADMIN:
            return user
        if org_roles and role_name in org_roles and member_of == organization_id:
            return user
    needed = " or ".join(sorted({PROGRAM_ADMIN, *(org_roles or ())}))
    raise NotAuthorizedError(f"{email} has no active {needed} role for this operation")


def _refuse_duplicate_file(session: Session, organization_id: uuid.UUID, sha256: str) -> None:
    existing = session.scalars(
        select(ImportBatch.id).where(
            ImportBatch.organization_id == organization_id,
            ImportBatch.file_sha256 == sha256,
            ImportBatch.batch_status != "rejected",
        )
    ).first()
    if existing:
        raise LoadError(f"This file is already loaded as batch {existing}; reject it to reload")


def _lock_batch(session: Session, batch_id: uuid.UUID | str) -> ImportBatch:
    batch = session.get(
        ImportBatch, _as_uuid(batch_id), with_for_update=True, populate_existing=True
    )
    if batch is None:
        raise LookupError(f"No import batch {batch_id}")
    return batch


def _require_status(batch: ImportBatch, expected: str, action: str) -> None:
    if batch.batch_status != expected:
        raise LifecycleError(
            f"Cannot {action} batch {batch.id}: status is {batch.batch_status!r}, not {expected!r}"
        )


def _advance_results(session: Session, batch: ImportBatch, current: str, target: str) -> None:
    states = dict(
        session.execute(
            select(Result.review_state, func.count())
            .where(Result.import_batch_id == batch.id)
            .group_by(Result.review_state)
        ).all()
    )
    if set(states) != {current}:
        raise LifecycleError(
            f"Cannot move batch {batch.id} to {target!r}: every row must be {current!r}, "
            f"found {states or 'no rows'}"
        )
    session.execute(
        update(Result)
        .where(Result.import_batch_id == batch.id, Result.review_state == current)
        .values(review_state=target)
    )
