"""One call from a raw ``WorkbookExtract`` to a corrected dataset and its correction log."""

from __future__ import annotations

from datetime import datetime

from ..contracts import CorrectionLog, RemediatedDataset, WorkbookExtract
from .rules import RULES


def remediate_workbook(
    extract: WorkbookExtract,
    dataset_version: str = "2026.12.04-p0",
    generated_at: datetime | None = None,
) -> RemediatedDataset:
    """Apply every rule to a private copy of ``extract``; the caller's object is never changed.

    The log lists only defects that were found, in defect order. ``generated_at`` defaults to the
    extraction time rather than the clock, so equal inputs always give an equal log.

    Remediating an already remediated extract is a no-op with an empty log and no quarantined
    records, so keep the first run's result: its flags stay on the records, but its log does not.
    """
    working = extract.model_copy(deep=True)
    results = [result for rule in RULES if (result := rule(working)) is not None]
    entries = sorted((result.entry for result in results), key=lambda entry: entry.defect_id)
    return RemediatedDataset(
        extract=working,
        correction_log=CorrectionLog(
            dataset_version=dataset_version,
            source_filename=extract.source_filename,
            source_sha256=extract.source_sha256,
            generated_at=generated_at or extract.extracted_at,
            total_defects=len(entries),
            total_affected_records=sum(entry.affected_count for entry in entries),
            entries=entries,
        ),
        quarantined_records=[item for result in results for item in result.quarantined],
    )
