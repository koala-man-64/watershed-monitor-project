"""Deterministic remediation rules for the 14 audited workbook defects (DEF-01..DEF-14).

Each ``remediate_def_NN`` corrects the extract it is given *in place* and returns a ``RuleResult``,
or ``None`` when that defect is not present. ``pipeline.remediate_workbook`` owns the deep copy that
protects the caller's extract.

Rules decide from the data alone, and leave it in a state they no longer match, so remediating an
already remediated extract changes nothing and logs nothing.

Keys read from the contract's untyped fields:

* ``raw_error_cells[]``: ``sheet``, ``cell`` and the error token under any other key.
* ``annual_summary_cells`` / ``metadata["lake_chemistry_summary"]``: A1 reference -> value, or
  -> ``{"value": ...}``.
* ``moving_average_anomalies[]``: ``cell``, ``raw_value``. ``long_term_trend_errors[]``: ``cell``
  and the error token under any other key.
* ``metadata["lake_probe_bloat"]``: ``orphan_cells``, ``bounded_cells``, ``total_cells``.
* ``lake_tp_calibration_meta``: ``value`` (or ``raw_sse``) and ``formula`` of the legacy sum.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from math import fsum, isclose, isfinite
from statistics import fmean, median, stdev
from typing import Any, NamedTuple

from openpyxl.utils import column_index_from_string, get_column_letter

from ..contracts import (
    DefectEntry,
    LakeProbeRecord,
    StreamChemistryRecord,
    StreamProbeRecord,
    WorkbookExtract,
)

FLAG_DO_REPAIRED = "repaired_1900_date_do"
FLAG_DATE_REPAIRED = "repaired_serial_date"
FLAG_SITE_ALIAS = "site_alias_normalized"
FLAG_CROSS_SITE_DUPLICATE = "quarantined_cross_site_duplicate"
FLAG_PROBE_DATE_OFFSET = "probe_chemistry_date_offset_1d"
FLAG_COND_OUTLIER = "cond_outlier_review"
FLAG_MISSING_PROBE = "missing_probe"

SITE_ALIASES = {"NewSite4": "Bilxer Creek"}
TP_ATTAINMENT_UG_L = 8.0
MAX_PLAUSIBLE_DO_MG_L = 25.0  # well above cold-water saturation; rejects misread serials
STONE_COND_FLOOR_US_CM = 220.0
LAKE_PROBE_MAX_ROW = 5000
LAKE_PROBE_MAX_COL = 30

EXCEL_ERRORS = frozenset({"#REF!", "#DIV/0!", "#N/A", "#VALUE!", "#NAME?", "#NUM!", "#NULL!"})


class RuleResult(NamedTuple):
    entry: DefectEntry
    quarantined: tuple[dict[str, Any], ...] = ()


# --- Shared helpers ----------------------------------------------------------------------------


def excel_1900_serial(moment: datetime) -> float:
    """The number behind a cell that Excel displays as ``moment``.

    Excel counts 1900-01-01 as day 1 but also counts a 1900-02-29 that never existed, so the epoch
    is 1899-12-31 before March 1900 and 1899-12-30 from then on. Using the usual 1899-12-30 for a
    January 1900 date would overstate every recovered measurement by exactly 1.
    """
    epoch = datetime(1899, 12, 31) if moment < datetime(1900, 3, 1) else datetime(1899, 12, 30)
    return round((moment - epoch) / timedelta(days=1), 6)


def _parse_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.strip()).replace(tzinfo=None)
    except ValueError:
        return None


def _number(cell: Any) -> float | None:
    """A finite number from a scalar, numeric text or a ``{"value": ...}`` cell description."""
    if isinstance(cell, dict):
        cell = cell.get("value")
    if cell is None or isinstance(cell, bool):
        return None
    try:
        value = float(cell)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) else None


def decode_excel_number(raw: Any) -> float | None:
    """The number in ``raw``, whether it is still numeric or was rendered as an ISO date."""
    value = _number(raw)
    if value is not None:
        return value
    moment = _parse_iso(raw)
    return excel_1900_serial(moment) if moment else None


def _site_key(site: str) -> str:
    return "".join(site.split()).casefold()


def _flag(record: Any, flag: str) -> None:
    if flag not in record.flags:
        record.flags.append(flag)


def _ref(record: Any) -> str:
    return record.source_ref.rpartition("!")[2] or f"row {record.row_num}"


_A1_RANGE = re.compile(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?")


def compress_refs(refs: Iterable[str]) -> list[str]:
    """Merge adjacent A1 references into blocks: ``DS8, DS9, DS10`` -> ``DS8:DS10``."""
    boxes, other = set(), set()
    for ref in refs:
        match = _A1_RANGE.fullmatch(ref)
        if match is None:
            other.add(ref)
            continue
        first, top, last, bottom = match.groups()
        left = column_index_from_string(first)
        right = column_index_from_string(last) if last else left
        boxes.add(((left, right), (int(top), int(bottom or top))))
    # Join rows within equal column spans, then columns within equal row spans.
    by_rows = _join_spans(boxes)
    blocks = _join_spans((rows, columns) for columns, rows in by_rows)
    ranges = []
    for (top, bottom), (left, right) in sorted(blocks, key=lambda b: (b[1], b[0])):
        start = f"{get_column_letter(left)}{top}"
        end = f"{get_column_letter(right)}{bottom}"
        ranges.append(start if start == end else f"{start}:{end}")
    return ranges + sorted(other)


_Span = tuple[int, int]


def _join_spans(boxes: Iterable[tuple[_Span, _Span]]) -> list[tuple[_Span, _Span]]:
    """Join boxes that agree on the first span and are contiguous along the second."""
    joined: list[tuple[_Span, _Span]] = []
    for fixed, (low, high) in sorted(boxes):
        if joined and joined[-1][0] == fixed and joined[-1][1][1] + 1 == low:
            joined[-1] = (fixed, (joined[-1][1][0], high))
        else:
            joined.append((fixed, (low, high)))
    return joined


def _is_error(value: Any, tokens: frozenset[str] = EXCEL_ERRORS) -> bool:
    return isinstance(value, str) and value in tokens


def _without_errors(value: Any) -> Any:
    """``value`` with every Excel error token replaced by an explicit null."""
    if isinstance(value, dict):
        return {key: _without_errors(item) for key, item in value.items()}
    return None if _is_error(value) else value


class StrippedErrors(NamedTuple):
    count: int
    refs: list[str]


def _strip_errors(extract: WorkbookExtract, sheet: str, *tokens: str) -> StrippedErrors:
    """Take a sheet's error tokens off the active error surface.

    That surface is ``raw_error_cells`` plus the per-sheet ``error_cells`` tallies. The two describe
    the same cells, so the count is the larger one, not the sum.
    """
    wanted = frozenset(tokens)
    kept, refs = [], []
    for cell in extract.raw_error_cells:
        if cell.get("sheet") == sheet and any(_is_error(v, wanted) for v in cell.values()):
            refs.append(str(cell.get("cell", "")))
        else:
            kept.append(cell)
    extract.raw_error_cells = kept
    tallied = 0
    for summary in extract.sheet_summaries:
        if summary.name == sheet:
            tallied += sum(summary.error_cells.pop(token, 0) for token in sorted(wanted))
    return StrippedErrors(max(len(refs), tallied), [ref for ref in refs if ref])


# --- DEF-01 .. DEF-14 --------------------------------------------------------------------------


def remediate_def_01(extract: WorkbookExtract) -> RuleResult | None:
    """Stream Probe DO stored under a date format (Reynolds BK40:BK59) -> numeric mg/L."""
    repaired: list[tuple[StreamProbeRecord, float]] = []
    for record in extract.stream_probe:
        if FLAG_DO_REPAIRED in record.flags:
            continue
        shown_as_date = _parse_iso(record.raw_do)
        if shown_as_date is None and record.do_mg_l is not None:
            continue  # an ordinary number that was read as a number
        value = decode_excel_number(record.raw_do)
        if value is None or not 0 <= value <= MAX_PLAUSIBLE_DO_MG_L:
            continue
        record.do_mg_l = value
        _flag(record, FLAG_DO_REPAIRED)
        repaired.append((record, value))
    if not repaired:
        return None
    first, first_value = repaired[0]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-01",
            title="Dissolved oxygen readings formatted as January 1900 dates",
            sheet="Stream Probe",
            cell_refs=compress_refs(_ref(record) for record, _ in repaired),
            severity="high",
            action="repaired",
            affected_count=len(repaired),
            affected_unit="probe readings",
            raw_sample=f"{first.site} {first.sample_date}: DO shown as {first.raw_do}",
            remediated_sample=f"{first.site} {first.sample_date}: DO = {first_value:g} mg/L",
            rationale=(
                "Excel stores dates as day counts, so a DO value under a date format displays as a "
                "date in January 1900. The stored number is the measurement: whole days are the "
                "integer part and the time of day is the fraction."
            ),
            details={
                "readings_by_site": dict(sorted(Counter(r.site for r, _ in repaired).items()))
            },
        )
    )


def remediate_def_02(extract: WorkbookExtract) -> RuleResult | None:
    """Unformatted date serials in Stream Chemistry, and the NewSite4 -> Bilxer Creek alias.

    The alias is applied to every site-keyed record list so that joins by site still line up; the
    workbook's own label is kept in ``raw_site``.
    """
    aliases = {_site_key(raw): (raw, name) for raw, name in SITE_ALIASES.items()}
    samples: list[tuple[str, str]] = []
    refs, applied = [], {}
    dates_repaired = renamed = affected = 0
    for collection in ("stream_chemistry", "stream_probe", "wet_weather", "trib_regressions"):
        for record in getattr(extract, collection):
            before = f"{record.site}"
            alias = aliases.get(_site_key(record.site))
            if alias:
                record.raw_site = record.site
                record.site = alias[1]
                applied[record.raw_site] = alias[1]
                if hasattr(record, "flags"):
                    _flag(record, FLAG_SITE_ALIAS)
                renamed += 1
            repaired_date = None
            if collection == "stream_chemistry" and record.sample_date is None:
                repaired_date = _date_from_serial(record.raw_date)
                if repaired_date:
                    before += f", date {record.raw_date}"
                    record.sample_date = repaired_date
                    _flag(record, FLAG_DATE_REPAIRED)
                    dates_repaired += 1
            if alias or repaired_date:
                affected += 1
                after = record.site + (f", date {repaired_date}" if repaired_date else "")
                samples.append((before, after))
                if collection == "stream_chemistry":
                    refs.append(_ref(record))
    if not affected:
        return None
    if applied:
        extract.metadata["site_aliases_applied"] = {
            **extract.metadata.get("site_aliases_applied", {}),
            **applied,
        }
    return RuleResult(
        DefectEntry(
            defect_id="DEF-02",
            title="Bilxer Creek sample under a placeholder site name with an unformatted date",
            sheet="Stream Chemistry",
            cell_refs=compress_refs(refs),
            severity="medium",
            action="repaired",
            affected_count=affected,
            affected_unit="records",
            raw_sample=samples[0][0],
            remediated_sample=samples[0][1],
            rationale=(
                "The date cell holds a bare Excel serial (days since 1899-12-30), and Import Data "
                "O29 assigns the NewSite4 entry slot to Bilxer Creek. The original serial and site "
                "label are kept on each record."
            ),
            details={
                "dates_repaired": dates_repaired,
                "sites_renamed": renamed,
                "site_aliases": dict(sorted(applied.items())),
            },
        )
    )


def _date_from_serial(raw: str | None) -> date | None:
    """A 1980-2099 date from a serial; anything outside (a bare year, say) is not a sample date."""
    serial = _number(raw)
    if serial is None or not 29221 <= serial < 73051:
        return None
    return date(1899, 12, 30) + timedelta(days=int(serial))


SEDIMENT_AVG_KEY = "remediated_sediment_release_avg"


def remediate_def_03(extract: WorkbookExtract) -> RuleResult | None:
    """Annual Averages: typed-over sediment release average (E43) and stray constant (E38)."""
    cells = extract.annual_summary_cells
    releases = [
        r.sediment_release for r in extract.annual_averages if r.sediment_release is not None
    ]
    canonical = fmean(releases) if releases else None
    legacy, stray = _number(cells.get("E43")), _number(cells.get("E38"))
    legacy_wrong = (
        canonical is not None
        and legacy is not None
        and abs(legacy - canonical) > 0.05  # the sheet shows one decimal
        and cells.get(SEDIMENT_AVG_KEY) != canonical
    )
    if not legacy_wrong and stray is None:
        return None
    if canonical is not None:
        cells[SEDIMENT_AVG_KEY] = canonical
    if stray is not None:
        del cells["E38"]
    raw = [f"E43={legacy:g}"] if legacy_wrong else []
    raw += [f"E38={stray:g}"] if stray is not None else []
    mean_text = "not computable" if canonical is None else f"{canonical:.4f}"
    return RuleResult(
        DefectEntry(
            defect_id="DEF-03",
            title="Hardcoded sediment release average",
            sheet="Annual Averages",
            cell_refs=[ref.partition("=")[0] for ref in raw],
            severity="high",
            action="repaired",
            affected_count=len(raw),
            affected_unit="summary cells",
            raw_sample=", ".join(raw),
            remediated_sample=f"mean of {len(releases)} years = {mean_text}",
            rationale=(
                "E43 is a typed constant where its neighbours are AVERAGE formulas, so it no "
                "longer follows the annual column. The mean is recomputed from every year with a "
                "value; E38 is an unlabelled leftover that nothing should read."
            ),
            details={
                "raw_e43": legacy,
                "raw_e38": stray,
                "recomputed_mean": canonical,
                "years_averaged": len(releases),
            },
        )
    )


def remediate_def_04(extract: WorkbookExtract) -> RuleResult | None:
    """Annual Averages: 0 entered for years a stream site was not monitored -> null."""
    nullified = []
    for record in extract.annual_averages:
        for site, value in record.stream_tp_by_site.items():
            if value == 0:
                record.stream_tp_by_site[site] = None
                nullified.append({"site": site, "year": record.year, "row_num": record.row_num})
    if not nullified:
        return None
    nullified.sort(key=lambda item: (item["site"], item["year"]))
    site_years = [f"{item['site']} {item['year']}" for item in nullified]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-04",
            title="Unmonitored stream-years recorded as zero phosphorus",
            sheet="Annual Averages",
            cell_refs=[f"{item['site']} (row {item['row_num']})" for item in nullified],
            severity="high",
            action="nullified",
            affected_count=len(nullified),
            affected_unit="site-years",
            raw_sample=f"{site_years[0]}: annual mean TP = 0",
            remediated_sample=f"{', '.join(site_years)}: null (not monitored)",
            rationale=(
                "A stream cannot average 0 ug/L total phosphorus; the zero stands for 'no samples' "
                "and drags down any average, minimum or trend that includes it."
            ),
            details={"nullified_site_years": nullified},
        )
    )


def remediate_def_05(extract: WorkbookExtract) -> RuleResult | None:
    """Lake Chemistry: Secchi rows entered twice with the same date, depth and value."""
    groups = defaultdict(list)
    for record in extract.lake_chemistry:
        if record.parameter == "secchi_ft" and record.value is not None:
            groups[(record.sample_date, record.depth_label or "", record.value)].append(record)
    dropped, pairs = set(), []
    for (day, _, value), records in sorted(groups.items()):
        keep, *duplicates = sorted(records, key=lambda r: r.row_num)
        for duplicate in duplicates:
            dropped.add(id(duplicate))
            pairs.append((day, value, keep, duplicate))
    if not pairs:
        return None
    extract.lake_chemistry = [r for r in extract.lake_chemistry if id(r) not in dropped]
    by_year = Counter(day.year for day, *_ in pairs)
    day, value, keep, duplicate = pairs[0]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-05",
            title="Secchi readings entered twice",
            sheet="Lake Chemistry",
            cell_refs=compress_refs(_ref(duplicate) for *_, duplicate in pairs),
            severity="medium",
            action="repaired",
            affected_count=len(pairs),
            affected_unit="duplicate rows",
            raw_sample=(
                f"{day}: Secchi {value:g} ft in rows {keep.row_num} and {duplicate.row_num}"
            ),
            remediated_sample=f"{day}: Secchi {value:g} ft kept once (row {keep.row_num})",
            rationale=(
                "Rows with an identical date, depth and reading carry no extra information but "
                "weight those days twice in every average. The first row is kept; "
                + ", ".join(
                    f"{count} removed for {year}" for year, count in sorted(by_year.items())
                )
                + "."
            ),
            details={
                "removed_by_year": {str(year): n for year, n in sorted(by_year.items())},
                "sample_dates": sorted({day.isoformat() for day, *_ in pairs}),
            },
        )
    )


def remediate_def_06(extract: WorkbookExtract) -> RuleResult | None:
    """Stream Chemistry: one lab result pasted under two sites on the same day.

    Nothing is deleted, because the workbook cannot say which site the result belongs to. Averages
    of a few two-decimal lab replicates also have long decimals (8.80666...) and can coincide by
    chance, so those matches are reported in the log details but not quarantined.
    """
    by_date = defaultdict(list)
    for record in extract.stream_chemistry:
        if record.sample_date and record.tp_ug_l is not None and _is_high_precision(record):
            by_date[record.sample_date].append(record)
    quarantined, coincidences, refs = [], [], []
    for day, records in sorted(by_date.items()):
        for group in _equal_value_groups(records):
            sites = sorted({r.site for r in group})
            if len({_site_key(site) for site in sites}) < 2:
                continue
            value = group[0].tp_ug_l
            if _is_replicate_mean(value):
                coincidences.append(
                    {"sample_date": day.isoformat(), "sites": sites, "tp_ug_l": value}
                )
                continue
            if all(FLAG_CROSS_SITE_DUPLICATE in r.flags for r in group):
                continue
            for record in group:
                _flag(record, FLAG_CROSS_SITE_DUPLICATE)
                refs.append(_ref(record))
            quarantined.append(
                {
                    "defect_id": "DEF-06",
                    "status": "pending_bcd_review",
                    "requires_bcd_review": True,
                    "sample_date": day.isoformat(),
                    "tp_ug_l": value,
                    "sites": sites,
                    "records": [
                        {
                            "site": r.site,
                            "row_num": r.row_num,
                            "source_ref": r.source_ref,
                            "tp_ug_l": r.tp_ug_l,
                            "raw_value": r.raw_value,
                        }
                        for r in group
                    ],
                    "question": "Which site was this result measured at?",
                }
            )
    if not quarantined:
        return None
    pairs = [f"{q['sample_date']} {' = '.join(q['sites'])} = {q['tp_ug_l']!r}" for q in quarantined]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-06",
            title="Identical full-precision results at two stream sites on one day",
            sheet="Stream Chemistry",
            cell_refs=compress_refs(refs),
            severity="critical",
            action="flagged",
            affected_count=len(refs),
            affected_unit="records",
            raw_sample=pairs[-1],
            remediated_sample=(
                f"{len(refs)} records in {len(quarantined)} groups kept, flagged "
                f"'{FLAG_CROSS_SITE_DUPLICATE}'"
            ),
            rationale=(
                "Two streams do not independently produce the same result to a dozen or more "
                "decimals, so one value of each group was most likely pasted under the wrong site. "
                "The workbook does not show which, so both are held for BCD to check against the "
                "lab sheets."
            ),
            requires_bcd_review=True,
            details={"groups": pairs, "replicate_mean_coincidences": coincidences},
        ),
        tuple(quarantined),
    )


def _decimals(text: str) -> int:
    try:
        exponent = Decimal(text.strip()).as_tuple().exponent
    except InvalidOperation:
        return 0
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _is_high_precision(record: StreamChemistryRecord) -> bool:
    return _decimals(record.raw_value or "") >= 6 or _decimals(repr(record.tp_ug_l)) > 4


def _is_replicate_mean(value: float) -> bool:
    """Whether ``value`` is the mean of up to six results reported to 0.01 ug/L."""
    totals = (value * n * 100 for n in range(1, 7))
    return any(abs(total - round(total)) < 1e-6 for total in totals)


def _equal_value_groups(
    records: list[StreamChemistryRecord],
) -> list[list[StreamChemistryRecord]]:
    groups: list[list[StreamChemistryRecord]] = []
    for record in sorted(records, key=lambda r: (r.tp_ug_l, r.site, r.row_num)):
        if groups and record.tp_ug_l - groups[-1][-1].tp_ug_l <= 1e-12:
            groups[-1].append(record)
        else:
            groups.append([record])
    return [sorted(group, key=lambda r: (r.site, r.row_num)) for group in groups]


LAKE_STATS_KEY = "lake_chemistry_remediated_stats"


def remediate_def_07(extract: WorkbookExtract) -> RuleResult | None:
    """Lake Chemistry: broken and disagreeing chart averages -> one annual statistic per year."""
    summary = extract.metadata.get("lake_chemistry_summary") or {}
    clean_summary = _without_errors(summary)
    stripped = _strip_errors(extract, "Lake Chemistry", "#DIV/0!")
    stats = annual_lake_tp_stats(extract)
    bm1, bx3 = _number(summary.get("BM1")), _number(summary.get("BX3"))
    mismatch = (
        bm1 is not None
        and bx3 is not None
        and not isclose(bm1, bx3, abs_tol=1e-6)
        and extract.metadata.get(LAKE_STATS_KEY) != stats
    )
    broken = stripped.count or int(clean_summary != summary)
    if not broken and not mismatch:
        return None
    if summary:
        extract.metadata["lake_chemistry_summary"] = clean_summary
    extract.metadata[LAKE_STATS_KEY] = stats
    broken_refs = (stripped.refs or ["BS1"]) if broken else []
    raw = [f"{ref}=#DIV/0!" for ref in broken_refs]
    raw += [f"BM1={bm1:.4f} vs BX3={bx3:.4f}"] if mismatch else []
    latest = max(stats, default=None)
    return RuleResult(
        DefectEntry(
            defect_id="DEF-07",
            title="Lake phosphorus averages that are broken or disagree",
            sheet="Lake Chemistry",
            cell_refs=broken_refs + (["BM1", "BX3"] if mismatch else []),
            severity="medium",
            action="repaired",
            affected_count=broken + 2 * mismatch,
            affected_unit="summary cells",
            raw_sample="; ".join(raw),
            remediated_sample=(
                f"{latest}: mean {stats[latest]['mean_ug_l']:.4f} ug/L from "
                f"{stats[latest]['n_samples']} samples"
                if latest
                else "no volume-weighted TP records to average"
            ),
            rationale=(
                "BM1 averages chart points that include an extrapolated year-end value, BX3 "
                "averages the samples only, and BS1 averages an empty range. Annual mean, sample SD and attainment are recomputed from the volume-weighted TP samples "
                "alone. Attainment here is the share of samples at or below 8.0 ug/L, not the "
                "share of days shown in Annual Averages column D."
            ),
            details={"raw_bm1": bm1, "raw_bx3": bx3, "years_computed": len(stats)},
        )
    )


def annual_lake_tp_stats(extract: WorkbookExtract) -> dict[str, dict[str, Any]]:
    """Lake TP by year, from the samples; kept in the metadata under ``LAKE_STATS_KEY``."""
    values = defaultdict(list)
    for record in extract.lake_chemistry:
        if record.parameter == "vol_wt_tp" and record.value is not None:
            values[record.sample_date.year].append(record.value)
    return {
        str(year): {
            "n_samples": len(tp),
            "mean_ug_l": fmean(tp),
            "sample_sd_ug_l": stdev(tp) if len(tp) > 1 else None,
            "pct_attainment": 100 * sum(v <= TP_ATTAINMENT_UG_L for v in tp) / len(tp),
            "attainment_basis": "samples",
        }
        for year, tp in sorted(values.items())
    }


LAKE_PROBE_KEY = "lake_probe_remediation"


def remediate_def_08(extract: WorkbookExtract) -> RuleResult | None:
    """Lake Probe: orphan-cell bloat, and probe profiles dated one day off the lake samples."""
    previous = extract.metadata.get(LAKE_PROBE_KEY, {})
    bloat = _lake_probe_bloat(extract)
    if bloat == previous.get("bloat"):
        bloat = None
    offsets = _flag_probe_date_offsets(extract.lake_probe, _lake_tp_dates(extract))
    if not bloat and not offsets:
        return None
    result = {**previous, "records_retained": len(extract.lake_probe)}
    raw, fixed = [], []
    if bloat:
        result["bloat"] = bloat
        count = bloat["orphan_cells"]
        size = "Cells" if count is None else f"{count} cells"
        raw.append(f"{size} outside r<={LAKE_PROBE_MAX_ROW}, c<={LAKE_PROBE_MAX_COL}")
        fixed.append("orphan cells excluded")
    if offsets:
        result["date_offsets"] = [*previous.get("date_offsets", []), *offsets]
        raw += [f"probe {o['probe_date']} vs chemistry {o['chemistry_date']}" for o in offsets]
        fixed.append(f"{len(offsets)} probe date(s) flagged '{FLAG_PROBE_DATE_OFFSET}'")
    extract.metadata[LAKE_PROBE_KEY] = result
    flagged = sum(offset["record_count"] for offset in offsets)
    return RuleResult(
        DefectEntry(
            defect_id="DEF-08",
            title="Lake Probe sheet bloat and one-day date mismatch",
            sheet="Lake Probe",
            cell_refs=compress_refs(
                _ref(r)
                for r in extract.lake_probe
                if r.sample_date.isoformat() in {o["probe_date"] for o in offsets}
            ),
            severity="medium",
            action="stripped" if bloat else "flagged",
            affected_count=flagged or 1,
            affected_unit="probe readings" if flagged else "worksheet",
            raw_sample="; ".join(raw),
            remediated_sample=(
                f"{'; '.join(fixed)}; all {len(extract.lake_probe)} probe readings kept"
            ),
            rationale=(
                "Cells far outside the data block add megabytes but no measurements. A profile "
                "dated one day from an otherwise unmatched lake sample is probably the same trip, "
                "so it is flagged and paired in metadata while both recorded dates stay as entered."
            ),
            details={"bloat": bloat, "date_offsets": offsets},
        )
    )


def _lake_probe_bloat(extract: WorkbookExtract) -> dict[str, Any] | None:
    """Audited orphan-cell figures, or ``None`` when the sheet stays inside its data block."""
    audit = extract.metadata.get("lake_probe_bloat") or {}
    orphans, bounded, total = (
        audit.get(key) for key in ("orphan_cells", "bounded_cells", "total_cells")
    )
    oversized = any(
        s.name == "Lake Probe"
        and (s.max_row > LAKE_PROBE_MAX_ROW or s.max_col > LAKE_PROBE_MAX_COL)
        for s in extract.sheet_summaries
    )
    if not orphans and (orphans == 0 or not oversized):
        return None
    counts = (orphans, bounded, total)
    return {
        "orphan_cells": orphans,
        "bounded_cells": bounded,
        "total_cells": total,
        "counts_reconcile": None if None in counts else orphans + bounded == total,
        "max_row": LAKE_PROBE_MAX_ROW,
        "max_col": LAKE_PROBE_MAX_COL,
        # Main Menu thresholds are computed out there; a workbook clean-up has to spare them.
        "referenced_orphan_cells": audit.get("referenced_orphan_cells", []),
    }


def _lake_tp_dates(extract: WorkbookExtract) -> set[date]:
    """Days the lake was sampled for TP. Volunteer Secchi days are not probe trips."""
    parameters = {"vol_wt_tp", "sur_tp", "mid_tp", "bot_tp"}
    return {r.sample_date for r in extract.lake_chemistry if r.parameter in parameters}


def _flag_probe_date_offsets(
    probes: list[LakeProbeRecord], chemistry_dates: set[date]
) -> list[dict[str, Any]]:
    by_date = defaultdict(list)
    for record in probes:
        by_date[record.sample_date].append(record)
    offsets = []
    for day, records in sorted(by_date.items()):
        if day in chemistry_dates or all(FLAG_PROBE_DATE_OFFSET in r.flags for r in records):
            continue
        for days in (-1, 1):
            neighbour = day + timedelta(days=days)
            if neighbour in chemistry_dates and neighbour not in by_date:
                for record in records:
                    _flag(record, FLAG_PROBE_DATE_OFFSET)
                offsets.append(
                    {
                        "probe_date": day.isoformat(),
                        "chemistry_date": neighbour.isoformat(),
                        "record_count": len(records),
                    }
                )
                break
    return offsets


def remediate_def_09(extract: WorkbookExtract) -> RuleResult | None:
    """Stream Probe: Stone conductivity outliers, and sites sampled but not probed.

    Only Stone is screened for outliers. Other sites fall below 3 SD mostly on shared dates, which
    points to a common cause rather than one bad reading.
    """
    stone = [
        r for r in extract.stream_probe if _site_key(r.site) == "stone" and r.cond_us_cm is not None
    ]
    outliers, floor = [], STONE_COND_FLOOR_US_CM
    if stone:
        readings = [r.cond_us_cm for r in stone]
        middle = median(readings)
        if len(readings) > 1:
            floor = max(floor, middle - 3 * stdev(readings))
        outliers = [r for r in stone if r.cond_us_cm < floor and FLAG_COND_OUTLIER not in r.flags]
    for record in outliers:
        _flag(record, FLAG_COND_OUTLIER)
    missing = _mark_missing_probes(extract)
    if not outliers and not missing:
        return None
    raw = [f"Stone {r.sample_date}: {r.cond_us_cm:g} uS/cm" for r in outliers]
    raw += [f"{r.site} {r.sample_date}: no probe row" for r in missing]
    fixed = [f"{len(outliers)} reading(s) flagged '{FLAG_COND_OUTLIER}'"] if outliers else []
    fixed += [f"{r.site} {r.sample_date}: explicit null probe values" for r in missing]
    details: dict[str, Any] = {
        "outliers": [
            {"sample_date": str(r.sample_date), "cond_us_cm": r.cond_us_cm} for r in outliers
        ],
        "missing_probes": [{"site": r.site, "sample_date": str(r.sample_date)} for r in missing],
    }
    if stone:
        details |= {"stone_median_us_cm": middle, "outlier_below_us_cm": floor}
    return RuleResult(
        DefectEntry(
            defect_id="DEF-09",
            title="Stone conductivity outlier and missing probe visit",
            sheet="Stream Probe",
            cell_refs=compress_refs(_ref(r) for r in outliers),
            severity="medium",
            action="flagged",
            affected_count=len(outliers) + len(missing),
            affected_unit="probe records",
            raw_sample="; ".join(raw),
            remediated_sample="; ".join(fixed),
            rationale=(
                "Stone readings below 220 uS/cm, or more than 3 SD below the site median, are "
                "flagged and kept as measured. A site with a TP sample but no probe row on the "
                "latest probe date gets a record of explicit nulls, so the gap is visible."
            ),
            details=details,
        )
    )


def _mark_missing_probes(extract: WorkbookExtract) -> list[StreamProbeRecord]:
    """Null probe records for known sites that were sampled but not probed on the latest trip."""
    probes = extract.stream_probe
    latest = max((r.sample_date for r in probes if r.sample_date), default=None)
    if latest is None:
        return []
    sampled = {_site_key(r.site) for r in extract.stream_chemistry if r.sample_date == latest}
    last_index = {_site_key(r.site): index for index, r in enumerate(probes)}
    on_latest = {_site_key(r.site): r for r in probes if r.sample_date == latest}
    marked = []
    # Back to front, so that an insertion does not shift the positions still to be used.
    for site, index in sorted(last_index.items(), key=lambda item: -item[1]):
        record = on_latest.get(site)
        if record is None:
            if site not in sampled:
                continue
            record = StreamProbeRecord(site=probes[index].site, sample_date=latest, row_num=0)
            probes.insert(index + 1, record)
        elif FLAG_MISSING_PROBE in record.flags or any(
            v is not None
            for v in (record.do_mg_l, record.raw_do, record.temp_f, record.ph, record.cond_us_cm)
        ):
            continue
        _flag(record, FLAG_MISSING_PROBE)
        marked.append(record)
    return marked[::-1]


def remediate_def_10(extract: WorkbookExtract) -> RuleResult | None:
    """Flow-Rain-TP Comparison: #REF! year list, frozen paste and the k=0 event separator bug."""
    stripped = _strip_errors(extract, "Flow-Rain-TP Comparison", "#REF!")
    if not stripped.count:
        return None
    refs = compress_refs(stripped.refs)
    comparison = extract.metadata.get("flow_rain_tp_comparison") or {}
    flow_dates = [day for day, _ in _measured_flows(extract)]
    extract.metadata["flow_rain_tp_remediation"] = {
        "ref_errors_stripped": stripped.count,
        "ref_error_cells": refs,
        "event_separator": {
            "index_base": 0,
            "start_inclusive": True,
            "end_inclusive": True,
            "samples_per_event": "end_index - start_index + 1",
            "flow_smoothing": "4-day backward moving average",
            "legacy_defect": (
                "Sheet19 VBA starts at k=1, so sample k=0, the first of each year, is never "
                "assigned to an event"
            ),
        },
        "date_axis": {
            "source": "flow_rain.record_date",
            "first_date": min(flow_dates).isoformat() if flow_dates else None,
            "last_date": max(flow_dates).isoformat() if flow_dates else None,
            "legacy_defect": "the sheet compares against a USGS download frozen in 2020",
            "frozen_usgs_paste": comparison.get("frozen_usgs_paste"),
        },
    }
    return RuleResult(
        DefectEntry(
            defect_id="DEF-10",
            title="Broken references, frozen dates and an off-by-one in the event separator",
            sheet="Flow-Rain-TP Comparison",
            cell_refs=refs,
            severity="high",
            action="repaired",
            affected_count=stripped.count,
            affected_unit="error cells",
            raw_sample=f"{stripped.count} cells = #REF!; event loop skips sample k=0",
            remediated_sample=(
                "errors removed; events indexed from 0 with both ends included; dates taken from "
                "the daily flow record"
            ),
            rationale=(
                "The #REF! cells are a year picker whose source row was deleted and hold no data. "
                "The separator contract is recorded so that a re-implementation counts the first "
                "stream sample of each year, which the workbook macro drops."
            ),
        )
    )


