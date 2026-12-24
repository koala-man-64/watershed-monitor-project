"""Approved lab and sonde files from the portal, joined to the workbook's samples.

The portal keeps every approved upload as a write-once release::

    <release id>/raw/<file>              the upload, and the lab's own workbook when it came along
    <release id>/batch.json              the samples as the portal read them, with its QA findings
    <release id>/review.json             the approval of exactly that batch.json
    <release id>/manifest.json           SHA-256 of every file above
    <release id>/manifest.json.sha256

The engine reads the file itself and takes a sample only when it finds what was approved. A release
that no longer matches its hashes stops the build. Any other trouble holds back the samples it
concerns and is reported, because a release cannot be edited and would block every later build.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from statistics import fmean
from typing import Any, NamedTuple

from .contracts import (
    AnnualAverageRecord,
    CorrectionLog,
    LakeChemistryRecord,
    LakeProbeRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    StreamProbeRecord,
    WorkbookExtract,
)
from .custody import release_problems
from .db.seed import site_label
from .extract.sheets import threshold_status
from .hydrology import flow_rise
from .intake import (
    IntakeFile,
    QaDecision,
    QaFinding,
    evaluate_intake_qa,
    parse_bcd_sonde_csv,
    parse_mdnr_lab_file,
)
from .intake.parsers import IntakeRecord, agree_when_rounded, workbook_site
from .models import annual_sediment_release
from .models.lake_tp import volume_weighted_tp
from .remediate.rules import LAKE_STATS_KEY, annual_lake_tp_stats
from .trends.analytics import MIN_SAMPLES_PER_YEAR
from .trends.series import SAMPLING_SITE, lake_menu_series, stream_tp_series

#: The portal's name for the hatchery lab's files. Its other source is the BCD sonde.
LAB = "mdnr_lab"

#: Doubts a person can settle by asking the lab. Any other blocking finding means there is no usable
#: number, and no approval makes one.
_SETTLED_BY_APPROVAL = {"replicate_rsd", "cross_site_duplicate", "average_not_reproduced"}
#: The workbook files a depth profile under round depths. A sonde set to metres misses them a little.
_DEPTH_TOLERANCE_FT = 0.5
#: Hand-typed dates have been a day or two off (audit DEF-08), which would double a sample.
_SAME_VISIT_DAYS = 3

_LAYER_PARAMETERS = {"Sur": "sur_tp", "Mid": "mid_tp", "Bot": "bot_tp"}
_LAYER_NAMES = {"sur_tp": "Lake surface", "mid_tp": "Lake middle", "bot_tp": "Lake bottom"}
_READING_NAMES = {
    "temp_f": "temperature",
    "do_mg_l": "oxygen",
    "cond_us_cm": "conductivity",
    "ph": "pH",
    "orp_mv": "ORP",
}
#: By record type, the extract's list, which is also what the portal calls the kind.
_KINDS = {
    LakeChemistryRecord: "lake_chemistry",
    LakeProbeRecord: "lake_probe",
    StreamChemistryRecord: "stream_chemistry",
    StreamProbeRecord: "stream_probe",
}


class ReleaseError(RuntimeError):
    """A release is not what was approved, so nothing may be built from it."""


@dataclass(frozen=True)
class Release:
    release_id: str
    manifest_sha256: str
    released_at: str
    received_on: date
    source_type: str
    #: The samples a person approved, as the portal wrote them.
    approved: list[dict[str, Any]]
    #: The file as the engine reads it, or None and the reason.
    file: IntakeFile | None
    unreadable: str | None = None


@dataclass
class JoinedRelease:
    """What became of the samples in one release."""

    release: Release
    added: list[IntakeRecord] = field(default_factory=list)
    #: Volume-weighted results worked out from the layers that were added.
    weighted: list[LakeChemistryRecord] = field(default_factory=list)
    in_workbook: int = 0
    replaced: int = 0
    differs: list[dict[str, str]] = field(default_factory=list)
    held: list[dict[str, str]] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        """For the bundle's manifest, which every reader of the site can open: it names no people."""
        release, days = self.release, [r.sample_date for r in self.added]
        return {
            "release_id": release.release_id,
            "manifest_sha256": release.manifest_sha256,
            "released_at": release.released_at,
            "source_type": release.source_type,
            "source_filename": release.file.source_filename if release.file else None,
            "source_sha256": release.file.source_sha256 if release.file else None,
            "samples": {
                "approved": len(release.approved),
                "added": len(self.added),
                "in_workbook": self.in_workbook,
                "replaced": self.replaced,
                "held": len(self.held),
            },
            "first_sample_date": min(days).isoformat() if days else None,
            "last_sample_date": max(days).isoformat() if days else None,
            "differs_from_workbook": self.differs,
            "held": self.held,
        }


