"""Render published, public results into content-hashed static files.

The database is read through ``publication_gate`` and never written. The same database state and
dataset version always produce the same bytes, so a repeated bake leaves git with nothing to
commit.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import logging
import math
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby, pairwise
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..contracts import BakedArtifactEntry, BakedManifest
from ..db.models import Characteristic, Threshold, Unit, Waterbody
from ..db.seed import (
    CONSENT_JUDGMENT,
    CONSENT_JUDGMENT_TARGET_PCT,
    VOLUME_WEIGHTED_TP_METHOD,
)
from ..stations import StationPosition
from .publication_gate import (
    PublicCorrection,
    PublicResult,
    RemediationLog,
    public_corrections,
    public_remediation_logs,
    public_results,
)
from .wqx_export import wqx3_rows

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0.0"
MANIFEST_NAME = "manifest.json"
ASSETS_DIR = "assets"
ROLLING_WINDOW_DAYS = (365, 1095, 1825, 3650)
GRANDFATHERED_CAVEAT = (
    "Collected under a grandfathered partner method. Compare with other methods with caution."
)

_SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
#: Only files matching this are ever deleted from the output directory.
_OWNED_ASSET = re.compile(
    r"(waterbody_[a-z0-9-]+|summary_latest|correction_log|results|wqx3_results)"
    r"\.[0-9a-f]{8}\.(json|csv)"
)


class BakeError(RuntimeError):
    """The bake was refused; the output directory is unchanged."""


@dataclass(frozen=True)
class BakeResult:
    manifest: BakedManifest
    manifest_path: Path
    #: Corrections now visible in the artifacts; the caller may mark them ``rebake_done``.
    correction_ids: list[uuid.UUID]
    #: Correction log entries held back because they describe rows that are not public.
    withheld_defect_ids: list[str]


@dataclass(frozen=True)
class _Artifact:
    name: str
    extension: str
    content: bytes
    record_count: int

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()

    @property
    def relative_path(self) -> str:
        return f"{ASSETS_DIR}/{self.name}.{self.sha256[:8]}.{self.extension}"

    def entry(self) -> BakedArtifactEntry:
        return BakedArtifactEntry(
            name=self.name,
            relative_path=self.relative_path,
            sha256=self.sha256,
            byte_size=len(self.content),
            record_count=self.record_count,
            content_type="text/csv" if self.extension == "csv" else "application/json",
        )


def bake(
    session: Session,
    out_dir: Path | str,
    dataset_version: str,
    *,
    license_id: str | None = None,
    allow_empty: bool = False,
    positions: Mapping[str, StationPosition] | None = None,
) -> BakeResult:
    """Write every public artifact and ``manifest.json`` under ``out_dir``.

    A dataset version names one exact set of files, so changed content needs a new version. With
    nothing to publish the bake is refused, because it would blank the public site; pass
    ``allow_empty`` when that is intended, for example after everything was embargoed.

    ``positions`` gives the EPA export coordinates for stations the store has none for.
    """
    if not dataset_version.strip():
        raise BakeError("A dataset version is required")
    results = public_results(session)
    if not results and not allow_empty:
        raise BakeError("There are no published, public results to bake")
    if license_id is None:
        logger.warning("No data license given; settle one before serving these downloads publicly")

    logs = public_remediation_logs(session)
    corrections = public_corrections(session, results, logs)
    thresholds = _thresholds(session)
    by_waterbody = {
        slug: list(rows)
        for slug, rows in groupby(
            sorted(results, key=lambda r: r.waterbody_slug), key=lambda r: r.waterbody_slug
        )
    }

    waterbody_artifacts = {
        slug: _waterbody_artifact(slug, rows, thresholds, dataset_version)
        for slug, rows in by_waterbody.items()
    }
    artifacts = [
        *waterbody_artifacts.values(),
        _summary_artifact(by_waterbody, thresholds, dataset_version),
        _correction_log_artifact(corrections, logs, dataset_version),
        _csv_artifact("results", _results_rows(results, corrections, dataset_version, license_id)),
        _csv_artifact("wqx3_results", wqx3_rows(results, positions)),
    ]
    source_files = sorted(
        {(r.source_system, r.source_dataset, r.source_file_sha256 or "") for r in results}
    )
    manifest = BakedManifest(
        schema_version=SCHEMA_VERSION,
        dataset_version=dataset_version,
        generated_at=_data_timestamp(results, corrections),
        source_sha256=_combined_sha256(sha for _, _, sha in source_files if sha),
        published_result_count=len(results),
        waterbodies=[
            _waterbody_summary(rows, waterbody_artifacts[slug].relative_path)
            for slug, rows in by_waterbody.items()
        ],
        artifacts=[artifact.entry() for artifact in artifacts],
        # Extra fields, allowed by the contract.
        generated_at_basis="latest publication or correction in the source database",
        license=license_id,
        source_files=[
            {"source_system": system, "source_dataset": name, "sha256": sha or None}
            for system, name, sha in source_files
        ],
    )

    manifest_path = _write(Path(out_dir), manifest, artifacts)
    return BakeResult(
        manifest=manifest,
        manifest_path=manifest_path,
        correction_ids=[item.correction_id for item in corrections],
        withheld_defect_ids=sorted({d for log in logs for d in log.withheld_defect_ids}),
    )


# --- Writing ----------------------------------------------------------------------------------


def _write(out_dir: Path, manifest: BakedManifest, artifacts: Sequence[_Artifact]) -> Path:
    manifest_path = out_dir / MANIFEST_NAME
    _refuse_reused_version(manifest_path, manifest)
    assets_dir = out_dir / ASSETS_DIR
    assets_dir.mkdir(parents=True, exist_ok=True)
    for artifact in artifacts:
        _replace(out_dir / artifact.relative_path, artifact.content)
    # The manifest goes last so it never names a file that is not there yet.
    _replace(manifest_path, (manifest.model_dump_json(indent=2) + "\n").encode())

    # Old files may hold rows that were embargoed since, so leaving them would keep publishing them.
    current = {Path(artifact.relative_path).name for artifact in artifacts}
    for path in assets_dir.iterdir():
        if path.name not in current and _OWNED_ASSET.fullmatch(path.name):
            path.unlink()
    return manifest_path


def _refuse_reused_version(manifest_path: Path, manifest: BakedManifest) -> None:
    if not manifest_path.exists():
        return
    previous = BakedManifest.model_validate_json(manifest_path.read_bytes())
    if previous.dataset_version != manifest.dataset_version:
        return
    if {a.sha256 for a in previous.artifacts} != {a.sha256 for a in manifest.artifacts}:
        raise BakeError(
            f"Dataset version {manifest.dataset_version!r} is already baked with different "
            "content. Use a new version so each published download stays citable"
        )


def _replace(path: Path, content: bytes) -> None:
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_bytes(content)
    os.replace(temporary, path)


def _json_artifact(name: str, payload: dict[str, Any], record_count: int) -> _Artifact:
    text = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return _Artifact(name, "json", (text + "\n").encode(), record_count)


def _csv_artifact(name: str, rows: Sequence[Sequence[Any]]) -> _Artifact:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    return _Artifact(name, "csv", buffer.getvalue().encode(), len(rows) - 1)


def _data_timestamp(
    results: Iterable[PublicResult], corrections: Iterable[PublicCorrection]
) -> dt.datetime:
    """When the published data last changed. A wall clock would make every bake differ."""
    moments = [r.published_at for r in results if r.published_at]
    moments += [c.corrected_at for c in corrections]
    return max(moments, default=dt.datetime(1970, 1, 1, tzinfo=dt.UTC))


def _combined_sha256(hashes: Iterable[str]) -> str:
    distinct = sorted(set(hashes))
    if len(distinct) == 1:
        return distinct[0]
    return hashlib.sha256("\n".join(distinct).encode()).hexdigest()


# --- Waterbody series -------------------------------------------------------------------------


@dataclass(frozen=True)
class _PublicThreshold:
    waterbody_slug: str | None
    characteristic_name: str
    sample_fraction: str | None
    unit_code: str
    min_value: float | None
    max_value: float | None
    status_label: str
    basis: str

    def applies_to(self, result: PublicResult) -> bool:
        return self.waterbody_slug in (None, result.waterbody_slug) and self.subject == (
            result.characteristic_name,
            result.sample_fraction,
            result.unit_code,
        )

    @property
    def subject(self) -> tuple[str, str | None, str]:
        return (self.characteristic_name, self.sample_fraction, self.unit_code)

    def payload(self) -> dict[str, Any]:
        return {
            "characteristic": self.characteristic_name,
            "sample_fraction": self.sample_fraction,
            "unit": self.unit_code,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "status_label": self.status_label,
            "basis": self.basis,
            "scope": "waterbody" if self.waterbody_slug else "regional default",
        }


def _thresholds(session: Session) -> list[_PublicThreshold]:
    rows = session.execute(
        select(
            Waterbody.public_slug,
            Characteristic.characteristic_name,
            Characteristic.sample_fraction,
            Unit.unit_code,
            Threshold.min_value,
            Threshold.max_value,
            Threshold.status_label,
            Threshold.basis,
        )
        .join(Characteristic, Characteristic.id == Threshold.characteristic_id)
        .join(Unit, Unit.id == Threshold.unit_id)
        .outerjoin(Waterbody, Waterbody.id == Threshold.waterbody_id)
    )
    return sorted(
        (_PublicThreshold(*row) for row in rows),
        key=lambda t: (t.characteristic_name, t.sample_fraction or "", t.basis, t.status_label),
    )


def _waterbody_info(row: PublicResult) -> dict[str, Any]:
    return {
        "slug": row.waterbody_slug,
        "name": row.waterbody_name,
        "type": row.waterbody_type,
        "county": row.county,
        "huc_code": row.huc_code,
    }


def _distinct(items: Iterable[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    return [item for _, item in sorted({item[key]: item for item in items}.items())]


def _sites(rows: Iterable[PublicResult]) -> list[dict[str, Any]]:
    return _distinct(
        (
            {
                "identifier": r.location_identifier,
                "name": r.location_name,
                "type": r.location_type,
                "latitude": r.latitude,
                "longitude": r.longitude,
            }
            for r in rows
        ),
        "identifier",
    )


def _organizations(rows: Iterable[PublicResult]) -> list[dict[str, Any]]:
    return _distinct(
        ({"identifier": r.org_identifier, "name": r.org_name, "type": r.org_type} for r in rows),
        "identifier",
    )


def _methods(rows: Iterable[PublicResult]) -> list[dict[str, Any]]:
    return _distinct(
        (
            {
                "id": f"{r.method_context}:{r.method_identifier}",
                "name": r.method_name,
                "grandfathered": r.method_grandfathered,
                "caveat": GRANDFATHERED_CAVEAT if r.method_grandfathered else None,
            }
            for r in rows
        ),
        "id",
    )


def _label(row: PublicResult) -> str:
    if row.sample_fraction:
        return f"{row.sample_fraction} {row.characteristic_name.lower()}"
    return row.characteristic_name


def _series_attributes(row: PublicResult) -> dict[str, Any]:
    """Everything that must match for two points to belong on the same line of a chart."""
    return {
        "site": row.location_identifier,
        "organization": row.org_identifier,
        "source_system": row.source_system,
        "characteristic": row.characteristic_name,
        "sample_fraction": row.sample_fraction,
        "characteristic_group": row.characteristic_group,
        "label": _label(row),
        "unit": row.unit_code,
        "method": f"{row.method_context}:{row.method_identifier}",
        "relative_depth": row.relative_depth,
        "value_type": row.result_value_type,
    }


def _point(row: PublicResult) -> dict[str, Any]:
    point: dict[str, Any] = {"date": row.date.isoformat(), "value": row.result_value}
    optional = {
        "depth_m": row.result_depth_m,
        "hydrologic_event": row.hydrologic_event,
        "detection_condition": row.detection_condition,
        # The number speaks for itself; a value without one needs the text as received.
        "value_text": row.result_value_text if row.result_value is None else None,
    }
    point.update({key: value for key, value in optional.items() if value is not None})
    return point


def _series(rows: Iterable[PublicResult]) -> list[tuple[dict[str, Any], list[PublicResult]]]:
    """Group rows into chart series. QC blanks and duplicates are not observations of the lake."""
    grouped: dict[str, tuple[dict[str, Any], list[PublicResult]]] = {}
    for row in rows:
        if row.is_quality_control:
            continue
        attributes = _series_attributes(row)
        key = json.dumps(attributes, sort_keys=True)
        grouped.setdefault(key, (attributes, []))[1].append(row)
    return [
        (attributes, sorted(members, key=lambda r: (r.date, r.sort_key)))
        for _, (attributes, members) in sorted(grouped.items())
    ]


def _waterbody_artifact(
    slug: str, rows: list[PublicResult], thresholds: list[_PublicThreshold], dataset_version: str
) -> _Artifact:
    if not _SLUG.fullmatch(slug):
        raise BakeError(f"Waterbody slug {slug!r} is not safe to use in a file name")
    series = _series(rows)
    applicable = [t for t in thresholds if any(t.applies_to(members[0]) for _, members in series)]
    overridden = {t.subject for t in applicable if t.waterbody_slug}
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": dataset_version,
        "waterbody": _waterbody_info(rows[0]),
        "organizations": _organizations(rows),
        "sites": _sites(rows),
        "methods": _methods(rows),
        "thresholds": [
            t.payload() for t in applicable if t.waterbody_slug or t.subject not in overridden
        ],
        "series": [
            {**attributes, "points": [_point(row) for row in members]}
            for attributes, members in series
        ],
    }
    points = sum(len(members) for _, members in series)
    return _json_artifact(f"waterbody_{slug}", payload, points)


def _waterbody_summary(rows: list[PublicResult], artifact_path: str) -> dict[str, Any]:
    dates = [row.date for row in rows]
    return {
        **_waterbody_info(rows[0]),
        "artifact": artifact_path,
        "result_count": len(rows),
        "first_date": min(dates).isoformat(),
        "last_date": max(dates).isoformat(),
        "sites": _sites(rows),
        "organizations": _organizations(rows),
        "parameters": sorted({_label(row) for row in rows}),
    }


# --- Summary and Consent Judgment -------------------------------------------------------------


def _summary_artifact(
    by_waterbody: dict[str, list[PublicResult]],
    thresholds: list[_PublicThreshold],
    dataset_version: str,
) -> _Artifact:
    waterbodies = []
    for rows in by_waterbody.values():
        kpis = []
        for attributes, members in _series(rows):
            latest_date = members[-1].date
            kpis.append(
                {
                    **attributes,
                    "result_count": len(members),
                    "latest_date": latest_date.isoformat(),
                    # A list because one date can hold a full depth profile.
                    "latest": [_point(row) for row in members if row.date == latest_date],
                }
            )
        waterbodies.append({**_waterbody_info(rows[0]), "kpis": kpis})
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": dataset_version,
        "waterbodies": waterbodies,
        "consent_judgment": _consent_judgment(by_waterbody, thresholds),
    }
    return _json_artifact("summary_latest", payload, sum(len(w["kpis"]) for w in waterbodies))


def _consent_judgment(
    by_waterbody: dict[str, list[PublicResult]], thresholds: list[_PublicThreshold]
) -> dict[str, Any] | None:
    limit = next((t for t in thresholds if t.basis.startswith(CONSENT_JUDGMENT)), None)
    if limit is None or limit.waterbody_slug is None or limit.max_value is None:
        return None
    # The judgment limits the volume-weighted mean, not the surface, mid or bottom samples.
    rows = [
        r
        for r in by_waterbody.get(limit.waterbody_slug, ())
        if limit.applies_to(r)
        and r.method_identifier == VOLUME_WEIGHTED_TP_METHOD
        and not r.is_quality_control
    ]
    samples = [(r.date, r.result_value) for r in rows if r.result_value is not None]
    if not samples:
        return None
    return {
        "waterbody": limit.waterbody_slug,
        "limit": limit.max_value,
        "unit": limit.unit_code,
        "target_attainment_pct": CONSENT_JUDGMENT_TARGET_PCT,
        "basis": limit.basis,
        "calculation": (
            "Percent of days at or below the limit. Days between samples are linearly "
            "interpolated, as in the PLIA workbook's annual % Attain column."
        ),
        "non_detects_excluded": len(rows) - len(samples),
        **attainment(samples, limit.max_value),
    }


def attainment(samples: Sequence[tuple[dt.date, float]], limit: float) -> dict[str, Any]:
    """Daily attainment by calendar year and over windows ending at the latest sample."""
    by_date: dict[dt.date, list[float]] = defaultdict(list)
    for day, value in samples:
        by_date[day].append(value)
    means = sorted((day, math.fsum(values) / len(values)) for day, values in by_date.items())

    daily: dict[dt.date, float] = {}
    for (start, first), (end, last) in pairwise(means):
        span = (end - start).days
        for offset in range(span):
            daily[start + dt.timedelta(days=offset)] = first + (last - first) * offset / span
    latest_date, latest_value = means[-1]
    daily[latest_date] = latest_value

    def evaluate(start: dt.date, end: dt.date) -> dict[str, Any]:
        values = [value for day, value in daily.items() if start <= day <= end]
        attained = sum(value <= limit for value in values)
        pct = 100 * attained / len(values)
        return {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "days_in_period": (end - start).days + 1,
            "days_evaluated": len(values),
            "days_attained": attained,
            "attainment_pct": round(pct, 2),
            "meets_target": pct >= CONSENT_JUDGMENT_TARGET_PCT,
            "mean": round(math.fsum(values) / len(values), 4),
            "sample_count": sum(start <= day <= end for day, _ in means),
        }

    return {
        "latest": {
            "date": latest_date.isoformat(),
            "value": latest_value,
            "exceeds_limit": latest_value > limit,
        },
        "calendar_years": [
            {"year": year, **evaluate(dt.date(year, 1, 1), dt.date(year, 12, 31))}
            for year in sorted({day.year for day in daily})
        ],
        "rolling_windows": [
            {
                "window_days": days,
                **evaluate(latest_date - dt.timedelta(days=days - 1), latest_date),
            }
            for days in ROLLING_WINDOW_DAYS
        ],
    }


# --- Correction log and CSV -------------------------------------------------------------------


def _correction_log_artifact(
    corrections: list[PublicCorrection], logs: list[RemediationLog], dataset_version: str
) -> _Artifact:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": dataset_version,
        "result_corrections": [
            {
                "source_record_id": c.result.source_record_id,
                "organization": c.result.org_identifier,
                "waterbody": c.result.waterbody_slug,
                "site": c.result.location_identifier,
                "sample_date": c.result.date.isoformat(),
                "parameter": _label(c.result),
                "unit": c.result.unit_code,
                "version": c.version,
                "corrected_at": c.corrected_at.isoformat(),
                "reason": c.reason,
                "prior_values": c.prior_values,
                "current_value": c.result.result_value,
            }
            for c in corrections
        ],
        "workbook_corrections": [
            {
                "source_filename": log.source_filename,
                "source_sha256": log.source_sha256,
                "dataset_version": log.dataset_version,
                "entries": [entry.model_dump(mode="json") for entry in log.entries],
            }
            for log in logs
        ],
    }
    count = len(corrections) + sum(len(log.entries) for log in logs)
    return _json_artifact("correction_log", payload, count)


_RESULTS_HEADER = (
    "dataset_version",
    "license",
    "organization_identifier",
    "organization_name",
    "source_system",
    "source_dataset",
    "source_file_sha256",
    "source_record_id",
    "project_identifier",
    "waterbody_slug",
    "waterbody_name",
    "site_identifier",
    "site_name",
    "latitude",
    "longitude",
    "activity_identifier",
    "activity_type",
    "sample_date",
    "relative_depth",
    "depth_m",
    "hydrologic_event",
    "characteristic_name",
    "sample_fraction",
    "result_value",
    "unit",
    "result_value_text",
    "detection_condition",
    "result_value_type",
    "method_context",
    "method_identifier",
    "method_name",
    "method_grandfathered",
    "correction_version",
)


def _results_rows(
    results: list[PublicResult],
    corrections: list[PublicCorrection],
    dataset_version: str,
    license_id: str | None,
) -> list[Sequence[Any]]:
    versions: dict[uuid.UUID, int] = {}
    for item in corrections:
        versions[item.result.result_id] = max(item.version, versions.get(item.result.result_id, 0))
    rows: list[Sequence[Any]] = [_RESULTS_HEADER]
    for r in results:
        rows.append(
            (
                dataset_version,
                license_id,
                r.org_identifier,
                r.org_name,
                r.source_system,
                r.source_dataset,
                r.source_file_sha256,
                r.source_record_id,
                r.project_identifier,
                r.waterbody_slug,
                r.waterbody_name,
                r.location_identifier,
                r.location_name,
                r.latitude,
                r.longitude,
                r.activity_identifier,
                r.activity_type,
                r.date.isoformat(),
                r.relative_depth,
                r.result_depth_m,
                r.hydrologic_event,
                r.characteristic_name,
                r.sample_fraction,
                r.result_value,
                r.unit_code,
                r.result_value_text,
                r.detection_condition,
                r.result_value_type,
                r.method_context,
                r.method_identifier,
                r.method_name,
                str(r.method_grandfathered).lower(),
                versions.get(r.result_id, 0),
            )
        )
    return rows
