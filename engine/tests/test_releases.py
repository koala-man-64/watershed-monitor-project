"""Approved files from the portal joining the workbook's samples.

Releases are written here in the portal's own layout, and every expected number is worked out by hand:
the lake's layers weigh 0.25, 0.5 and 0.25, and each synthetic sample has three bottles 0.1 apart.
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from plia_engine.bake import bake
from plia_engine.contracts import (
    AnnualAverageRecord,
    FlowRainRecord,
    LakeChemistryRecord,
    LakeProbeRecord,
    LakeTpModelRecord,
    ReferenceConstants,
    RemediatedDataset,
    StreamChemistryRecord,
    WarningEntry,
    WorkbookExtract,
)
from plia_engine.db import (
    approve_batch,
    create_db_engine,
    create_session_factory,
    load_remediated_dataset,
    publish_batch,
    seed_reference_data,
)
from plia_engine.db.models import Base
from plia_engine.exports import export_compliance_pdf, export_macro_free_xlsx
from plia_engine.releases import ReleaseError, datasets_by_file, join_releases, read_releases
from plia_engine.remediate import remediate_workbook

NOV_4, DEC_18 = date(2026, 11, 4), date(2026, 12, 18)
LAYERS = {"Lake Sur": "Sur", "Lake Mid": "Mid", "Lake Bot": "Bot"}


# --- A small workbook ----------------------------------------------------------------------------


def stream(site: str, day: date, value: float | None, row: int) -> StreamChemistryRecord:
    return StreamChemistryRecord(
        site=site,
        sample_date=day,
        tp_ug_l=value,
        raw_value=repr(value),
        row_num=row,
        source_ref=f"Stream Chemistry!C{row}",
    )


def lake_layers(day: date, row: int, *values: float) -> list[LakeChemistryRecord]:
    names = (("sur_tp", "Sur"), ("mid_tp", "Mid (7.5-60)"), ("bot_tp", "Bot (75-90)"))
    return [
        LakeChemistryRecord(
            sample_date=day,
            parameter=name,
            depth_label=label,
            value=value,
            row_num=row,
            source_ref=f"Lake Chemistry!{column}{row}",
        )
        for (name, label), value, column in zip(
            (("vol_wt_tp", "Vol Wt TP"), *names), values, "FCDE", strict=True
        )
    ]


def workbook() -> RemediatedDataset:
    """One visit to the lake on 2026-11-04, and a river that rises 30% on 2026-12-18."""
    lake = lake_layers(NOV_4, 779, 8.0, 6.0, 8.0, 10.0)
    return remediate_workbook(
        WorkbookExtract(
            source_filename="december.xlsm",
            source_sha256="0" * 64,
            extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
            reference_constants=ReferenceConstants(
                vol_weights={"sur": 0.25, "mid": 0.5, "bot": 0.25}
            ),
            lake_chemistry=lake,
            lake_probe=[
                LakeProbeRecord(
                    sample_date=NOV_4,
                    depth_ft=depth,
                    temp_f=50.0,
                    do_mg_l=9.0,
                    row_num=row,
                    source_ref=f"Lake Probe!B{row}:H{row}",
                )
                for depth, row in ((0.0, 3830), (15.0, 3832))
            ],
            stream_chemistry=[
                stream("Stone", NOV_4, 10.0, 520),
                stream("Haze", NOV_4, 12.0, 308),
                stream("Haze", date(2026, 12, 4), 11.123456789012345, 309),
            ],
            flow_rain=[
                FlowRainRecord(
                    record_date=DEC_18 - timedelta(days=4 - i), usgs_flow_cfs=q, row_num=0
                )
                for i, q in enumerate((100.0, 100.0, 100.0, 100.0, 130.0))
            ],
            annual_averages=[
                AnnualAverageRecord(
                    year=2026,
                    lake_tp=8.0,
                    pct_attainment=50.0,
                    stream_tp_by_site={"Stone": 10.0, "Haze": 11.56, "NB Dead": None},
                    row_num=64,
                    source_ref="Annual Averages!B64:AJ64",
                )
            ],
            lake_tp_model=[
                LakeTpModelRecord(year=2026, modeled_tp=8.0, observed_tp=8.0, row_num=63),
                LakeTpModelRecord(year=2027, modeled_tp=8.0, row_num=64),
            ],
            warnings=[
                WarningEntry(
                    site="Platte Lake",
                    parameter="vol_wt_tp",
                    last_value=8.0,
                    last_date=NOV_4,
                    yellow_threshold=9.0,
                    red_threshold=10.0,
                    status="normal",
                ),
                WarningEntry(
                    site="Haze",
                    parameter="tp",
                    last_value=11.12,
                    last_date=date(2026, 12, 4),
                    yellow_threshold=18.0,
                    red_threshold=22.0,
                    status="normal",
                ),
            ],
        )
    )


# --- Releases as the portal writes them ----------------------------------------------------------


def as_json(value: Any) -> bytes:
    return json.dumps(value, indent=2).encode() + b"\n"


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def seal(folder: Path) -> None:
    """Write the manifest for what the folder holds now."""
    own = {"manifest.json", "manifest.json.sha256"}
    files = [p for p in sorted(folder.rglob("*")) if p.is_file() and p.name not in own]
    manifest = as_json(
        {
            "releaseId": folder.name,
            "releasedAt": json.loads((folder / "batch.json").read_bytes())["receivedAt"],
            "files": [
                {"path": p.relative_to(folder).as_posix(), "sha256": sha256(p.read_bytes())}
                for p in files
            ],
        }
    )
    (folder / "manifest.json").write_bytes(manifest)
    (folder / "manifest.json.sha256").write_text(f"{sha256(manifest)}  manifest.json\n")


def publish(
    root: Path,
    release_id: str,
    text: str,
    records: list[dict[str, Any]],
    *,
    source_type: str = "mdnr_lab",
    received: date = date(2026, 12, 24),
    filename: str | None = None,
    sample_date: str | None = None,
    also: dict[str, bytes] | None = None,
) -> Path:
    folder = root / release_id
    (folder / "raw").mkdir(parents=True)
    filename = filename or f"{release_id}.csv"
    raw = {filename: text.encode(), **(also or {})}
    for name, content in raw.items():
        (folder / "raw" / name).write_bytes(content)
    batch = as_json(
        {
            "receivedAt": f"{received}T12:00:00.000Z",
            "receivedBy": "Somebody Private",
            "sourceType": source_type,
            "filename": filename,
            "sampleDate": sample_date,
            "rawSha256": sha256(text.encode()),
            "records": records,
        }
    )
    (folder / "batch.json").write_bytes(batch)
    review = {"decision": "approved", "reviewer": "Somebody Private", "batchSha256": sha256(batch)}
    (folder / "review.json").write_bytes(as_json(review))
    seal(folder)
    return folder


def approved(site: str, day: date | None, tp: float | None, *findings: str) -> dict[str, Any]:
    """One TP result as the portal stored it, with the blocking findings the reviewer saw."""
    return {
        "rowNum": 2,
        "kind": "lake_chemistry" if site in LAYERS else "stream_chemistry",
        "site": "Platte Lake" if site in LAYERS else site,
        "sampleDate": day.isoformat() if day else None,
        "tpUgL": tp,
        "layer": LAYERS.get(site),
        "readings": {},
        "findings": [{"code": c, "message": f"Saw {c}", "blocking": True} for c in findings],
    }


def lab_csv(values: dict[str, float], day: date, spread: float = 0.1) -> str:
    lines = ["Site Name,Sample Date,Bottle,TP,Average"]
    for site, value in values.items():
        for bottle, offset in (("a", -spread), ("b", 0.0), ("c", spread)):
            average = repr(value) if bottle == "b" else ""
            lines.append(f"{site},{day:%m/%d/%Y},{site} {bottle},{value + offset!r},{average}")
    return "\n".join(lines) + "\n"


def lab_release(
    root: Path, release_id: str, values: dict[str, float], day: date = DEC_18, **options: Any
) -> Path:
    """A lab file whose approval holds just what the file says."""
    records = [approved(site, day, value) for site, value in values.items()]
    options.setdefault("received", day + timedelta(days=6))
    return publish(root, release_id, lab_csv(values, day), records, **options)


def reasons(notes: list[dict[str, str]]) -> dict[str, str]:
    return {note["sample"]: note["reason"] for note in notes}


# --- Joining -------------------------------------------------------------------------------------

VISIT = {"Lake Sur": 8.0, "Lake Mid": 10.0, "Lake Bot": 12.0, "Stone": 14.0, "Haze": 20.0}


def test_approved_samples_join_the_workbook(tmp_path: Path) -> None:
    lab_release(tmp_path, "r1", VISIT)
    dataset = workbook()
    before = dataset.model_dump()
    joined, (item,) = join_releases(dataset, read_releases(tmp_path))
    assert dataset.model_dump() == before

    # In the workbook's order: one series after another, each by date.
    extract = joined.extract
    lake = [(r.parameter, str(r.sample_date), r.value) for r in extract.lake_chemistry]
    assert lake == [
        ("vol_wt_tp", "2026-11-04", 8.0),
        ("vol_wt_tp", "2026-12-18", 10.0),  # 0.25 * 8 + 0.5 * 10 + 0.25 * 12
        ("sur_tp", "2026-11-04", 6.0),
        ("sur_tp", "2026-12-18", 8.0),
        ("mid_tp", "2026-11-04", 8.0),
        ("mid_tp", "2026-12-18", 10.0),
        ("bot_tp", "2026-11-04", 10.0),
        ("bot_tp", "2026-12-18", 12.0),
    ]
    assert [r.depth_label for r in extract.lake_chemistry[::2]] == [
        r.depth_label for r in extract.lake_chemistry[1::2]
    ]
    assert [(r.site, r.tp_ug_l, r.is_storm) for r in extract.stream_chemistry] == [
        ("Stone", 10.0, False),
        ("Stone", 14.0, True),  # the river was up 30%
        ("Haze", 12.0, False),
        ("Haze", 11.123456789012345, False),
        ("Haze", 20.0, True),
    ]
    stone = extract.stream_chemistry[1]
    assert (stone.source_ref, stone.flags) == ("r1: CSV, rows 11:13", [])

    # Figures typed into the workbook follow the samples; its own attainment figure stays.
    (year,) = extract.annual_averages
    assert (year.lake_tp, year.pct_attainment) == (9.0, 50.0)
    assert year.stream_tp_by_site == {
        "Stone": 12.0,
        "Haze": pytest.approx((12 + 11.123456789012345 + 20) / 3),
        "NB Dead": None,
    }
    assert year.source_ref == "Annual Averages!B64:AJ64 and approved files"
    assert [r.observed_tp for r in extract.lake_tp_model] == [9.0, None]
    lake_menu, haze_menu = extract.warnings
    assert (lake_menu.last_value, lake_menu.last_date, lake_menu.status) == (
        10.0,
        DEC_18,
        "yellow",
    )
    assert (haze_menu.last_value, haze_menu.status) == (20.0, "yellow")

    report = item.report()
    assert report["samples"] == {
        "approved": 5,
        "added": 5,
        "in_workbook": 0,
        "replaced": 0,
        "held": 0,
    }
    assert (report["first_sample_date"], report["last_sample_date"]) == ("2026-12-18",) * 2
    assert "Private" not in json.dumps(report)  # every reader of the site can open the manifest


def test_no_release_changes_nothing() -> None:
    dataset = workbook()
    assert join_releases(dataset, []) == (dataset, [])


def test_the_workbook_is_compared_and_never_replaced_or_doubled(tmp_path: Path) -> None:
    dec_4 = date(2026, 12, 4)
    lab_release(tmp_path, "r1", {"Haze": 11.12, "Carter": 9.0}, dec_4)
    lab_release(tmp_path, "r2", {"Stone": 10.4}, NOV_4)
    joined, (first, second) = join_releases(workbook(), read_releases(tmp_path)[::-1])
    assert [r.tp_ug_l for r in joined.extract.stream_chemistry if r.site == "Stone"] == [10.0]
    # r2 was received first, so reversing puts r1 back in front. 11.12 is 11.123456789012345 rounded.
    assert (first.in_workbook, first.differs, len(first.added)) == (1, [], 1)
    assert (second.in_workbook, second.added) == (1, [])
    assert reasons(second.differs) == {
        "Stone, 2026-11-04": "TP is 10.4 in the file and 10 in the workbook"
    }


def test_the_newest_release_of_a_sample_counts(tmp_path: Path) -> None:
    lab_release(tmp_path, "a-corrected", {"Stone": 9.0}, received=date(2027, 1, 5))
    lab_release(tmp_path, "b-first", {"Stone": 90.0, "Haze": 12.0}, received=date(2026, 12, 24))
    joined, items = join_releases(workbook(), read_releases(tmp_path))
    assert [(i.release.release_id, len(i.added), i.replaced) for i in items] == [
        ("b-first", 1, 1),
        ("a-corrected", 1, 0),
    ]
    stone = [r.tp_ug_l for r in joined.extract.stream_chemistry if r.site == "Stone"]
    assert stone == [10.0, 9.0]


def test_layers_from_two_files_are_weighted_once_complete(tmp_path: Path) -> None:
    lab_release(tmp_path, "r1", {"Lake Sur": 8.0, "Lake Mid": 10.0}, received=date(2026, 12, 22))
    lab_release(tmp_path, "r2", {"Lake Bot": 12.0}, received=date(2026, 12, 24))
    _, (first, second) = join_releases(workbook(), read_releases(tmp_path))
    assert (first.weighted, [r.value for r in second.weighted]) == ([], [10.0])


def test_a_missing_layer_does_not_replace_the_weighted_value_of_the_workbook(
    tmp_path: Path,
) -> None:
    dataset = workbook()
    dataset.extract.lake_chemistry = [
        r for r in dataset.extract.lake_chemistry if r.parameter != "bot_tp"
    ]
    lab_release(tmp_path, "r1", {"Lake Bot": 90.0}, NOV_4)
    joined, (item,) = join_releases(dataset, read_releases(tmp_path))
    weighted = [r.value for r in joined.extract.lake_chemistry if r.parameter == "vol_wt_tp"]
    assert (len(item.added), item.weighted, weighted) == (1, [], [8.0])


# --- What is held back ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (approved("Stone", DEC_18, 41.0), "TP is 14 in the file and 41 in the approval"),
        (approved("Stone", DEC_18, None), "TP is 14 in the file and blank in the approval"),
        (approved("Carter", DEC_18, 14.0), "The file does not hold this sample"),
        (approved("Mystery Creek", DEC_18, 14.0, "unknown_site"), "Saw unknown_site"),
        (approved("Stone", None, 14.0, "missing_date"), "Saw missing_date"),
        ({**approved("Lake Sur", DEC_18, 8.0), "layer": None}, "The file does not hold this"),
    ],
)
def test_a_sample_the_file_does_not_bear_out_is_held(
    tmp_path: Path, record: dict[str, Any], reason: str
) -> None:
    text = lab_csv({"Stone": 14.0, "Lake Sur": 8.0}, DEC_18)
    publish(tmp_path, "r1", text, [record, approved("Lake Sur", DEC_18, 8.0)])
    joined, (item,) = join_releases(workbook(), read_releases(tmp_path))
    (held,) = item.held
    assert held["reason"].startswith(reason)
    assert [r.value for r in item.added] == [8.0]  # the rest of the file is not held up
    assert len(joined.extract.stream_chemistry) == 3


def test_no_approval_turns_a_zero_into_a_result(tmp_path: Path) -> None:
    text = "Site,Date,TP\nStone,12/18/2026,0\nHaze,12/18/2026,501\nCarter,12/28/2026,9\n"
    late = date(2026, 12, 28)
    publish(
        tmp_path,
        "r1",
        text,
        [
            approved("Stone", DEC_18, 0.0, "zero_padding"),
            approved("Haze", DEC_18, 501.0, "out_of_range"),
            approved("Carter", late, 9.0, "implausible_date"),  # received on December 24
        ],
    )
    _, (item,) = join_releases(workbook(), read_releases(tmp_path))
    assert item.added == []
    assert reasons(item.held) == {
        "Stone, 2026-12-18": "TP is 0, which stands for 'not measured'",
        "Haze, 2026-12-18": "TP = 501 is outside 0 to 500",
        "Carter, 2026-12-28": "The sample date 2026-12-28 is in the future",
    }


def test_a_doubt_is_settled_only_by_a_reviewer_who_saw_it(tmp_path: Path) -> None:
    # Bottles of 7, 14 and 21 differ by 50% RSD.
    text = lab_csv({"Stone": 14.0, "Haze": 14.0}, DEC_18, spread=7.0)
    records = [approved("Stone", DEC_18, 14.0, "replicate_rsd"), approved("Haze", DEC_18, 14.0)]
    publish(tmp_path, "r1", text, records)
    _, (item,) = join_releases(workbook(), read_releases(tmp_path))
    (stone,) = item.added
    assert (stone.site, stone.flags) == ("Stone", ["approved_despite_replicate_rsd"])
    (held,) = item.held
    assert held["sample"] == "Haze, 2026-12-18"
    assert "50.0% RSD" in held["reason"] and held["reason"].endswith("not shown this")


@pytest.mark.parametrize(("days_off", "is_held"), [(1, True), (-3, True), (4, False)])
def test_the_same_result_a_day_off_may_be_a_mistyped_date(
    tmp_path: Path, days_off: int, is_held: bool
) -> None:
    # The workbook holds 11.123456789012345 for Haze on 2026-12-04.
    day = date(2026, 12, 4) + timedelta(days=days_off)
    lab_release(tmp_path, "r1", {"Haze": 11.12, "Stone": 11.0}, day)
    _, (item,) = join_releases(workbook(), read_releases(tmp_path))
    assert list(reasons(item.held)) == ([f"Haze, {day}"] if is_held else [])
    assert [r.site for r in item.added] == (["Stone"] if is_held else ["Haze", "Stone"])


# --- Sonde files ---------------------------------------------------------------------------------


def probe(site: str, depth: float | None, **readings: float) -> dict[str, Any]:
    record = approved(site, DEC_18, None)
    depths = {} if depth is None else {"depth_ft": depth}
    kind = "stream_probe" if depth is None else "lake_probe"
    return {**record, "kind": kind, "readings": {**depths, **readings}}


def test_sonde_profile_lands_on_the_depths_of_the_workbook(tmp_path: Path) -> None:
    text = (
        "Date,Site,Depth (m),Temp (C),ODO (mg/L)\n"
        "12/18/2026,Lake,0.0,4.0,11.5\n"
        "12/18/2026,Lake,4.57,4.1,11.4\n"  # 14.99 ft is the 15 ft reading
        "12/18/2026,Lake,8.0,4.2,11.3\n"
        "12/18/2026,Stone,,3.0,12.0\n"
    )
    records = [
        probe("Platte Lake", 0.0, temp_f=39.2, do_mg_l=11.5),
        probe("Platte Lake", 14.99, temp_f=39.38, do_mg_l=11.4),
        probe("Platte Lake", 26.25, temp_f=39.56, do_mg_l=11.3),
        probe("Stone", None, temp_f=37.4, do_mg_l=12.0),
    ]
    publish(tmp_path, "r1", text, records, source_type="bcd_sonde")
    joined, (item,) = join_releases(workbook(), read_releases(tmp_path))
    profile = [(str(r.sample_date), r.depth_ft, r.temp_f) for r in joined.extract.lake_probe]
    assert profile == [
        ("2026-11-04", 0.0, 50.0),
        ("2026-11-04", 15.0, 50.0),
        ("2026-12-18", 0.0, pytest.approx(39.2)),
        ("2026-12-18", 15.0, pytest.approx(39.38)),
    ]
    assert [(r.site, r.do_mg_l) for r in joined.extract.stream_probe] == [("Stone", 12.0)]
    assert list(reasons(item.held).values()) == [
        "26.25 ft is not a depth of the lake profile: 0, 15 ft"
    ]


# --- A new year ----------------------------------------------------------------------------------


@pytest.mark.parametrize("visits", [3, 4])
def test_a_new_year_counts_once_it_has_four_samples(tmp_path: Path, visits: int) -> None:
    layers = {"Lake Sur": 7.0, "Lake Mid": 7.0, "Lake Bot": 7.0}
    for month in range(1, visits + 1):
        # The lake reads 7, 8, 9 and 10 for a mean of 8.5; the North Branch, filed as Dead, 11.
        values = {site: value + month - 1 for site, value in layers.items()} | {"NB Dead": 11.0}
        lab_release(tmp_path, f"r{month}", values, date(2027, month, 5))
    joined, _ = join_releases(workbook(), read_releases(tmp_path))
    old, *new = joined.extract.annual_averages
    assert (old.year, old.lake_tp, old.source_ref) == (2026, 8.0, "Annual Averages!B64:AJ64")
    if visits == 3:
        assert new == []
        assert joined.extract.lake_tp_model[1].observed_tp is None
    else:
        (year,) = new
        assert (year.year, year.lake_tp, year.pct_attainment) == (2027, 8.5, None)
        assert year.stream_tp_by_site == {"Stone": None, "Haze": None, "NB Dead": 11.0}
        assert joined.extract.lake_tp_model[1].observed_tp == 8.5


# --- Custody -------------------------------------------------------------------------------------


def edit(folder: Path, name: str, change: Callable[[dict[str, Any]], Any]) -> None:
    content = json.loads((folder / name).read_bytes())
    change(content)
    (folder / name).write_bytes(as_json(content))


@pytest.mark.parametrize(
    ("tamper", "problem"),
    [
        (lambda f: (f / "raw" / "r1.csv").write_text("Site,Date,TP\n"), "raw/r1.csv was changed"),
        (lambda f: edit(f, "batch.json", lambda b: b.update(records=[])), "batch.json was changed"),
        (lambda f: (f / "review.json").unlink(), "review.json is missing"),
        (lambda f: (f / "raw" / "more.csv").write_text("x"), "raw/more.csv was added"),
        (lambda f: edit(f, "manifest.json", lambda m: m.update(files=[])), "manifest.json was"),
        (lambda f: (f / "manifest.json").unlink(), "missing or unreadable"),
        (lambda f: f.rename(f.with_name("r2")), "belongs to release 'r1'"),
    ],
)
def test_a_release_that_changed_stops_the_build(
    tmp_path: Path, tamper: Callable[[Path], Any], problem: str
) -> None:
    tamper(lab_release(tmp_path, "r1", {"Stone": 9.0}))
    with pytest.raises(ReleaseError, match=problem) as stopped:
        read_releases(tmp_path)
    assert "cloud copy" in str(stopped.value)


@pytest.mark.parametrize(
    ("name", "change", "problem"),
    [
        ("review.json", lambda r: r.update(decision="rejected"), "nobody approved"),
        ("batch.json", lambda b: b["records"].pop(), "nobody approved"),
        ("batch.json", lambda b: b.update(rawSha256="0" * 64), "nobody approved"),
        ("batch.json", lambda b: b.pop("records"), "nobody approved"),
    ],
)
def test_hashes_that_add_up_do_not_replace_an_approval(
    tmp_path: Path, name: str, change: Callable[[dict[str, Any]], Any], problem: str
) -> None:
    folder = lab_release(tmp_path, "r1", {"Stone": 9.0})
    edit(folder, name, change)
    seal(folder)
    with pytest.raises(ReleaseError, match=problem):
        read_releases(tmp_path)


def test_an_unfinished_folder_is_not_a_release(tmp_path: Path) -> None:
    (tmp_path / ".staging-1234").mkdir()
    assert read_releases(tmp_path) == []


def test_the_labs_own_workbook_is_read_before_the_text(tmp_path: Path) -> None:
    exact = {"Stone": 9.123456789}
    records = [approved("Stone", DEC_18, 9.12)]
    text = lab_csv({"Stone": 9.12}, DEC_18)
    lab_file = lab_csv(exact, DEC_18).encode()  # stands in for the .xls, which reads the same way
    publish(tmp_path, "r1", text, records, also={"PRSFH.csv": lab_file})
    publish(
        tmp_path, "r2", text, records, also={"PRSFH.xls": b"damaged"}, received=date(2026, 12, 23)
    )
    damaged, whole = read_releases(tmp_path)
    assert (whole.file.source_filename, whole.file.source_sha256) == ("PRSFH.csv", sha256(lab_file))
    assert (damaged.file.source_filename, damaged.unreadable) == ("r2.csv", None)
    joined, _ = join_releases(workbook(), [whole])
    assert joined.extract.stream_chemistry[1].tp_ug_l == 9.123456789


def test_a_file_the_engine_cannot_read_is_reported_not_fatal(tmp_path: Path) -> None:
    publish(tmp_path, "r1", "nothing here\n", [approved("Stone", DEC_18, 9.0)])
    _, (item,) = join_releases(workbook(), read_releases(tmp_path))
    assert item.report()["source_filename"] is None
    assert "r1.csv cannot be read" in reasons(item.held)["Stone, 2026-12-18"]


# --- Downloads -----------------------------------------------------------------------------------


def test_every_published_result_names_its_own_file(tmp_path: Path) -> None:
    releases = tmp_path / "releases"
    lab_release(releases, "r1", VISIT)
    lab_release(releases, "r2", {"Stone": 9.0}, date(2027, 1, 5))
    dataset = workbook()
    joined, items = join_releases(dataset, read_releases(releases))
    engine = create_db_engine("sqlite://")
    Base.metadata.create_all(engine)
    with create_session_factory(engine)() as session:
        seed_reference_data(session, program_admin_email="admin@example.org")
        added = datasets_by_file(items, "v1", datetime(2027, 1, 12, tzinfo=UTC))
        for source in (dataset, *added):
            batch = load_remediated_dataset(session, source, "admin@example.org")
            approve_batch(session, batch.id, "admin@example.org")
            publish_batch(session, batch.id, "admin@example.org")
        bake(session, tmp_path / "bake", "v1")
    engine.dispose()

    (results,) = (tmp_path / "bake" / "assets").glob("results.*.csv")
    with results.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    by_file = {
        name: sorted(float(r["result_value"]) for r in rows if r["source_dataset"] == name)
        for name in ("r1.csv", "r2.csv")
    }
    assert by_file == {"r1.csv": [8.0, 10.0, 10.0, 12.0, 14.0, 20.0], "r2.csv": [9.0]}
    raw = (releases / "r2" / "raw" / "r2.csv").read_bytes()
    assert {r["source_file_sha256"] for r in rows if r["source_dataset"] == "r2.csv"} == {
        sha256(raw)
    }
    workbook_rows = [r for r in rows if r["source_dataset"] == "december.xlsm"]
    assert len(rows) - len(workbook_rows) == 7
    pdf = export_compliance_pdf(joined, None, tmp_path / "packet.pdf").read_bytes()
    assert b"december.xlsm and 2 approved" in pdf
    sheets = openpyxl.load_workbook(export_macro_free_xlsx(joined, tmp_path / "plain.xlsx"))
    custody = dict(sheets["Custody Metadata"].iter_rows(values_only=True))
    assert custody["Samples from r2.csv"] == f"1, SHA-256 {sha256(raw)}"