# --- Reading releases ----------------------------------------------------------------------------


def read_releases(folder: Path | str) -> list[Release]:
    """Every release in ``folder``, oldest first."""
    found = [
        _read_release(path)
        for path in Path(folder).iterdir()
        if path.is_dir() and not path.name.startswith(".")
    ]
    return sorted(found, key=lambda release: release.released_at)


def _read_release(folder: Path) -> Release:
    problems = release_problems(folder)
    if problems:
        raise ReleaseError(
            f"Release {folder.name} is not as it was published: {'; '.join(problems)}. "
            "Restore it from its cloud copy before building."
        )
    try:
        manifest_content = (folder / "manifest.json").read_bytes()
        manifest = json.loads(manifest_content)
        batch_content = (folder / "batch.json").read_bytes()
        batch = json.loads(batch_content)
        review = json.loads((folder / "review.json").read_bytes())
        raw = {path.name: path.read_bytes() for path in sorted((folder / "raw").iterdir())}
        uploaded = [name for name, content in raw.items() if _sha256(content) == batch["rawSha256"]]
        if review["decision"] != "approved" or review["batchSha256"] != _sha256(batch_content):
            raise ReleaseError(f"Release {folder.name} holds samples that nobody approved")
        if not uploaded:
            raise ReleaseError(f"Release {folder.name} does not hold the file that was uploaded")
        original = (batch.get("original") or {}).get("filename")
        file, unreadable = _read_file(
            batch["sourceType"],
            [
                *((original or name, raw[name]) for name in raw if name not in uploaded),
                (batch["filename"], raw[uploaded[0]]),
            ],
            date.fromisoformat(batch["sampleDate"]) if batch["sampleDate"] else None,
        )
        return Release(
            release_id=manifest["releaseId"],
            manifest_sha256=_sha256(manifest_content),
            released_at=manifest["releasedAt"],
            received_on=datetime.fromisoformat(batch["receivedAt"]).date(),
            source_type=batch["sourceType"],
            approved=batch["records"],
            file=file,
            unreadable=unreadable,
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        reason = f"Release {folder.name} is not one the portal writes: {error!r}"
        raise ReleaseError(reason) from error


def _read_file(
    source_type: str, files: list[tuple[str, bytes]], sample_date: date | None
) -> tuple[IntakeFile | None, str | None]:
    """The first file that can be read. The lab's own workbook comes first: it is not rounded."""
    parse = parse_mdnr_lab_file if source_type == LAB else parse_bcd_sonde_csv
    reason = None
    for name, content in files if source_type == LAB else files[-1:]:
        try:
            return parse(content, name, sample_date=sample_date), None
        except Exception as error:  # damaged spreadsheets fail in ways their reader does not list
            reason = f"{name} cannot be read: {error}"
    return None, reason


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# --- Samples -------------------------------------------------------------------------------------


class _Sample(NamedTuple):
    """Identifies a sample: kind, then lake layer, probe depth or stream station, then day."""

    kind: str
    place: str | float
    day: date

    def __str__(self) -> str:
        if self.kind == "lake_probe":
            name = f"Lake probe at {self.place:g} ft"
        elif self.kind == "lake_chemistry":
            name = _LAYER_NAMES.get(self.place, "Lake")
        else:
            name = site_label(self.place) + (" probe" if self.kind == "stream_probe" else "")
        return f"{name}, {self.day}"


def _sample(record: IntakeRecord) -> _Sample | None:
    if record.sample_date is None:
        return None
    place = {
        LakeChemistryRecord: "parameter",
        LakeProbeRecord: "depth_ft",
    }.get(type(record), "site")
    return _Sample(_KINDS[type(record)], getattr(record, place), record.sample_date)


def _values(record: IntakeRecord) -> dict[str, float]:
    if isinstance(record, LakeChemistryRecord):
        values = {"TP": record.value}
    elif isinstance(record, StreamChemistryRecord):
        values = {"TP": record.tp_ug_l}
    else:
        values = {name: getattr(record, name, None) for name in _READING_NAMES}
    return {name: value for name, value in values.items() if value is not None}


@dataclass(frozen=True)
class _Approved:
    """One sample as the portal showed it to the reviewer."""

    name: str
    sample: _Sample | None
    values: dict[str, float]
    #: The blocking findings the reviewer saw, by code.
    findings: dict[str, str]


def _approved(item: Mapping[str, Any], depths: Collection[float]) -> _Approved:
    readings, kind, day = item["readings"], item["kind"], item["sampleDate"]
    if kind == "lake_chemistry":
        place = _LAYER_PARAMETERS.get(item["layer"])
    elif kind == "lake_probe":
        place = _profile_depth(readings.get("depth_ft"), depths)
    else:  # a release outlives the name its station had
        place = workbook_site(item["site"]) or item["site"]
    sample = _Sample(kind, place, date.fromisoformat(day)) if place is not None and day else None
    values = readings if kind.endswith("probe") else {"TP": item["tpUgL"]}
    return _Approved(
        name=str(sample) if sample else f"{item['site']}, row {item['rowNum']}",
        sample=sample,
        values={n: v for n, v in values.items() if n != "depth_ft" and v is not None},
        findings={f["code"]: f["message"] for f in item["findings"] if f["blocking"]},
    )


def _profile_depth(depth_ft: float | None, depths: Collection[float]) -> float | None:
    """The profile depth a reading was taken for, or the reading's own depth when none is near."""
    if depth_ft is None or not depths:
        return depth_ft
    nearest = min(depths, key=lambda depth: abs(depth - depth_ft))
    return nearest if abs(nearest - depth_ft) <= _DEPTH_TOLERANCE_FT else depth_ft


def _disagreements(
    ours: Mapping[str, float], theirs: Mapping[str, float], *, probe_digits: int
) -> list[str]:
    """The readings both have that are different numbers, not one number rounded.

    TP is written to 0.01 or finer everywhere. ``probe_digits`` says the same for probe readings.
    """
    return [
        name
        for name in ours
        if name in theirs
        and not agree_when_rounded(ours[name], theirs[name], 2 if name == "TP" else probe_digits)
    ]


def _differs_from_typed(ours: Mapping[str, float], typed: Mapping[str, float]) -> list[str]:
    """As ``_disagreements``, for the workbook, where some probe readings are whole numbers."""
    return _disagreements(ours, typed, probe_digits=0)


def _compared(names: Iterable[str], ours: Mapping, theirs: Mapping, holder: str) -> str:
    def shown(values: Mapping[str, float], name: str) -> str:
        return f"{values[name]:g}" if name in values else "blank"

    return "; ".join(
        f"{_READING_NAMES.get(name, name)} is {shown(ours, name)} in the file "
        f"and {shown(theirs, name)} {holder}"
        for name in names
    )


# --- Joining -------------------------------------------------------------------------------------


def join_releases(
    dataset: RemediatedDataset, releases: Sequence[Release]
) -> tuple[RemediatedDataset, list[JoinedRelease]]:
    """``dataset`` with the approved samples it lacks, and what became of each release.

    What the workbook holds is never replaced, only compared. Of two releases with the same sample
    the newer counts. ``dataset`` itself does not change.
    """
    workbook = _WorkbookSamples(dataset.extract)
    taken: set[_Sample] = set()
    joined = [_judge(release, workbook, taken) for release in reversed(releases)][::-1]
    if not any(item.added for item in joined):
        return dataset, joined

    combined = dataset.model_copy(deep=True)
    extract = combined.extract
    flows = {r.record_date: r.usgs_flow_cfs for r in extract.flow_rain}
    labels = {r.parameter: r.depth_label for r in extract.lake_chemistry}
    for item in joined:
        for record in item.added:
            if isinstance(record, LakeChemistryRecord):
                record.depth_label = labels.get(record.parameter, record.depth_label)
            elif isinstance(record, StreamChemistryRecord):
                rise = flow_rise(flows, record.sample_date)
                record.is_storm = rise is not None and rise.is_storm
            getattr(extract, _KINDS[type(record)]).append(record)
        item.weighted = _weighted(extract, item, labels.get("vol_wt_tp"))
        extract.lake_chemistry += item.weighted
    _put_in_order(extract)
    added = [record for item in joined for record in (*item.added, *item.weighted)]
    _refresh_yearly_values(combined, added)
    _refresh_main_menu(combined)
    extract.metadata["approved_files"] = [item.report() for item in joined if item.added]
    return combined, joined


def _put_in_order(extract: WorkbookExtract) -> None:
    """Sort as the workbook is, series by series and each by date. Charts draw rows as they come."""
    for kind, series in (
        ("lake_chemistry", "parameter"),
        ("stream_chemistry", "site"),
        ("stream_probe", "site"),
    ):
        records = getattr(extract, kind)
        order = list(dict.fromkeys(getattr(r, series) for r in records))
        records.sort(key=lambda r: (order.index(getattr(r, series)), r.sample_date or date.min))
    extract.lake_probe.sort(key=lambda r: r.sample_date)


class _WorkbookSamples:
    def __init__(self, extract: WorkbookExtract) -> None:
        self.depths = {r.depth_ft for r in extract.lake_probe}
        self.by_sample: dict[_Sample, IntakeRecord] = {}
        self.by_place: dict[tuple[str, str | float], list[IntakeRecord]] = defaultdict(list)
        for record in (
            *extract.lake_chemistry,
            *extract.lake_probe,
            *extract.stream_chemistry,
            *extract.stream_probe,
        ):
            sample = _sample(record)
            if sample and _values(record):  # a row without a result does not hold the sample
                self.by_sample[sample] = record
                self.by_place[sample[:2]].append(record)

    def under_another_date(self, sample: _Sample, values: Mapping[str, float]) -> date | None:
        """The day on which the workbook has the same readings, when it is only days away."""
        for record in self.by_place[sample[:2]]:
            apart, typed = abs((record.sample_date - sample.day).days), _values(record)
            if 0 < apart <= _SAME_VISIT_DAYS and values.keys() & typed.keys():
                if not _differs_from_typed(values, typed):
                    return record.sample_date
        return None


def _judge(release: Release, workbook: _WorkbookSamples, taken: set[_Sample]) -> JoinedRelease:
    """Sort one release's samples. ``taken`` collects those that need no older release."""
    item = JoinedRelease(release)
    records = [
        r.model_copy(update={"depth_ft": _profile_depth(r.depth_ft, workbook.depths)})
        if isinstance(r, LakeProbeRecord)
        else r
        for r in (release.file.records if release.file else ())
    ]
    report = evaluate_intake_qa(records, as_of=release.received_on)
    read = {sample: d for d in report.decisions if (sample := _sample(d.record))}
    for entry in release.approved:
        approved = _approved(entry, workbook.depths)
        sample, decision = approved.sample, read.get(approved.sample)
        if sample in taken:
            item.replaced += 1
        elif sample in workbook.by_sample:
            taken.add(sample)
            item.in_workbook += 1
            if decision:
                ours, typed = _values(decision.record), _values(workbook.by_sample[sample])
                if names := _differs_from_typed(ours, typed):
                    reason = _compared(names, ours, typed, "in the workbook")
                    item.differs.append({"sample": approved.name, "reason": reason})
        elif reason := _reason_to_hold(approved, decision, release, workbook):
            item.held.append({"sample": approved.name, "reason": reason})
        else:
            taken.add(sample)
            item.added.append(_as_workbook_row(decision, approved, release.release_id))
    return item


def _reason_to_hold(
    approved: _Approved, decision: QaDecision | None, release: Release, workbook: _WorkbookSamples
) -> str | None:
    if release.unreadable:
        return release.unreadable
    if approved.sample is None or decision is None:
        return next(iter(approved.findings.values()), "The file does not hold this sample")
    for finding in decision.findings:
        if finding.blocking and not _is_settled(finding, approved):
            unseen = finding.code in _SETTLED_BY_APPROVAL
            return finding.message + (". The reviewer was not shown this" if unseen else "")
    ours, shown = _values(decision.record), approved.values
    if names := [*_disagreements(ours, shown, probe_digits=2), *(ours.keys() ^ shown.keys())]:
        return _compared(names, ours, shown, "in the approval")
    if approved.sample.kind == "lake_probe" and approved.sample.place not in workbook.depths:
        depths = ", ".join(f"{depth:g}" for depth in sorted(workbook.depths))
        return f"{approved.sample.place:g} ft is not a depth of the lake profile: {depths} ft"
    if day := workbook.under_another_date(approved.sample, ours):
        return f"The workbook has the same readings here on {day}, so this may be that sample"
    return None


def _is_settled(finding: QaFinding, approved: _Approved) -> bool:
    if finding.code == "cross_site_duplicate" and finding.evidence["independent_replicates"]:
        return True  # each site has bottles of its own, so the lab file answers the question
    return finding.code in _SETTLED_BY_APPROVAL and finding.code in approved.findings


def _as_workbook_row(decision: QaDecision, approved: _Approved, release_id: str) -> IntakeRecord:
    """The sample in the shape of a workbook row. Its bottles and lab notes stay in the release."""
    record = decision.record
    place = record.source_ref.replace("!", ", rows " if ":" in record.source_ref else ", ")
    codes = dict.fromkeys(f.code for f in decision.findings if f.code in approved.findings)
    return type(record)(
        **{name: getattr(record, name) for name in type(record).model_fields}
        | {
            "source_ref": f"{release_id}: {place}",
            "flags": [f"approved_despite_{code}" for code in codes],
        }
    )


# --- Results worked out from the samples ---------------------------------------------------------


def _weighted(
    extract: WorkbookExtract, item: JoinedRelease, label: str | None
) -> list[LakeChemistryRecord]:
    """Volume-weighted TP for each day on which ``item`` completed the three layers."""
    known = {
        (r.sample_date, r.parameter): r.value for r in extract.lake_chemistry if r.value is not None
    }
    results = []
    for day in dict.fromkeys(
        r.sample_date for r in item.added if isinstance(r, LakeChemistryRecord)
    ):
        layers = [known.get((day, parameter)) for parameter in _LAYER_NAMES]
        if None in layers or (day, "vol_wt_tp") in known:
            continue
        value = volume_weighted_tp(*layers, extract.reference_constants.vol_weights)
        results.append(
            LakeChemistryRecord(
                sample_date=day,
                parameter="vol_wt_tp",
                depth_label=label,
                value=value,
                raw_value=repr(value),
                row_num=0,
                source_ref=f"{item.release.release_id}: weighted from the three layers of {day}",
            )
        )
    return results


def _refresh_yearly_values(dataset: RemediatedDataset, added: Sequence[IntakeRecord]) -> None:
    """Redo the yearly figures that are typed into the workbook, where samples were added.

    They are plain means of a year's samples, and the sediment release its oxygen profiles give.
    A year the workbook has no row for gets one when it has enough samples to describe a year. The
    workbook's own attainment figure stays as typed; the engine works out its own.
    """
    extract, streams = dataset.extract, stream_tp_series(dataset)
    stats = extract.metadata[LAKE_STATS_KEY] = annual_lake_tp_stats(extract)
    sediment = annual_sediment_release(extract.lake_probe)
    rows = {row.year: row for row in extract.annual_averages}
    model_rows = {row.year: row for row in extract.lake_tp_model}

    for year in sorted({record.sample_date.year for record in added}):
        gained = [r for r in added if r.sample_date.year == year]
        gained_sites = {r.site for r in gained if isinstance(r, StreamChemistryRecord)}
        gained_lake_tp = any(getattr(r, "parameter", None) == "vol_wt_tp" for r in gained)
        lake = stats.get(str(year), {"n_samples": 0})
        enough = lake["n_samples"] >= MIN_SAMPLES_PER_YEAR
        row = rows.get(year)
        if row is None:
            if not enough or not rows:
                continue
            sites = rows[max(rows)].stream_tp_by_site
            row = AnnualAverageRecord(year=year, stream_tp_by_site=dict.fromkeys(sites), row_num=0)
            extract.annual_averages.append(row)
        if gained_lake_tp and (enough or row.lake_tp is not None):
            row.lake_tp = lake["mean_ug_l"]
            if year in model_rows:
                model_rows[year].observed_tp = lake["mean_ug_l"]
        if year in sediment and any(isinstance(r, LakeProbeRecord) for r in gained):
            row.sediment_release = sediment[year].release_lb
        for site, typed in row.stream_tp_by_site.items():
            station, name = SAMPLING_SITE.get(site, site), f"stream_tp_by_site.{site}"
            samples = [o.value for o in streams.get(station, ()) if o.day.year == year]
            is_measured = typed is not None and name not in row.modeled_fill_fields
            if station in gained_sites and (is_measured or len(samples) >= MIN_SAMPLES_PER_YEAR):
                row.stream_tp_by_site[site] = fmean(samples)
                row.modeled_fill_fields = [f for f in row.modeled_fill_fields if f != name]
        row.source_ref = " and ".join(filter(None, (row.source_ref, "approved files")))


def _refresh_main_menu(dataset: RemediatedDataset) -> None:
    """The last value, date and colour the Main Menu shows, wherever a newer sample was added."""
    lake, streams = lake_menu_series(dataset), stream_tp_series(dataset)
    for entry in dataset.extract.warnings:
        station = SAMPLING_SITE.get(entry.site, entry.site)
        series = lake.get(entry.parameter) or streams.get(station)
        if not series or (entry.last_date and series[-1].day <= entry.last_date):
            continue
        last = series[-1]
        entry.last_value, entry.last_date, entry.source_ref = last.value, last.day, last.source_ref
        entry.status = threshold_status(last.value, entry.yellow_threshold, entry.red_threshold)


# --- One dataset per file ------------------------------------------------------------------------


def datasets_by_file(
    joined: Iterable[JoinedRelease], dataset_version: str, generated_at: datetime
) -> list[RemediatedDataset]:
    """The added samples as a dataset for each source file.

    The database ties every result to the file of its import batch. Loading these beside the
    workbook keeps each lab result tied to the lab's file.
    """
    by_file: dict[tuple[str, str], list[IntakeRecord]] = defaultdict(list)
    for item in joined:
        if item.added:
            file = item.release.file
            by_file[file.source_filename, file.source_sha256] += [*item.added, *item.weighted]
    datasets = []
    for (filename, sha256), records in by_file.items():
        source = {"source_filename": filename, "source_sha256": sha256}
        datasets.append(
            RemediatedDataset(
                extract=WorkbookExtract(
                    **source,
                    extracted_at=generated_at,
                    **{
                        kind: [r for r in records if _KINDS[type(r)] == kind]
                        for kind in _KINDS.values()
                    },
                ),
                correction_log=CorrectionLog(
                    **source,
                    dataset_version=dataset_version,
                    generated_at=generated_at,
                    total_defects=0,
                    total_affected_records=0,
                ),
            )
        )
    return datasets
