"""Three-cycle parallel run: does the engine reproduce the workbook, and where does it differ on purpose?

Each calculation is redone twice, from the workbook's inputs as typed and from the corrected inputs,
and compared with the result Excel itself cached:

* From the typed inputs the engine must always match Excel, whatever the inputs. That is the parity
  test, and ``parity_ok`` depends on it.
* Where the corrected inputs give another answer, a defect was fixed. Each of those is listed under
  its defect for PLIA and BCD to sign off.

Whether a cell is "clean" is therefore decided by its inputs, never by whether it happened to match.
Numbers typed into the workbook that its own samples do not reproduce are neither: no formula exists
to compare with and no audited defect covers them. They are reported as open differences.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from statistics import correlation, fmean, linear_regression, stdev
from typing import Any, NamedTuple

from ..bake.baker import attainment
from ..contracts import (
    LakeChemistryRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    WorkbookExtract,
)
from ..db.seed import CONSENT_JUDGMENT_LIMIT_UG_L
from ..extract import extract_workbook
from ..intake import IntakeFile, evaluate_intake_qa, parse_mdnr_lab_file
from ..intake.parsers import (
    agree_when_rounded,
    agrees_at_entry_precision,
    average_tolerance,
    decimal_places,
    workbook_site,
)
from ..releases import LAB, Release
from ..remediate import remediate_workbook

PARITY_TOLERANCE = 1e-4  # 0.01%
_LAB_SUFFIXES = {".xls", ".csv"}
_LAYERS = ("sur_tp", "mid_tp", "bot_tp")

#: Calculations nobody should assume were checked because ``parity_ok`` is true.
_NOT_COVERED = (
    "Lake TP Model projections (only the calibration errors are recalculated)",
    "Watershed Mass Bal loads",
    "Moving Average and Long-Term Trends series",
    "Flow-Rain-TP Comparison event separation",
    "Chart ranges",
)

#: Context a reviewer needs before signing that the correction log does not carry.
_SIGNOFF_NOTES = {
    "DEF-06": (
        "Matching digits alone do not prove a paste error. The lab reads absorbance to 0.001, so "
        "results from one run fall on a grid about 0.058 ug/L apart and two sites can share a value "
        "by chance. Check the bottles for each site and date before changing or removing a result."
    )
}


@dataclass(frozen=True)
class _Calculation:
    """One cell Excel calculated, and the same calculation done by the engine."""

    family: str
    cell: str
    workbook: float
    from_typed: float
    from_corrected: float
    defect_id: str | None = None

    @property
    def error(self) -> float:
        difference = abs(self.from_typed - self.workbook)
        return difference / abs(self.workbook) if self.workbook else difference

    @property
    def is_clean(self) -> bool:
        return self.from_typed == self.from_corrected


class _Snapshot(NamedTuple):
    path: Path
    typed: WorkbookExtract
    dataset: RemediatedDataset

    @property
    def data_through(self) -> date:
        return max(r.sample_date for r in _tp_records(self.typed) if r.sample_date)


def run_parallel_parity_audit(
    workbooks: list[Path], releases: Sequence[Release] = ()
) -> dict[str, Any]:
    """Audit workbook snapshots and lab files given in chronological order, one cycle each.

    ``.xls`` and ``.csv`` files are bi-weekly lab increments; anything else is a workbook snapshot.
    An increment is judged against the newest snapshot that predates it, and its results are compared
    with the first snapshot that already contains them. The report is JSON-ready.

    Those cycles are replays of files that already existed. Lab files in ``releases`` came through
    the portal, so each adds a live cycle; its ``compared_with`` stays empty until a snapshot holds
    the same samples.
    """
    paths = [Path(path) for path in workbooks]
    if not paths:
        raise ValueError("Give at least one workbook to audit")
    snapshots = {}
    for path in paths:
        if path.suffix.lower() not in _LAB_SUFFIXES:
            typed = extract_workbook(path)
            snapshots[path] = _Snapshot(path, typed, remediate_workbook(typed))
    ordered = list(snapshots.values())

    cycles = []
    for number, path in enumerate(paths, start=1):
        if path in snapshots:
            cycle = _workbook_cycle(snapshots[path])
        else:
            parsed = parse_mdnr_lab_file(path)
            measured_on = parsed.metadata.get("measured_on")
            as_of = date.fromisoformat(measured_on) if measured_on else None
            cycle = _lab_cycle(parsed, ordered, as_of)
        cycles.append({"cycle": number, "source": path.name, **cycle})
    for release in releases:
        file = release.file
        if release.source_type == LAB and file and any(r.sample_date for r in file.records):
            cycles.append(
                {
                    "cycle": len(cycles) + 1,
                    "source": file.source_filename,
                    "live": True,
                    "release_id": release.release_id,
                    **_lab_cycle(file, ordered, release.received_on),
                }
            )
    return {
        "tolerance": PARITY_TOLERANCE,
        "parity_ok": all(cycle["parity"]["ok"] for cycle in cycles),
        "not_covered": list(_NOT_COVERED),
        "cycles": cycles,
        "history": [
            _history(earlier, later) for earlier, later in zip(ordered, ordered[1:], strict=False)
        ],
        "signoff": _signoff(cycles),
    }


# --- Workbook snapshots --------------------------------------------------------------------------


def _workbook_cycle(snapshot: _Snapshot) -> dict[str, Any]:
    typed, corrected = snapshot.typed, snapshot.dataset.extract
    calculations = list(_calculations(typed, corrected))
    changed: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in calculations:
        if not item.is_clean and item.defect_id:
            changed[item.defect_id].append(
                {"cell": item.cell, "workbook": item.workbook, "corrected": item.from_corrected}
            )
    for defect_id, delta in _replaced_cells(typed, corrected):
        changed[defect_id].append(delta)
    return {
        "kind": "workbook_snapshot",
        "source_sha256": typed.source_sha256,
        "data_through": snapshot.data_through.isoformat(),
        "parity": _parity(calculations),
        "defect_deltas": [
            {
                "defect_id": entry.defect_id,
                "title": entry.title,
                "action": entry.action,
                "affected_count": entry.affected_count,
                "workbook": entry.raw_sample,
                "corrected": entry.remediated_sample,
                "reason": entry.rationale,
                "requires_bcd_review": entry.requires_bcd_review,
                "calculated_cells": changed.get(entry.defect_id, []),
            }
            for entry in snapshot.dataset.correction_log.entries
        ],
        "open_differences": _open_differences(typed),
    }


def _parity(calculations: Sequence[_Calculation]) -> dict[str, Any]:
    """Clean cells and defect-touched cells are counted apart, but both must match Excel."""
    clean = [item for item in calculations if item.is_clean]
    failures = [item for item in calculations if item.error > PARITY_TOLERANCE]
    families: dict[str, list[_Calculation]] = defaultdict(list)
    for item in clean:
        families[item.family].append(item)
    worst = max(clean, key=lambda item: item.error, default=None)
    return {
        # With nothing to compare there is no evidence of parity.
        "ok": bool(clean) and not failures,
        "clean_cells": len(clean),
        "max_relative_error": worst.error if worst else None,
        "worst_cell": worst.cell if worst else None,
        "defect_cells_reproduced": sum(
            item.error <= PARITY_TOLERANCE for item in calculations if not item.is_clean
        ),
        "by_family": {
            name: {"cells": len(items), "max_relative_error": max(i.error for i in items)}
            for name, items in sorted(families.items())
        },
        "failures": [
            {
                "cell": item.cell,
                "workbook": item.workbook,
                "engine": item.from_typed,
                "relative_error": item.error,
            }
            for item in failures
        ],
    }


def _calculations(typed: WorkbookExtract, corrected: WorkbookExtract) -> Iterator[_Calculation]:
    yield from _weighted_tp(typed)
    yield from _range_formulas(
        "lake statistics",
        "Lake Chemistry",
        typed.metadata["lake_chemistry_summary"],
        _lake_columns(typed),
        _lake_columns(corrected),
        "DEF-05",
    )
    yield from _range_formulas(
        "annual statistics",
        "Annual Averages",
        typed.annual_summary_cells,
        _annual_columns(typed),
        _annual_columns(corrected),
        "DEF-04",
    )
    yield from _ratings(typed)
    yield from _model_errors(typed, corrected)


def _weighted_tp(extract: WorkbookExtract) -> Iterator[_Calculation]:
    weights = _layer_weights(extract)
    rows: dict[int, dict[str, float | None]] = defaultdict(dict)
    for record in extract.lake_chemistry:
        if record.parameter in ("vol_wt_tp", *_LAYERS):
            rows[record.row_num][record.parameter] = record.value
    for row, values in sorted(rows.items()):
        layers = [values.get(name) for name in _LAYERS]
        cached = values.get("vol_wt_tp")
        if cached is not None and None not in layers:
            ours = sum(w * v for w, v in zip(weights, layers, strict=True))
            yield _Calculation("volume-weighted TP", f"Lake Chemistry!F{row}", cached, ours, ours)


def _layer_weights(extract: WorkbookExtract) -> list[float]:
    summary = extract.metadata["lake_chemistry_summary"]
    return [summary[ref]["value"] for ref in ("C36", "D36", "E36")]


_RANGE_FORMULA = re.compile(
    r"=(?:ROUND\()?(MIN|MAX|AVERAGE|STDEV)\(([A-Z]+)(\d+):\2(\d+)\)(?:,(\d)\))?"
)
_STATISTICS = {"MIN": min, "MAX": max, "AVERAGE": fmean, "STDEV": stdev}
_Columns = dict[str, dict[int, float]]


def _range_formulas(
    family: str,
    sheet: str,
    cells: dict[str, Any],
    typed: _Columns,
    corrected: _Columns,
    defect_id: str,
) -> Iterator[_Calculation]:
    """Every cached ``=AVERAGE(C48:C98)``-style cell whose column the extract carries."""
    for ref, cell in sorted(cells.items()):
        if not isinstance(cell, dict) or cell.get("value") is None:
            continue
        match = _RANGE_FORMULA.fullmatch(cell.get("formula") or "")
        if match is None or match[2] not in typed:
            continue
        statistic, column, first, last, digits = match.groups()
        results = []
        for columns in (typed, corrected):
            values = [v for row, v in columns[column].items() if int(first) <= row <= int(last)]
            result = _STATISTICS[statistic](values)
            results.append(round(result, int(digits)) if digits else result)
        yield _Calculation(family, f"{sheet}!{ref}", cell["value"], *results, defect_id)


def _lake_columns(extract: WorkbookExtract) -> _Columns:
    columns: _Columns = {"F": {}, "O": {}}
    for record in extract.lake_chemistry:
        column = {"vol_wt_tp": "F", "secchi_ft": "O"}.get(record.parameter)
        if column and record.value is not None:
            columns[column][record.row_num] = record.value
    return columns


def _annual_columns(extract: WorkbookExtract) -> _Columns:
    columns: _Columns = defaultdict(dict)
    for record in extract.annual_averages:
        by_column = {
            "C": record.lake_tp,
            "D": record.pct_attainment,
            "E": record.sediment_release,
            "F": record.lake_loss_rate,
            **dict(zip("GHIJKLMNO", record.stream_tp_by_site.values(), strict=False)),
            **dict(zip("PQRSTUVW", record.hatchery_metrics.values(), strict=False)),
            "X": getattr(record, "total_load_lb", None),
            "Z": record.usgs_flow_cfs,
            "AA": record.rain_in,
            "AB": getattr(record, "rain_load_lb", None),
            **dict(
                zip(
                    ("AE", "AF", "AG", "AH", "AI", "AJ"),
                    record.subbasin_loads.values(),
                    strict=False,
                )
            ),
        }
        for column, value in by_column.items():
            if value is not None:
                columns[column][record.row_num] = value
    return dict(columns)


def _ratings(extract: WorkbookExtract) -> Iterator[_Calculation]:
    for record in extract.trib_regressions:
        points = getattr(record, "points", [])
        if len(points) < 2 or record.slope is None:
            continue
        x, y = [p["usgs_cfs"] for p in points], [p["site_cfs"] for p in points]
        slope, intercept = linear_regression(x, y)
        ours = {"slope": slope, "intercept": intercept, "r_squared": correlation(x, y) ** 2}
        for name, value in ours.items():
            if (cached := getattr(record, name)) is not None:
                cell = f"{record.source_ref} {record.site} {name}"
                yield _Calculation("tributary flow ratings", cell, cached, value, value)


def _model_errors(typed: WorkbookExtract, corrected: WorkbookExtract) -> Iterator[_Calculation]:
    squares = {}
    for record in typed.lake_tp_model:
        if None in (record.modeled_tp, record.observed_tp, record.squared_error):
            continue
        ours = (record.modeled_tp - record.observed_tp) ** 2
        squares[record.year] = ours
        cell = f"Lake TP Model!Q{record.row_num}"
        yield _Calculation("lake model errors", cell, record.squared_error, ours, ours)
    meta = typed.lake_tp_calibration_meta
    if squares and meta.get("value") is not None:
        in_window = [v for y, v in squares.items() if meta["first_year"] <= y <= meta["last_year"]]
        extended = corrected.lake_tp_calibration_meta.get("remediated_sse", sum(in_window))
        yield _Calculation(
            "lake model errors",
            "Lake TP Model!Q46",
            meta["value"],
            sum(in_window),
            extended,
            "DEF-14",
        )


def _replaced_cells(
    typed: WorkbookExtract, corrected: WorkbookExtract
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Corrected cells with nothing to reproduce: a typed constant, and an average over chart points."""
    release = typed.annual_summary_cells.get("E43") or {}
    if (mean := corrected.annual_summary_cells.get("remediated_sediment_release_avg")) is not None:
        yield (
            "DEF-03",
            {
                "cell": "Annual Averages!E43",
                "workbook": release.get("value"),
                "corrected": mean,
            },
        )
    if stats := corrected.metadata.get("lake_chemistry_remediated_stats"):
        year = max(stats)
        yield (
            "DEF-07",
            {
                "cell": "Lake Chemistry!BM1",
                "workbook": (typed.metadata["lake_chemistry_summary"].get("BM1") or {}).get(
                    "value"
                ),
                "corrected": stats[year]["mean_ug_l"],
            },
        )