def remediate_def_11(extract: WorkbookExtract) -> RuleResult | None:
    """Trib Flow Corr: empty-slot #DIV/0! and rating lines that predict negative flow.

    A rising line with a negative intercept only matters where the river actually gets low enough,
    so lines whose zero crossing lies below every measured USGS flow are left alone.
    """
    stripped = _strip_errors(extract, "Trib Flow Corr", "#DIV/0!")
    listed = 0
    for record in extract.trib_regressions:
        kept = [error for error in record.formula_errors if "#DIV/0!" not in error]
        listed += len(record.formula_errors) - len(kept)
        record.formula_errors = kept
    error_count = max(stripped.count, listed)

    flows = [flow for _, flow in _measured_flows(extract)]
    lowest_flow = min(flows, default=None)
    constrained = []
    for record in extract.trib_regressions:
        slope, intercept = record.slope, record.intercept
        if slope is None or intercept is None or slope <= 0 or intercept >= 0:
            continue
        if getattr(record, "rating_constraint", None):
            continue
        zero_flow = -intercept / slope
        known = [q for q in (lowest_flow, record.x_min_cfs) if q is not None]
        if known and min(known) >= zero_flow:
            continue
        record.x_zero_intercept_cfs = zero_flow
        record.rating_constraint = {
            "form": "max(0, slope * usgs_cfs + intercept)",
            "floor_cfs": 0.0,
            "valid_above_usgs_cfs": zero_flow,
            "lowest_usgs_cfs": min(known, default=None),
            "days_below_zero_flow": sum(q < zero_flow for q in flows),
        }
        constrained.append(record)
    if not error_count and not constrained:
        return None
    raw = [f"{error_count} cells = #DIV/0!"] if error_count else []
    raw += [
        f"{r.site}: {r.slope:.4f} * Q {r.intercept:+.4f} is negative below "
        f"{r.x_zero_intercept_cfs:.2f} cfs"
        for r in constrained
    ]
    fixed = ["errors removed"] if error_count else []
    fixed += [f"{r.site}: 0 cfs at or below {r.x_zero_intercept_cfs:.2f} cfs" for r in constrained]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-11",
            title="Tributary flow ratings that divide by zero or predict negative flow",
            sheet="Trib Flow Corr",
            cell_refs=compress_refs([*stripped.refs, *(_ref_or_site(r) for r in constrained)]),
            severity="high",
            action="repaired",
            affected_count=error_count + len(constrained),
            affected_unit="error cells and ratings",
            raw_sample="; ".join(raw),
            remediated_sample="; ".join(fixed),
            rationale=(
                "The #DIV/0! cells belong to site slots with no measurements. A straight-line "
                "rating with a negative intercept gives impossible negative flow when the USGS "
                "gauge is below -intercept / slope, so predictions are floored at 0 there."
            ),
            details={
                "zero_flow_usgs_cfs": {r.site: r.x_zero_intercept_cfs for r in constrained},
            },
        )
    )


