"""Public renderings of the correction log. Equal logs always render to equal text."""

from __future__ import annotations

import json

from ..contracts import CorrectionLog, DefectEntry

MAX_CELL_REFS = 12  # the Markdown is for reading; the JSON carries every reference


def render_correction_log_json(log: CorrectionLog) -> str:
    """The complete log as key-sorted JSON."""
    payload = log.model_dump(mode="json")
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"


def render_correction_log_markdown(log: CorrectionLog) -> str:
    """A summary table followed by one section per defect."""
    lines = [
        "# Data correction log",
        "",
        f"- **Dataset version:** {_text(log.dataset_version)}",
        f"- **Source workbook:** {_text(log.source_filename)}",
        f"- **Source SHA-256:** `{log.source_sha256}`",
        f"- **Generated:** {log.generated_at.isoformat()}",
        f"- **Defects corrected or flagged:** {log.total_defects}",
        "",
    ]
    if not log.entries:
        return "\n".join([*lines, "No defects were found in this workbook.", ""])
    lines += [
        "| ID | Defect | Worksheet | Severity | Action | Affected | BCD review |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in log.entries:
        cells = (
            entry.defect_id,
            entry.title,
            entry.sheet,
            entry.severity,
            entry.action,
            _affected(entry),
            "Required" if entry.requires_bcd_review else "No",
        )
        lines.append(f"| {' | '.join(map(_text, cells))} |")
    for entry in log.entries:
        lines += [
            "",
            f"## {entry.defect_id}: {_text(entry.title)}",
            "",
            _text(entry.rationale),
            "",
            f"- **Before:** {_text(entry.raw_sample)}",
            f"- **After:** {_text(entry.remediated_sample)}",
        ]
        if entry.cell_refs:
            lines.append(f"- **Cells:** {_text(_cells(entry.cell_refs))}")
    return "\n".join([*lines, ""])


def _affected(entry: DefectEntry) -> str:
    unit = getattr(entry, "affected_unit", "")
    return f"{entry.affected_count} {unit}".strip()


def _cells(refs: list[str]) -> str:
    hidden = len(refs) - MAX_CELL_REFS
    shown = ", ".join(refs[:MAX_CELL_REFS])
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def _text(value: str) -> str:
    """Workbook text made safe for a table cell: one line, no live Markdown or HTML."""
    escaped = " ".join(value.split()).replace("&", "&amp;").replace("<", "&lt;")
    for character in "\\|*_`[]":
        escaped = escaped.replace(character, f"\\{character}")
    return escaped