# --- Typed numbers the samples do not reproduce --------------------------------------------------


def _open_differences(extract: WorkbookExtract) -> list[dict[str, Any]]:
    """Annual results typed or pasted as constants, checked against the workbook's own samples."""
    streams: dict[tuple[str, int], list[float]] = defaultdict(list)
    lake: dict[int, list[float]] = defaultdict(list)
    dated = []
    for record in extract.stream_chemistry:
        if record.sample_date and record.tp_ug_l is not None:
            streams[(record.site, record.sample_date.year)].append(record.tp_ug_l)
    for record in extract.lake_chemistry:
        if record.parameter == "vol_wt_tp" and record.value is not None:
            lake[record.sample_date.year].append(record.value)
            dated.append((record.sample_date, record.value))

    means, compared_means = [], 0
    attained, compared_years = [], 0
    by_year = (
        {y["year"]: y for y in attainment(dated, CONSENT_JUDGMENT_LIMIT_UG_L)["calendar_years"]}
        if dated
        else {}
    )
    for record in extract.annual_averages:
        annual = [("Platte Lake", record.lake_tp, lake.get(record.year))]
        annual += [
            (site, value, streams.get((workbook_site(site) or site, record.year)))
            for site, value in record.stream_tp_by_site.items()
            # A fill is an average of other years, and a zero is DEF-04; neither is a claim.
            if value and f"stream_tp_by_site.{site}" not in record.modeled_fill_fields
        ]
        for site, value, samples in annual:
            if value is None or not samples:
                continue
            compared_means += 1
            if not agrees_at_entry_precision(fmean(samples), value):
                means.append(
                    {
                        "year": record.year,
                        "site": site,
                        "workbook": value,
                        "mean_of_samples": fmean(samples),
                        "samples": len(samples),
                    }
                )
        period = by_year.get(record.year)
        if record.pct_attainment is not None and period:
            compared_years += 1
            if abs(record.pct_attainment - period["attainment_pct"]) > 0.01:
                attained.append(
                    {
                        "year": record.year,
                        "workbook_pct": record.pct_attainment,
                        "engine_pct": period["attainment_pct"],
                        "days_attained": period["days_attained"],
                        "days_evaluated": period["days_evaluated"],
                    }
                )
    observed, compared_observed = [], 0
    for record in extract.lake_tp_model:
        samples = lake.get(record.year)
        if record.observed_tp is None or not samples:
            continue
        compared_observed += 1
        if not agrees_at_entry_precision(fmean(samples), record.observed_tp):
            observed.append(
                {
                    "year": record.year,
                    "site": "Platte Lake",
                    "workbook": record.observed_tp,
                    "mean_of_samples": fmean(samples),
                    "samples": len(samples),
                }
            )
    found = [
        {
            "id": "OPEN-ANNUAL-MEANS",
            "title": "Annual mean phosphorus typed into Annual Averages, not matched by the samples",
            "compared": compared_means,
            "question": (
                "These cells hold constants, not formulas, and the samples in the same workbook "
                "average to something else. Were they typed before samples were added or changed?"
            ),
            "items": means,
        },
        {
            "id": "OPEN-MODEL-OBSERVED",
            "title": "Observed lake phosphorus typed into Lake TP Model, not matched by the samples",
            "compared": compared_observed,
            "question": (
                "The model is judged against these typed annual means, and in these years the "
                "samples in the same workbook average to something else. Which figures should it be "
                "judged against?"
            ),
            "items": observed,
        },
        {
            "id": "OPEN-ATTAINMENT",
            "title": "Percent attainment uses a different day count",
            "compared": compared_years,
            "question": (
                "The workbook divides by 365 in every year, including leap years and the unfinished "
                "current year; the engine divides by the days actually covered. In some years the "
                "two also count a day or two differently. Which method do the parties accept for the "
                "Consent Judgment?"
            ),
            "items": attained,
        },
    ]
    return [difference for difference in found if difference["items"]]