def _ref_or_site(record: Any) -> str:
    return record.source_ref.rpartition("!")[2] or record.site


def _measured_flows(extract: WorkbookExtract) -> list[tuple[date, float]]:
    """Daily USGS flows. The Platte River never stops, so a 0 is an empty slot, not a reading."""
    return [(r.record_date, r.usgs_flow_cfs) for r in extract.flow_rain if r.usgs_flow_cfs]


MOVING_AVERAGE_KEY = "moving_average_remediated"


def remediate_def_12(extract: WorkbookExtract) -> RuleResult | None:
    """Moving Average: numbers under a date format (K134:K144) -> numbers."""
    repaired, unresolved = [], []
    for anomaly in extract.moving_average_anomalies:
        value = decode_excel_number(anomaly.get("raw_value"))
        if value is None:
            unresolved.append(anomaly)
            continue
        shown = anomaly.get("displayed_as") or anomaly["raw_value"]
        repaired.append({"cell": anomaly.get("cell"), "displayed_as": str(shown), "value": value})
    if not repaired:
        return None
    extract.moving_average_anomalies = unresolved
    extract.metadata[MOVING_AVERAGE_KEY] = [
        *extract.metadata.get(MOVING_AVERAGE_KEY, []),
        *repaired,
    ]
    first = repaired[0]
    return RuleResult(
        DefectEntry(
            defect_id="DEF-12",
            title="Moving average inputs formatted as January 1900 dates",
            sheet="Moving Average",
            cell_refs=compress_refs(item["cell"] for item in repaired if item["cell"]),
            severity="low",
            action="repaired",
            affected_count=len(repaired),
            affected_unit="cells",
            raw_sample=f"{first['cell']} shown as {first['displayed_as']}",
            remediated_sample=f"{first['cell']} = {first['value']:g}",
            rationale="Same cause as DEF-01: the stored numbers are intact under a date format.",
        )
    )


