"""The deterministic gate every bi-weekly lab or sonde file passes before a release.

A record is either accepted or quarantined; nothing is corrected or dropped here, and the caller's
records are never changed. Each finding says what was seen, so a person can release the record or
send it back to the lab.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from math import isclose
from statistics import fmean, stdev
from typing import Any, Literal, NamedTuple

from ..contracts import (
    LakeChemistryRecord,
    LakeProbeRecord,
    StreamChemistryRecord,
    StreamProbeRecord,
)
from ..db.seed import LAKE_ALIAS
from ..remediate.rules import decode_excel_number
from .parsers import (
    FLAG_AVERAGE_NOT_REPRODUCED,
    FLAG_LAB_EXCLUDED,
    FLAG_SUMMARY_MISMATCH,
    IntakeRecord,
    agrees_at_entry_precision,
    cell_date,
    decimal_places,
)

TRIPLICATE_RSD_LIMIT = 0.15
STORM_TP_UG_L = 25.0
CROSS_SITE_REL_TOL = 1e-12
#: Lab values are typed to 0.01, where two sites often agree; only longer ones say anything.
HIGH_PRECISION_DECIMALS = 5
#: Before the program began. Excel's misread serials land in 1900.
EARLIEST_SAMPLE_DATE = date(1980, 1, 1)

#: Physically possible values in the contract's units. Bounds sit outside everything measured since
#: 1990, except for zeros typed where nothing was measured.
PHYSICAL_RANGES: dict[str, tuple[float, float]] = {
    "vol_wt_tp": (0.0, 500.0),
    "sur_tp": (0.0, 500.0),
    "mid_tp": (0.0, 500.0),
    "bot_tp": (0.0, 500.0),
    "tp_ug_l": (0.0, 500.0),
    "tdp": (0.0, 500.0),
    "no3": (0.0, 10_000.0),
    "chl": (0.0, 300.0),
    "secchi_ft": (0.0, 60.0),
    # A sonde reads slightly below zero in water without oxygen.
    "do_mg_l": (-0.5, 20.0),
    "temp_f": (31.0, 95.0),
    "ph": (5.0, 10.5),
    "cond_us_cm": (0.0, 2_000.0),
    "orp_mv": (-800.0, 1_200.0),
    "depth_ft": (0.0, 100.0),
}
#: How findings name what was measured. Reviewers and visitors read them.
_NAMES = {
    "vol_wt_tp": "Volume-weighted TP",
    "tdp": "Dissolved phosphorus",
    "no3": "Nitrate",
    "chl": "Chlorophyll",
    "secchi_ft": "Secchi depth",
    "do_mg_l": "Oxygen",
    "temp_f": "Temperature",
    "ph": "pH",
    "cond_us_cm": "Conductivity",
    "orp_mv": "ORP",
    "depth_ft": "Depth",
}
_TP_PARAMETERS = {"sur_tp", "mid_tp", "bot_tp", "tp_ug_l"}
_PROBE_FIELDS = ("do_mg_l", "temp_f", "ph", "cond_us_cm", "orp_mv")


@dataclass(frozen=True)
class QaFinding:
    code: str
    message: str
    blocking: bool
    evidence: dict[str, Any]


@dataclass(frozen=True)
class QaDecision:
    #: A copy of the submitted record; a quarantined one also carries a ``qa:<code>`` flag.
    record: IntakeRecord
    findings: tuple[QaFinding, ...]
    routed_to_wet_weather: bool

    @property
    def status(self) -> Literal["accepted", "quarantined"]:
        return "quarantined" if any(f.blocking for f in self.findings) else "accepted"


@dataclass(frozen=True)
class IntakeQaReport:
    decisions: tuple[QaDecision, ...]

    @property
    def accepted(self) -> list[IntakeRecord]:
        return [d.record for d in self.decisions if d.status == "accepted"]

    @property
    def quarantined(self) -> list[IntakeRecord]:
        return [d.record for d in self.decisions if d.status == "quarantined"]

    @property
    def verdict(self) -> Literal["accepted", "quarantined"]:
        """``accepted`` only when every record was; a file with no records proves nothing."""
        return "accepted" if self.decisions and not self.quarantined else "quarantined"

    def summary(self) -> dict[str, Any]:
        """JSON-ready form for the custody manifest."""
        return {
            "verdict": self.verdict,
            "accepted": len(self.accepted),
            "quarantined": len(self.quarantined),
            "routed_to_wet_weather": sum(d.routed_to_wet_weather for d in self.decisions),
            "findings": dict(
                sorted(Counter(f.code for d in self.decisions for f in d.findings).items())
            ),
            "details": [
                {
                    "record": describe(d.record),
                    "source_ref": d.record.source_ref,
                    "status": d.status,
                    "code": f.code,
                    "message": f.message,
                    "evidence": f.evidence,
                }
                for d in self.decisions
                for f in d.findings
            ],
        }


def evaluate_intake_qa(
    records: Iterable[IntakeRecord],
    existing_records: Iterable[IntakeRecord] | None = None,
    *,
    as_of: date | None = None,
) -> IntakeQaReport:
    """Judge ``records``, comparing them with each other and with ``existing_records``.

    ``as_of`` is the day the file was received, today unless given; later sample dates are typos.
    """
    submitted = list(records)
    latest = as_of or date.today()
    incoming = [entry for r in submitted for entry in _entries(r)]
    on_file = [entry for r in existing_records or () for entry in _entries(r)]
    same_sample = _index(incoming, lambda e: e.sample_key)
    same_sample_on_file = _index(on_file, lambda e: e.sample_key)
    same_day_tp = _index(
        (e for e in (*incoming, *on_file) if e.parameter in _TP_PARAMETERS), lambda e: e.day
    )

    decisions = []
    for record in submitted:
        findings = [*_date_findings(record, latest), *_value_findings(record)]
        findings += _replicate_findings(record)
        for entry in _entries(record):
            findings += _repeat_findings(entry, same_sample, same_sample_on_file)
            if entry.parameter in _TP_PARAMETERS:
                findings += _cross_site_findings(entry, same_day_tp.get(entry.day, []))
        copy = record.model_copy(deep=True)
        is_wet = isinstance(copy, StreamChemistryRecord) and (copy.tp_ug_l or 0) > STORM_TP_UG_L
        if is_wet:
            copy.is_storm = True  # what the extractor sets for samples in the Wet Weather TP sheet
        copy.flags += [
            f"qa:{code}" for code in dict.fromkeys(f.code for f in findings if f.blocking)
        ]
        decisions.append(QaDecision(copy, tuple(findings), is_wet))
    return IntakeQaReport(tuple(decisions))


def relative_standard_deviation(values: Iterable[float]) -> float | None:
    """Sample standard deviation (n - 1) over the mean; None when either is undefined."""
    numbers = list(values)
    if len(numbers) < 2 or (mean := fmean(numbers)) <= 0:
        return None
    return stdev(numbers) / mean


def describe(record: IntakeRecord) -> str:
    """One line naming the sample, e.g. ``Stone 2026-08-13 tp_ug_l``."""
    parts = [_site(record), str(record.sample_date)]
    if isinstance(record, LakeProbeRecord):
        parts.append(f"{record.depth_ft:g} ft")
    parts.append(next(iter(_measurements(record))) if _is_chemistry(record) else "probe")
    return " ".join(parts)


# --- Looking up samples --------------------------------------------------------------------------


class _Entry(NamedTuple):
    """One sample: a chemistry result, or a whole probe reading (``value`` None)."""

    record: IntakeRecord
    site: str
    day: date | None
    parameter: str
    depth: float | str | None
    value: float | None

    @property
    def sample_key(self) -> tuple[Any, ...]:
        return (self.site.casefold(), self.day, self.parameter, self.depth)


def _entries(record: IntakeRecord) -> list[_Entry]:
    depth: float | str | None = None
    if isinstance(record, LakeProbeRecord):
        depth = record.depth_ft
    elif isinstance(record, LakeChemistryRecord) and record.parameter not in _TP_PARAMETERS:
        depth = record.depth_label  # a TP layer is already named by its parameter
    if _is_chemistry(record):
        ((parameter, value),) = _measurements(record).items()
    else:
        parameter, value = "probe", None
    return [_Entry(record, _site(record), record.sample_date, parameter, depth, value)]


def _index(entries: Iterable[_Entry], key: Any) -> dict[Any, list[_Entry]]:
    grouped = defaultdict(list)
    for entry in entries:
        if entry.day is not None:
            grouped[key(entry)].append(entry)
    return grouped


def _site(record: IntakeRecord) -> str:
    return getattr(record, "site", LAKE_ALIAS)


def _is_chemistry(record: IntakeRecord) -> bool:
    return isinstance(record, LakeChemistryRecord | StreamChemistryRecord)


def _measurements(record: IntakeRecord) -> dict[str, float | None]:
    if isinstance(record, LakeChemistryRecord):
        return {record.parameter: record.value}
    if isinstance(record, StreamChemistryRecord):
        return {"tp_ug_l": record.tp_ug_l}
    names = _PROBE_FIELDS + (("depth_ft",) if isinstance(record, LakeProbeRecord) else ())
    return {name: getattr(record, name, None) for name in names}


# --- Rules ---------------------------------------------------------------------------------------


def _blocking(code: str, message: str, **evidence: Any) -> QaFinding:
    return QaFinding(code, message, True, evidence)


def _notice(code: str, message: str, **evidence: Any) -> QaFinding:
    return QaFinding(code, message, False, evidence)


def _date_findings(record: IntakeRecord, latest: date) -> list[QaFinding]:
    day = record.sample_date
    if day is None:
        return [_blocking("missing_date", "The sample has no usable date")]
    if not EARLIEST_SAMPLE_DATE <= day <= latest:
        when = "before monitoring began" if day < EARLIEST_SAMPLE_DATE else "in the future"
        return [_blocking("implausible_date", f"The sample date {day} is {when}")]
    return []


def _value_findings(record: IntakeRecord) -> list[QaFinding]:
    findings = []
    values = _measurements(record)
    raw_probe = getattr(record, "raw_readings", {})
    if isinstance(record, StreamProbeRecord):
        raw_probe = {"do_mg_l": record.raw_do, **raw_probe}
    for name, value in values.items():
        if value is None:
            raw = record.raw_value if _is_chemistry(record) else raw_probe.get(name)
            findings += _missing_value_findings(name, raw, required=_is_chemistry(record))
            continue
        low, high = PHYSICAL_RANGES[name]
        label = _NAMES.get(name, "TP")
        # Zero is a real reading for depth and ORP, and for oxygen at the bottom of the lake.
        zero_is_real = name in ("depth_ft", "orp_mv") or (
            name == "do_mg_l" and isinstance(record, LakeProbeRecord)
        )
        if value == 0 and not zero_is_real:
            findings.append(
                _blocking("zero_padding", f"{label} is 0, which stands for 'not measured'")
            )
        elif not low <= value <= high:
            findings.append(
                _blocking(
                    "out_of_range",
                    f"{label} = {value:g} is outside {low:g} to {high:g}",
                    value=value,
                )
            )
    if not _is_chemistry(record) and all(values.get(name) is None for name in _PROBE_FIELDS):
        findings.append(_blocking("no_readings", "The probe row holds no readings"))
    return findings


def _missing_value_findings(name: str, raw: Any, *, required: bool) -> list[QaFinding]:
    text, label = str(raw or "").strip(), _NAMES.get(name, "TP")
    if cell_date(text) and (number := decode_excel_number(text)) is not None:
        return [
            _blocking(
                "date_formatted_value",
                f"{label} arrived as the date {text}; the number behind it is {number:g}",
                raw=text,
                decoded=number,
            )
        ]
    if text:
        return [_blocking("not_a_number", f"{label} is the text {text!r}", raw=text)]
    return [_blocking("missing_value", f"{label} has no value")] if required else []


def _replicate_findings(record: IntakeRecord) -> list[QaFinding]:
    findings = []
    if FLAG_AVERAGE_NOT_REPRODUCED in record.flags:
        findings.append(
            _blocking(
                "average_not_reproduced",
                "The lab's average is not the mean of any combination of its bottles",
            )
        )
    if FLAG_SUMMARY_MISMATCH in record.flags:
        findings.append(
            _blocking(
                "summary_mismatch",
                "The lab's results summary shows a different value than the bottles for this site",
                summary_value=getattr(record, "lab_summary_value", None),
            )
        )
    replicates = getattr(record, "replicates", None)
    if not replicates:
        return findings
    measured = [r["tp_ug_l"] for r in replicates if r["tp_ug_l"] is not None]
    if len(measured) != 3:
        findings.append(
            _notice("not_a_triplicate", f"{len(measured)} bottles were measured instead of 3")
        )
    rsd = relative_standard_deviation(measured)
    if rsd is not None and rsd > TRIPLICATE_RSD_LIMIT:
        kept = [r["tp_ug_l"] for r in replicates if r.get("used")]
        excluded = [r["bottle"] for r in replicates if not r.get("used")]
        message = f"The bottles differ by {rsd:.1%} RSD (limit {TRIPLICATE_RSD_LIMIT:.0%})"
        kept_rsd = relative_standard_deviation(kept)
        if FLAG_LAB_EXCLUDED in record.flags and kept_rsd is not None:
            message += (
                f". The lab left out bottle {', '.join(map(str, excluded))}; "
                f"the bottles it kept differ by {kept_rsd:.1%}"
            )
        findings.append(
            _blocking(
                "replicate_rsd",
                message,
                rsd=rsd,
                bottles={str(r["bottle"]): r["tp_ug_l"] for r in replicates},
                excluded_by_lab=excluded if FLAG_LAB_EXCLUDED in record.flags else [],
                rsd_of_kept_bottles=kept_rsd,
                lab_notes=getattr(record, "lab_notes", []),
            )
        )
    return findings


def _repeat_findings(
    entry: _Entry,
    batch: dict[Any, list[_Entry]],
    on_file: dict[Any, list[_Entry]],
) -> list[QaFinding]:
    """Importing a sample twice doubles its weight in every average, as audit DEF-05 did."""
    findings = []
    if len(batch.get(entry.sample_key, ())) > 1:
        findings.append(
            _blocking("repeated_in_file", "This file holds the same site, date and depth twice")
        )
    if earlier := on_file.get(entry.sample_key):
        known = earlier[0]
        agrees = (
            None
            if None in (entry.value, known.value)
            else agrees_at_entry_precision(entry.value, known.value)
        )
        message = "This sample is already on file"
        if agrees is not None:
            message += " with the same value" if agrees else f" with the value {known.value:g}"
        findings.append(
            _blocking(
                "already_on_file",
                message,
                on_file=known.record.source_ref,
                on_file_value=known.value,
                agrees=agrees,
            )
        )
    return findings


def _cross_site_findings(entry: _Entry, same_day: list[_Entry]) -> list[QaFinding]:
    """One long decimal at two sites on one day (audit DEF-06, e.g. Stone and Burnt Mill 2026-12-04).

    That can be a paste error, but it is not proof of one. The lab computes TP from absorbance read
    to 0.001, so results from one run fall on a grid about 0.058 ug/L apart and two sites whose
    absorbances add up alike get the same digits. ``independent_replicates`` tells the reviewer
    whether each site has bottles of its own that average to the value.
    """
    if entry.value is None or decimal_places(entry.value) < HIGH_PRECISION_DECIMALS:
        return []
    twins = [
        other
        for other in same_day
        if other.site.casefold() != entry.site.casefold()
        and other.value is not None
        and isclose(entry.value, other.value, rel_tol=CROSS_SITE_REL_TOL)
    ]
    if not twins:
        return []
    independent = all(_have_own_bottles(entry.record, twin.record) for twin in twins)
    message = f"{entry.value!r} was also reported for {', '.join(sorted({t.site for t in twins}))}"
    message += (
        "; each site has its own bottles averaging to it, so this looks like coincidence"
        if independent
        else "; check the lab sheet for a value pasted under the wrong site"
    )
    return [
        _blocking(
            "cross_site_duplicate",
            message,
            value=entry.value,
            sites=sorted({entry.site, *(t.site for t in twins)}),
            independent_replicates=independent,
        )
    ]


def _have_own_bottles(first: Any, second: Any) -> bool:
    bottles = []
    for record in (first, second):
        used = [r for r in getattr(record, "replicates", None) or () if r.get("used")]
        average = getattr(record, "tp_ug_l", None) or getattr(record, "value", None)
        if len(used) < 2 or not isclose(fmean(r["tp_ug_l"] for r in used), average, rel_tol=1e-9):
            return False
        bottles.append({r["bottle"] for r in used})
    return None not in bottles[0] | bottles[1] and bottles[0].isdisjoint(bottles[1])