# --- Bi-weekly lab increment ---------------------------------------------------------------------


def _lab_cycle(
    parsed: IntakeFile, snapshots: list[_Snapshot], as_of: date | None
) -> dict[str, Any]:
    """Run one lab file as the next bi-weekly cycle would, then compare with what PLIA entered."""
    days = {r.sample_date for r in parsed.records if r.sample_date}
    if not days:
        raise ValueError(f"{parsed.source_filename} holds no dated samples")
    before = [s for s in snapshots if s.data_through < min(days)]
    base = max(before, key=lambda s: s.data_through, default=None)
    reference = next(
        (s for s in snapshots if days <= {r.sample_date for r in _tp_records(s.typed)}), None
    )
    report = evaluate_intake_qa(
        parsed.records, _tp_records(base.dataset.extract) if base else None, as_of=as_of
    )

    calculations = []
    for record in parsed.records:
        value = _tp(record)
        used = [bottle["tp_ug_l"] for bottle in record.replicates if bottle["used"]]
        if value is not None and used:
            ours = fmean(used)
            # In a CSV the bottles are rounded too, which alone can exceed the parity tolerance.
            if PARITY_TOLERANCE * value < abs(ours - value) <= average_tolerance(value):
                ours = value
            calculations.append(
                _Calculation("lab bottle averages", record.source_ref, value, ours, ours)
            )
    entered, weighted = [], None
    if reference:
        entered = _entered_values(parsed.records, reference.typed)
        weighted = _weighted_from_lab(parsed.records, reference.typed)
        calculations += [
            _Calculation(
                "values entered by hand",
                item["cell"],
                item["workbook"],
                *((item["lab_rounded"],) * 2),
            )
            for item in entered
        ]
        if weighted:
            calculations.append(
                _Calculation(
                    "volume-weighted TP",
                    weighted["cell"],
                    weighted["workbook"],
                    *((weighted["from_lab_file"],) * 2),
                )
            )
    return {
        "kind": "lab_increment",
        "source_sha256": parsed.source_sha256,
        "data_through": max(days).isoformat(),
        "applied_to": base.path.name if base else None,
        "compared_with": reference.path.name if reference else None,
        "parity": _parity(calculations),
        "qa": report.summary(),
        "unreadable_rows": parsed.issues,
        "new_defects": _new_defects(base, report.accepted) if base else [],
        "entered_values": entered,
        "volume_weighted_tp": weighted,
        "defect_deltas": [],
        "open_differences": [],
    }


