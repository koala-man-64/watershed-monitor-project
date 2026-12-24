"""Deterministic, logged correction of the 14 audited workbook defects."""

from .pipeline import remediate_workbook
from .report import render_correction_log_json, render_correction_log_markdown

__all__ = [
    "remediate_workbook",
    "render_correction_log_json",
    "render_correction_log_markdown",
]