def remediate_def_13(extract: WorkbookExtract) -> RuleResult | None:
    """Long-Term Trends: error tokens -> null, and chart titles built from them -> no title."""
    sheet = "Long-Term Trends"
    stripped = _strip_errors(extract, sheet, *EXCEL_ERRORS)
    tokens: Counter[str] = Counter()
    refs = list(stripped.refs)
    for index, item in enumerate(extract.long_term_trend_errors):
        token = next(
            (v for key, v in item.items() if key != "original_error" and _is_error(v)), None
        )
        if token is None:
            continue
        tokens[token] += 1
        refs += [item["cell"]] if item.get("cell") else []
        extract.long_term_trend_errors[index] = {
            **_without_errors({k: v for k, v in item.items() if k != "original_error"}),
            "value": None,
            "original_error": token,
        }
    titles = []
    for chart in extract.charts:
        if chart.sheet == sheet and any(token in (chart.title or "") for token in EXCEL_ERRORS):
            titles.append({"chart_index": chart.chart_index, "raw_title": chart.title})
            chart.title = None
    count = max(stripped.count, tokens.total())
    if not count and not titles:
        return None
    extract.metadata["long_term_trends_remediation"] = {
        "nullified_cells": count,
        "sanitized_titles": titles,
    }
    kinds = ", ".join(f"{n} {token}" for token, n in sorted(tokens.items()))
    return RuleResult(
        DefectEntry(
            defect_id="DEF-13",
            title="Error text in long-term trend cells and chart titles",
            sheet=sheet,
            cell_refs=compress_refs(refs),
            severity="low",
            action="nullified",
            affected_count=count or len(titles),
            affected_unit="cells" if count else "chart titles",
            raw_sample=kinds or (f"{count} error cells" if count else titles[0]["raw_title"]),
            remediated_sample=f"null values; {len(titles)} chart title(s) cleared",
            rationale=(
                "#N/A marks years without data so that Excel charts leave a gap, and #DIV/0! is an "
                "average of an empty range that also feeds a chart title (AI16). Neither is a "
                "value, so both become null and a title built from an error is removed."
            ),
        )
    )