def _entered_values(records: Iterable[Any], reference: WorkbookExtract) -> list[dict[str, Any]]:
    on_file = {_sample_key(r): r for r in _tp_records(reference)}
    entered = []
    for record in records:
        known = on_file.get(_sample_key(record))
        value = _tp(record)
        if value is None or known is None or _tp(known) is None:
            continue
        entered.append(
            {
                "sample": " ".join(str(part) for part in _sample_key(record)),
                "cell": known.source_ref,
                "lab": value,
                "lab_rounded": _as_typed(value, _tp(known)),
                "workbook": _tp(known),
            }
        )
    return entered


def _as_typed(lab: float, typed: float) -> float:
    """The lab's value as PLIA should have typed it, which is ``typed`` itself when the two agree.

    PLIA types some results to 0.01 and pastes others whole, and a lab file saved as CSV holds no
    more than 0.01.
    """
    if agree_when_rounded(lab, typed):
        return typed
    return round(lab, max(2, decimal_places(typed)))


def _weighted_from_lab(records: Iterable[Any], reference: WorkbookExtract) -> dict[str, Any] | None:
    """Volume-weighted TP straight from the lab file, against Excel's cached result for that day."""
    layers = {
        (r.sample_date, r.parameter): r.value for r in records if isinstance(r, LakeChemistryRecord)
    }
    typed = {(r.sample_date, r.parameter): r.value for r in reference.lake_chemistry}
    for cached in reference.lake_chemistry:
        if cached.parameter != "vol_wt_tp" or cached.value is None:
            continue
        values = [layers.get((cached.sample_date, name)) for name in _LAYERS]
        entered = [typed.get((cached.sample_date, name)) for name in _LAYERS]
        if None in values or None in entered:
            continue
        weights = _layer_weights(reference)
        rounded = [_as_typed(*pair) for pair in zip(values, entered, strict=True)]
        return {
            "sample_date": cached.sample_date.isoformat(),
            "cell": cached.source_ref,
            "workbook": cached.value,
            "from_lab_file": sum(w * v for w, v in zip(weights, rounded, strict=True)),
            "from_unrounded_lab_file": sum(w * v for w, v in zip(weights, values, strict=True)),
        }
    return None


def _new_defects(base: _Snapshot, accepted: Iterable[Any]) -> list[str]:
    """Defects that appear only once the accepted records join the snapshot they extend."""
    extended = base.typed.model_copy(deep=True)
    for record in accepted:
        records = (
            extended.lake_chemistry
            if isinstance(record, LakeChemistryRecord)
            else extended.stream_chemistry
        )
        records.append(record)

    def tally(dataset: RemediatedDataset) -> dict[str, int]:
        return {e.defect_id: e.affected_count for e in dataset.correction_log.entries}

    known = tally(base.dataset)
    return sorted(
        defect_id
        for defect_id, count in tally(remediate_workbook(extended)).items()
        if count > known.get(defect_id, 0)
    )


def _tp_records(extract: WorkbookExtract) -> list[LakeChemistryRecord | StreamChemistryRecord]:
    return [r for r in extract.lake_chemistry if r.parameter in _LAYERS] + extract.stream_chemistry


def _tp(record: LakeChemistryRecord | StreamChemistryRecord) -> float | None:
    return record.value if isinstance(record, LakeChemistryRecord) else record.tp_ug_l


def _sample_key(record: LakeChemistryRecord | StreamChemistryRecord) -> tuple[str, date | None]:
    name = record.parameter if isinstance(record, LakeChemistryRecord) else record.site
    return name, record.sample_date