def remediate_def_14(extract: WorkbookExtract) -> RuleResult | None:
    """Lake TP Model: calibration sum that stops at 2023, #REF! tail, and broken names."""
    meta = extract.lake_tp_calibration_meta
    paired = sorted(
        (
            r
            for r in extract.lake_tp_model
            if r.modeled_tp is not None and r.observed_tp is not None
        ),
        key=lambda r: r.year,
    )
    sse = fsum((r.modeled_tp - r.observed_tp) ** 2 for r in paired)
    legacy = next(
        (n for k in ("value", "raw_sse") if (n := _number(meta.get(k))) is not None), None
    )
    window = re.search(r"SUM\(\$?Q\$?(\d+):\$?Q\$?(\d+)\)", str(meta.get("formula", "")))
    last_row = int(window[2]) if window else None
    excluded = [r.year for r in paired if last_row is not None and r.row_num > last_row]
    differs = legacy is not None and not isclose(legacy, sse, rel_tol=1e-6)
    short_window = (
        bool(paired) and (differs or bool(excluded)) and meta.get("remediated_sse") != sse
    )

    stripped = _strip_errors(extract, "Lake TP Model", "#REF!")
    for record in extract.lake_tp_model:
        errors = getattr(record, "formula_errors", None)
        if errors:
            record.formula_errors = [error for error in errors if "#REF!" not in error]
    if meta.get("ref_error_cells"):
        meta["ref_error_cells"] = []

    constants = extract.reference_constants
    names, constants.broken_defined_names = constants.broken_defined_names, []
    if names:
        constants.raw_constants = _drop_broken_references(constants.raw_constants)
        constants.defined_names_valid = max(0, constants.defined_names_total - len(names))
    support = _strip_errors(extract, "Support", "#REF!")
    if not short_window and not stripped.count and not names and not support.count:
        return None
    if paired:
        meta["remediated_sse"] = sse
        meta["remediated_year_range"] = [paired[0].year, paired[-1].year]
        meta["remediated_n_years"] = len(paired)

    raw, fixed = [], []
    if short_window:
        legacy_text = "unknown" if legacy is None else f"{legacy:.4f}"
        raw.append(f"Q46 {meta.get('formula', 'SSE')} = {legacy_text}")
        fixed.append(f"SSE {sse:.4f} over {paired[0].year}-{paired[-1].year} ({len(paired)} years)")
    if stripped.count or support.count:
        raw.append(f"{stripped.count + support.count} cells = #REF!")
    if names:
        raw.append(f"{len(names)} of {constants.defined_names_total} defined names broken")
    if stripped.count or support.count or names:
        fixed.append("broken references removed")
    return RuleResult(
        DefectEntry(
            defect_id="DEF-14",
            title="Lake model calibration that ignores recent years, and broken references",
            sheet="Lake TP Model",
            cell_refs=(["Q46"] if short_window else []) + compress_refs(stripped.refs),
            severity="high",
            action="extended",
            affected_count=int(short_window) + stripped.count + support.count + len(names),
            affected_unit="cells and defined names",
            raw_sample="; ".join(raw),
            remediated_sample="; ".join(fixed),
            rationale=(
                "The sum of squared errors has a fixed end row, so new observed years never enter "
                "the calibration. It is recomputed over every year that has both a modelled and an "
                "observed value. The #REF! cells and names point at deleted ranges and hold no data."
            ),
            details={
                "legacy_sse": legacy,
                "recomputed_sse": sse if paired else None,
                "years_missing_from_legacy_sum": excluded,
                "removed_defined_names": sorted(names),
            },
        )
    )


def _drop_broken_references(node: Any) -> Any:
    """``node`` without #REF! strings, and without list items that describe a broken reference."""

    def broken(value: Any) -> bool:
        return isinstance(value, str) and "#REF!" in value

    if isinstance(node, dict):
        return {k: _drop_broken_references(v) for k, v in node.items() if not broken(v)}
    if isinstance(node, list):
        return [
            _drop_broken_references(item)
            for item in node
            if not broken(item)
            and not (isinstance(item, dict) and any(broken(v) for v in item.values()))
        ]
    return node


# In defect order. DEF-02 has to precede DEF-06, which compares records by site and date.
RULES: tuple[Callable[[WorkbookExtract], RuleResult | None], ...] = (
    remediate_def_01,
    remediate_def_02,
    remediate_def_03,
    remediate_def_04,
    remediate_def_05,
    remediate_def_06,
    remediate_def_07,
    remediate_def_08,
    remediate_def_09,
    remediate_def_10,
    remediate_def_11,
    remediate_def_12,
    remediate_def_13,
    remediate_def_14,
)