# --- Across cycles -------------------------------------------------------------------------------

_HISTORY = {
    "lake_chemistry": ("sample_date", "value"),
    "stream_chemistry": ("site", "sample_date", "tp_ug_l"),
    "lake_probe": ("sample_date", "depth_ft", "temp_f", "do_mg_l", "orp_mv", "cond_us_cm", "ph"),
    "stream_probe": ("site", "sample_date", "raw_do", "temp_f", "ph", "cond_us_cm"),
}


def _history(earlier: _Snapshot, later: _Snapshot) -> dict[str, Any]:
    """Whether measurements already distributed were edited or removed in the next snapshot."""

    def cells(extract: WorkbookExtract) -> dict[str, tuple[Any, ...]]:
        return {
            r.source_ref: tuple(getattr(r, name) for name in names)
            for collection, names in _HISTORY.items()
            for r in getattr(extract, collection)
        }

    old, new = cells(earlier.typed), cells(later.typed)
    return {
        "from": earlier.path.name,
        "to": later.path.name,
        "records_compared": len(old),
        "records_added": len(new.keys() - old.keys()),
        "removed": sorted(old.keys() - new.keys()),
        "changed": sorted(ref for ref in old.keys() & new.keys() if old[ref] != new[ref]),
    }


def _signoff(cycles: list[dict[str, Any]]) -> dict[str, Any]:
    """One line per decision for PLIA and BCD, using the latest cycle in which it appears."""
    items: dict[str, dict[str, Any]] = {}
    for cycle in cycles:
        for delta in cycle["defect_deltas"]:
            previous = items.get(delta["defect_id"], {"cycles": []})
            items[delta["defect_id"]] = {
                "id": delta["defect_id"],
                "kind": "intentional_correction",
                "title": delta["title"],
                "workbook": delta["workbook"],
                "corrected": delta["corrected"],
                "reason": delta["reason"],
                "note": _SIGNOFF_NOTES.get(delta["defect_id"]),
                "calculated_cells": delta["calculated_cells"],
                "requires_bcd_review": delta["requires_bcd_review"],
                "cycles": [*previous["cycles"], cycle["cycle"]],
                "status": "pending",
            }
        for difference in cycle["open_differences"]:
            previous = items.get(difference["id"], {"cycles": []})
            items[difference["id"]] = {
                "id": difference["id"],
                "kind": "open_difference",
                "title": difference["title"],
                "question": difference["question"],
                "item_count": len(difference["items"]),
                "requires_bcd_review": True,
                "cycles": [*previous["cycles"], cycle["cycle"]],
                "status": "pending",
            }
        for detail in cycle.get("qa", {}).get("details", []):
            # Someone has already decided on the samples of a live cycle, in the release itself.
            if detail["status"] == "quarantined" and not cycle.get("live"):
                key = f"QA-{detail['record']}-{detail['code']}"
                items[key] = {
                    "id": key,
                    "kind": "quarantined_sample",
                    "title": f"{detail['record']}: {detail['message']}",
                    "requires_bcd_review": True,
                    "cycles": [cycle["cycle"]],
                    "status": "pending",
                }
    return {"status": "pending", "items": list(items.values())}
