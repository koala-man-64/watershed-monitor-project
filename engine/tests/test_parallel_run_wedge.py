"""The three-cycle parity audit, the freeze drill, and the WQX onboarding crosswalk.

The synthetic snapshots are tiny workbooks whose "cached Excel results" are worked out by hand here.
The full audit runs on the real files where ``.local_ref`` holds them and skips elsewhere.
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import make_url, select, text
from sqlalchemy.orm import Session

from alembic import command
from plia_engine.bake import bake
from plia_engine.contracts import (
    AnnualAverageRecord,
    CorrectionLog,
    LakeChemistryRecord,
    LakeTpModelRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    TribRegressionRecord,
    WorkbookExtract,
)
from plia_engine.db import (
    amend_result,
    approve_batch,
    create_db_engine,
    load_remediated_dataset,
    publish_batch,
    seed_reference_data,
)
from plia_engine.db.models import Activity, Base, Result, Waterbody
from plia_engine.intake import parse_mdnr_lab_file
from plia_engine.parallel_run import (
    run_freeze_at_eol_drill,
    run_parallel_parity_audit,
    verifier,
    verify_exit_archive,
)
from plia_engine.releases import Release
from plia_engine.stations import StationPosition
from plia_engine.wedge import PRESETS, crosswalk_to_wqx

REPOSITORY = Path(__file__).resolve().parents[2]
LOCAL_REF = REPOSITORY / ".local_ref"
JUNE = LOCAL_REF / "No. 1 2026-6-30 PRW PLIA Dist  07-16-26  410PM.xlsm"
DECEMBER = LOCAL_REF / "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
LAB_XLS = LOCAL_REF / "PRSFH Lab Data 260825 Lake & Tribs.xls"
ADMIN = "admin@example.org"


# --- Parity audit --------------------------------------------------------------------------------


def lake_row(day: date, row: int, layers: tuple[float, float, float], weighted: float) -> Any:
    names = ("sur_tp", "mid_tp", "bot_tp", "vol_wt_tp")
    return [
        LakeChemistryRecord(
            sample_date=day,
            parameter=name,
            value=value,
            row_num=row,
            source_ref=f"Lake Chemistry!{column}{row}",
        )
        for name, column, value in zip(names, "CDEF", (*layers, weighted), strict=True)
    ]


def stream_row(site: str, day: date, value: float, cell: str) -> StreamChemistryRecord:
    return StreamChemistryRecord(
        site=site,
        sample_date=day,
        tp_ug_l=value,
        raw_value=repr(value),
        row_num=int(cell[1:]),
        source_ref=f"Stream Chemistry!{cell}",
    )


def make_snapshot(*, august: bool = False) -> WorkbookExtract:
    """Two years of data with weights 0.25, 0.5, 0.25 and one unmonitored year typed as 0.

    With two sites, Annual Averages column G is Stone and column H is Collison.
    """
    lake = [
        *lake_row(date(2025, 6, 1), 39, (6.0, 8.0, 10.0), 8.0),
        *lake_row(date(2026, 6, 30), 40, (7.0, 9.0, 11.0), 9.0),
    ]
    streams = [
        stream_row("Stone", date(2025, 6, 1), 10.0, "C40"),
        stream_row("Stone", date(2026, 6, 30), 12.0, "C41"),
    ]
    if august:
        lake += lake_row(date(2026, 8, 13), 41, (6.8, 8.66, 10.11), 8.5575)
        streams.append(stream_row("Stone", date(2026, 8, 13), 12.89, "C42"))

    def cell(value: float | None, formula: str | None = None) -> dict[str, Any]:
        return {"value": value, "formula": formula}

    return WorkbookExtract(
        source_filename="synthetic.xlsm",
        source_sha256="0" * 64,
        extracted_at=datetime(2026, 12, 24, tzinfo=UTC),
        lake_chemistry=lake,
        stream_chemistry=streams,
        trib_regressions=[
            TribRegressionRecord(
                site="Stone",
                slope=0.5,
                intercept=1.0,
                r_squared=1.0,
                n_points=3,
                source_ref="Trib Flow Corr!D41:D43",
                points=[{"usgs_cfs": x, "site_cfs": 1 + x / 2} for x in (100.0, 120.0, 150.0)],
            )
        ],
        annual_averages=[
            AnnualAverageRecord(
                year=2025,
                lake_tp=8.0,
                sediment_release=100.0,
                stream_tp_by_site={"Stone": 10.0, "Collison": 15.0},
                row_num=63,
            ),
            AnnualAverageRecord(
                year=2026,
                lake_tp=8.78 if august else 9.0,
                sediment_release=200.0,
                stream_tp_by_site={"Stone": 12.445 if august else 12.0, "Collison": 0.0},
                row_num=64,
            ),
        ],
        annual_summary_cells={
            "G43": cell(11.2225 if august else 11.0, "=AVERAGE(G48:G98)"),
            "H42": cell(15.0, "=MAX(H48:H98)"),
            "H43": cell(7.5, "=ROUND(AVERAGE(H48:H98),2)"),
            "E43": cell(204.6),
        },
        lake_tp_model=[
            LakeTpModelRecord(
                year=year, modeled_tp=8.5, observed_tp=observed, squared_error=square, row_num=row
            )
            for year, observed, square, row in ((2025, 8.0, 0.25, 62), (2026, 9.0, 0.25, 63))
        ],
        lake_tp_calibration_meta={
            "value": 0.25,
            "formula": "=SUM(Q47:Q62)",
            "first_year": 2025,
            "last_year": 2025,
        },
        metadata={
            "lake_chemistry_summary": {
                "C36": cell(0.25),
                "D36": cell(0.5),
                "E36": cell(0.25),
                "BM1": cell(8.9),
                "BX3": cell(9.0),
            }
        },
    )


@pytest.fixture
def snapshots(monkeypatch: pytest.MonkeyPatch) -> dict[str, WorkbookExtract]:
    """Workbooks by file name, served in place of extraction."""
    books = {"june.xlsm": make_snapshot(), "december.xlsm": make_snapshot(august=True)}
    monkeypatch.setattr(verifier, "extract_workbook", lambda path: books[path.name])
    return books


def test_clean_cells_match_and_each_defect_shows_its_effect(snapshots: dict[str, Any]) -> None:
    report = run_parallel_parity_audit([Path("june.xlsm"), Path("december.xlsm")])
    assert report["parity_ok"] is True
    june, december = report["cycles"]
    # 2 weighted rows, G43, H42, 3 rating figures, 2 model errors.
    assert june["parity"]["clean_cells"] == 9
    assert december["parity"]["clean_cells"] == 10
    assert june["parity"]["max_relative_error"] < 1e-12
    # H43 averages the zero and Q46 stops early. Both are reproduced as Excel has them.
    assert june["parity"]["defect_cells_reproduced"] == 2
    changed = {d["defect_id"]: d["calculated_cells"] for d in june["defect_deltas"]}
    assert changed["DEF-04"] == [
        {"cell": "Annual Averages!H43", "workbook": 7.5, "corrected": 15.0}
    ]
    assert changed["DEF-14"] == [{"cell": "Lake TP Model!Q46", "workbook": 0.25, "corrected": 0.5}]
    assert changed["DEF-03"] == [
        {"cell": "Annual Averages!E43", "workbook": 204.6, "corrected": 150.0}
    ]
    assert changed["DEF-07"][0]["corrected"] == 9.0
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize(
    ("corrupt", "cell"),
    [
        (lambda x: setattr(x.lake_chemistry[3], "value", 8.001), "Lake Chemistry!F39"),
        (
            lambda x: x.annual_summary_cells["G43"].update(value=11.01),
            "Annual Averages!G43",
        ),
        # A cell that a defect touches must still be reproduced from the typed inputs.
        (lambda x: x.annual_summary_cells["H43"].update(value=9.0), "Annual Averages!H43"),
        (
            lambda x: setattr(x.trib_regressions[0], "slope", 0.51),
            "Trib Flow Corr!D41:D43 Stone slope",
        ),
        (lambda x: x.lake_tp_calibration_meta.update(value=0.3), "Lake TP Model!Q46"),
    ],
)
def test_a_result_excel_does_not_share_fails_parity(
    snapshots: dict[str, Any], corrupt: Any, cell: str
) -> None:
    corrupt(snapshots["june.xlsm"])
    report = run_parallel_parity_audit([Path("june.xlsm")])
    assert report["parity_ok"] is False
    assert [f["cell"] for f in report["cycles"][0]["parity"]["failures"]] == [cell]


def test_nothing_to_compare_is_not_parity(snapshots: dict[str, Any]) -> None:
    book = snapshots["june.xlsm"]
    book.lake_chemistry = [r for r in book.lake_chemistry if r.parameter != "vol_wt_tp"]
    book.trib_regressions, book.lake_tp_model, book.annual_summary_cells = [], [], {}
    assert run_parallel_parity_audit([Path("june.xlsm")])["parity_ok"] is False
    with pytest.raises(ValueError, match="at least one"):
        run_parallel_parity_audit([])


def test_typed_annual_mean_the_samples_do_not_support_is_raised(snapshots: dict[str, Any]) -> None:
    snapshots["june.xlsm"].annual_averages[0].stream_tp_by_site["Stone"] = 12.8915
    report = run_parallel_parity_audit([Path("june.xlsm")])
    means = next(
        d for d in report["cycles"][0]["open_differences"] if d["id"] == "OPEN-ANNUAL-MEANS"
    )
    assert means["items"] == [
        {
            "year": 2025,
            "site": "Stone",
            "workbook": 12.8915,
            "mean_of_samples": 10.0,
            "samples": 1,
        }
    ]
    assert "OPEN-ANNUAL-MEANS" in [item["id"] for item in report["signoff"]["items"]]


def test_model_judged_against_a_mean_the_samples_do_not_support_is_raised(
    snapshots: dict[str, Any],
) -> None:
    def raised() -> list[dict[str, Any]]:
        cycle = run_parallel_parity_audit([Path("june.xlsm")])["cycles"][0]
        by_id = {d["id"]: d for d in cycle["open_differences"]}
        return by_id.get("OPEN-MODEL-OBSERVED", {"items": []})["items"]

    assert raised() == []  # 8.0 and 9.0 are the means of the samples
    snapshots["june.xlsm"].lake_tp_model[0].observed_tp = 7.94
    assert raised() == [
        {
            "year": 2025,
            "site": "Platte Lake",
            "workbook": 7.94,
            "mean_of_samples": 8.0,
            "samples": 1,
        }
    ]


def test_history_reports_silent_edits_between_snapshots(snapshots: dict[str, Any]) -> None:
    paths = [Path("june.xlsm"), Path("december.xlsm")]
    (history,) = run_parallel_parity_audit(paths)["history"]
    assert (history["records_compared"], history["records_added"]) == (10, 5)
    assert history["changed"] == history["removed"] == []

    snapshots["december.xlsm"].stream_chemistry[0].tp_ug_l = 9.5
    del snapshots["december.xlsm"].stream_chemistry[1]
    (history,) = run_parallel_parity_audit(paths)["history"]
    assert history["changed"] == ["Stream Chemistry!C40"]
    assert history["removed"] == ["Stream Chemistry!C41"]


LAB_CSV = """Site Name,Sample Date,Bottle,TP,Average
Lake Sur,8/13/2026,1,6.7,
Lake Sur,8/13/2026,2,6.8,6.801
Lake Sur,8/13/2026,3,6.903,
Lake Mid,8/13/2026,4,8.6,
Lake Mid,8/13/2026,5,8.66,8.657
Lake Mid,8/13/2026,6,8.711,
Lake Bot,8/13/2026,7,10.0,
Lake Bot,8/13/2026,8,10.1,10.106
Lake Bot,8/13/2026,9,10.218,
Stone,8/13/2026,10,12.8,
Stone,8/13/2026,11,12.9,{stone}
Stone,8/13/2026,12,12.97,
"""


def test_lab_increment_is_compared_with_the_values_typed_later(
    snapshots: dict[str, Any], tmp_path: Path
) -> None:
    lab = tmp_path / "PRSFH Lab Data 260825.csv"
    lab.write_text(LAB_CSV.format(stone="12.89"))
    paths = [Path("june.xlsm"), Path("december.xlsm"), lab]
    report = run_parallel_parity_audit(paths)
    cycle = report["cycles"][2]
    assert report["parity_ok"] is True
    assert (cycle["applied_to"], cycle["compared_with"]) == ("june.xlsm", "december.xlsm")
    assert cycle["qa"]["verdict"] == "accepted"
    assert [item["workbook"] for item in cycle["entered_values"]] == [6.8, 8.66, 10.11, 12.89]
    # 0.25 * 6.80 + 0.5 * 8.66 + 0.25 * 10.11
    assert cycle["volume_weighted_tp"]["from_lab_file"] == pytest.approx(8.5575)

    # Had PLIA typed Stone's result wrong, the audit must say so.
    snapshots["december.xlsm"].stream_chemistry[-1].tp_ug_l = 12.98
    failures = run_parallel_parity_audit(paths)["cycles"][2]["parity"]["failures"]
    assert [failure["cell"] for failure in failures] == ["Stream Chemistry!C42"]


def test_results_typed_or_saved_with_fewer_decimals_still_match(
    snapshots: dict[str, Any], tmp_path: Path
) -> None:
    # PLIA pasted these whole, while the CSV was saved from a sheet that shows two decimals.
    *_, stone = snapshots["december.xlsm"].stream_chemistry
    stone.tp_ug_l = 12.888551410698858
    pasted = lake_row(date(2026, 8, 13), 41, (6.801, 8.657, 10.106), 8.55525)
    snapshots["december.xlsm"].lake_chemistry[-4:] = pasted
    lab = tmp_path / "lab.csv"
    lab.write_text(
        "Site,Date,Rep 1,Rep 2,Rep 3,Average\n"
        "Lake Sur,8/13/2026,6.7,6.8,6.9,6.8\n"
        "Lake Mid,8/13/2026,8.6,8.66,8.71,8.66\n"
        "Lake Bot,8/13/2026,10.0,10.1,10.22,10.11\n"
        "Stone,8/13/2026,12.71,13.06,12.89,12.89\n"
    )
    paths = [Path("june.xlsm"), Path("december.xlsm"), lab]
    cycle = run_parallel_parity_audit(paths)["cycles"][2]
    assert cycle["parity"]["failures"] == []
    assert cycle["volume_weighted_tp"]["from_lab_file"] == pytest.approx(8.55525)


def released(text: str, **changes: Any) -> Release:
    fields: dict[str, Any] = {
        "release_id": "r1",
        "manifest_sha256": "0" * 64,
        "released_at": "2026-08-26T12:00:00.000Z",
        "received_on": date(2026, 8, 25),
        "source_type": "mdnr_lab",
        "approved": [],
        "file": parse_mdnr_lab_file(text.encode(), "lab.csv"),
    }
    return Release(**{**fields, **changes})


def test_a_released_lab_file_is_a_live_cycle(snapshots: dict[str, Any]) -> None:
    release = released(LAB_CSV.format(stone="12.89"))
    june, live = run_parallel_parity_audit([Path("june.xlsm")], [release])["cycles"]
    assert "live" not in june
    assert (live["cycle"], live["source"], live["live"], live["release_id"]) == (
        2,
        "lab.csv",
        True,
        "r1",
    )
    # Until PLIA's own workbook holds these samples there is nothing to compare them with.
    assert (live["applied_to"], live["compared_with"]) == ("june.xlsm", None)

    both = [Path("june.xlsm"), Path("december.xlsm")]
    live = run_parallel_parity_audit(both, [release])["cycles"][2]
    assert (live["compared_with"], live["parity"]["ok"]) == ("december.xlsm", True)

    # The parallel run is about phosphorus: a sonde file or one without samples is no cycle.
    others = [
        released("Site,Date,TP\nStone,,9\n"),
        released(LAB_CSV.format(stone="12.89"), source_type="bcd_sonde"),
        released(LAB_CSV.format(stone="12.89"), file=None, unreadable="lab.xls cannot be read"),
    ]
    assert len(run_parallel_parity_audit(both, others)["cycles"]) == 2


def test_a_sample_someone_released_needs_no_second_sign_off(
    snapshots: dict[str, Any], tmp_path: Path
) -> None:
    text = LAB_CSV.format(stone="14.5")  # not the mean of any of its bottles
    (tmp_path / "lab.csv").write_text(text)
    replay = run_parallel_parity_audit([Path("june.xlsm"), tmp_path / "lab.csv"])
    live = run_parallel_parity_audit([Path("june.xlsm")], [released(text)])
    asked = "QA-Stone 2026-08-13 tp_ug_l-average_not_reproduced"
    assert [r["cycles"][1]["qa"]["verdict"] for r in (replay, live)] == ["quarantined"] * 2
    assert asked in [item["id"] for item in replay["signoff"]["items"]]
    assert asked not in [item["id"] for item in live["signoff"]["items"]]


def test_real_three_cycle_parallel_run() -> None:
    if missing := [p.name for p in (JUNE, DECEMBER, LAB_XLS) if not p.is_file()]:
        pytest.skip(f"not in .local_ref: {', '.join(missing)}")
    report = run_parallel_parity_audit([JUNE, DECEMBER, LAB_XLS])
    assert report["parity_ok"] is True
    june, december, lab = report["cycles"]
    assert [c["data_through"] for c in report["cycles"]] == [
        "2026-06-30",
        "2026-12-04",
        "2026-08-13",
    ]
    # Every lake row counted by the audit (742 in December), plus the summary formulas.
    assert december["parity"]["by_family"]["volume-weighted TP"]["cells"] == 742
    assert [c["parity"]["clean_cells"] for c in report["cycles"]] == [907, 916, 27]
    assert max(c["parity"]["max_relative_error"] for c in report["cycles"]) < 1e-12
    for cycle in (june, december):
        assert [d["defect_id"] for d in cycle["defect_deltas"]] == [
            f"DEF-{n:02}" for n in range(1, 15)
        ]
        assert {d["id"]: len(d["items"]) for d in cycle["open_differences"]} == {
            "OPEN-ANNUAL-MEANS": 27,
            "OPEN-MODEL-OBSERVED": 2,
            "OPEN-ATTAINMENT": 6,
        }
        observed = next(d for d in cycle["open_differences"] if d["id"] == "OPEN-MODEL-OBSERVED")
        assert [(i["year"], i["workbook"], i["samples"]) for i in observed["items"]] == [
            (2008, 7.94, 21),
            (2009, 7.78, 19),
        ]
    # Cycle 3: the lab file against the 13 values PLIA typed, and Excel's own F774.
    assert len(lab["entered_values"]) == 13
    assert lab["volume_weighted_tp"]["workbook"] == 8.45153380321398
    assert lab["volume_weighted_tp"]["from_lab_file"] == pytest.approx(8.45153380321398, rel=1e-12)
    assert lab["qa"]["findings"] == {"replicate_rsd": 1}
    assert lab["new_defects"] == []
    (history,) = report["history"]
    assert history["records_compared"] == 13_866
    assert history["changed"] == history["removed"] == []


# --- Freeze drill --------------------------------------------------------------------------------


def seed_and_publish(session: Session) -> None:
    seed_reference_data(session, program_admin_email=ADMIN)
    extract = make_snapshot(august=True)
    dataset = RemediatedDataset(
        extract=extract,
        correction_log=CorrectionLog(
            dataset_version="v1",
            source_filename=extract.source_filename,
            source_sha256=extract.source_sha256,
            generated_at=extract.extracted_at,
            total_defects=0,
            total_affected_records=0,
        ),
    )
    batch = load_remediated_dataset(session, dataset, ADMIN)
    approve_batch(session, batch.id, ADMIN)
    publish_batch(session, batch.id, ADMIN)
    # The awkward rows: a child activity, a geometry, and a result that must stay private.
    parent = session.scalars(select(Activity).order_by(Activity.activity_identifier)).first()
    session.add(
        Activity(
            id=uuid.UUID(int=0),  # sorts before its parent
            project_id=parent.project_id,
            monitoring_location_id=parent.monitoring_location_id,
            parent_activity_id=parent.id,
            activity_identifier="QC-1",
            activity_type="Quality Control Sample-Field Blank",
            start_datetime=parent.start_datetime,
        )
    )
    session.scalars(select(Waterbody)).first().geom = "POLYGON((-86 44,-86 45,-85 45,-86 44))"
    hidden = session.scalars(select(Result).filter_by(result_value=10.11)).one()
    hidden.visibility = "embargoed"
    session.flush()


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_db_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        seed_and_publish(session)
        yield session
    engine.dispose()


def test_drill_leaves_a_complete_archive_that_needs_no_database(
    session: Session, tmp_path: Path
) -> None:
    baked, archive = tmp_path / "baked", tmp_path / "archive"
    bake(session, baked, "v1")
    result = run_freeze_at_eol_drill(session, baked, archive)
    assert result["passed"] is True, result
    assert result["db_detached_ok"] is True
    assert result["tables"]["result"] == 15
    assert result["public_results"] == 14

    session.close()
    session.get_bind().dispose()
    shutil.rmtree(baked)
    assert verify_exit_archive(archive)["ok"] is True

    # Restored with nothing but sqlite3, the way the README tells a successor to do it.
    restored = sqlite3.connect(tmp_path / "restored.sqlite")
    restored.executescript((archive / "database" / "restore.sql").read_text(encoding="utf-8"))
    counted = {
        name: restored.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        for name in result["tables"]
    }
    restored.close()
    assert counted == result["tables"]
    rows = json.loads((archive / "database" / "result.json").read_text(encoding="utf-8"))
    assert sorted(r["result_value"] for r in rows)[-1] == 12.89

    export = (archive / "exports" / "wqx3_results.csv").read_text(encoding="utf-8")
    exported = list(csv.DictReader(io.StringIO(export)))
    assert len(exported) == 14
    assert "10.11" not in {row["Result_Measure"] for row in exported}  # still embargoed
    assert "DO NOT PUBLISH" in (archive / "README.txt").read_text(encoding="utf-8")


def test_drill_fails_when_the_baked_site_is_out_of_date(session: Session, tmp_path: Path) -> None:
    bake(session, tmp_path / "baked", "v1")
    result = session.scalars(select(Result).filter_by(result_value=12.89)).one()
    amend_result(session, result.id, actor_email=ADMIN, reason="Lab re-run", result_value=12.98)
    drill = run_freeze_at_eol_drill(session, tmp_path / "baked", tmp_path / "archive")
    assert drill["passed"] is False
    assert [name for name, ok in drill["checks"].items() if not ok] == ["baked_site_is_current"]


def test_drill_exports_the_positions_the_site_was_baked_with(
    session: Session, tmp_path: Path
) -> None:
    positions = {"PLIA-STONE": StationPosition(44.75, -86.0125, "UNKWN", "Miscellaneous!I13:J13")}
    bake(session, tmp_path / "baked", "v1", positions=positions)
    drill = run_freeze_at_eol_drill(
        session, tmp_path / "baked", tmp_path / "archive", positions=positions
    )
    assert drill["passed"] is True, drill
    export = tmp_path / "archive" / "exports" / "wqx3_results.csv"
    with export.open(encoding="utf-8", newline="") as file:
        placed = {
            row["Location_Identifier"]: row["Location_Latitude"] for row in csv.DictReader(file)
        }
    assert placed["PLIA-STONE"] == "44.75"


def test_archive_check_finds_damage(session: Session, tmp_path: Path) -> None:
    bake(session, tmp_path / "baked", "v1")
    good = tmp_path / "archive"
    run_freeze_at_eol_drill(session, tmp_path / "baked", good)

    def problems(name: str, damage: Any) -> list[str]:
        copy = tmp_path / name
        shutil.copytree(good, copy)
        damage(copy)
        result = verify_exit_archive(copy)
        assert result["ok"] is False
        return result["problems"]

    def asset(folder: Path) -> Path:
        return next((folder / "site" / "assets").glob("summary_latest.*.json"))

    changed = problems("changed", lambda p: asset(p).write_text("{}"))
    assert len(changed) == 2  # by checksum, and again by the site's own manifest
    assert "is missing" in problems("missing", lambda p: asset(p).unlink())[0]
    assert "is not in SHA256SUMS" in problems("added", lambda p: (p / "x").write_text("x"))[0]
    assert "unreadable" in problems("no-sums", lambda p: (p / "SHA256SUMS").unlink())[0]


def test_drill_never_writes_into_a_used_folder(session: Session, tmp_path: Path) -> None:
    bake(session, tmp_path / "baked", "v1")
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "keep.txt").write_text("mine")
    with pytest.raises(FileExistsError, match="is not empty"):
        run_freeze_at_eol_drill(session, tmp_path / "baked", tmp_path / "archive")
    assert (tmp_path / "archive" / "keep.txt").read_text() == "mine"


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get("PLIA_INTEGRATION_DATABASE_URL"),
    reason="PLIA_INTEGRATION_DATABASE_URL is not set",
)
def test_drill_passes_on_postgresql(tmp_path: Path) -> None:
    server_url = os.environ["PLIA_INTEGRATION_DATABASE_URL"]
    name = f"plia_drill_{uuid.uuid4().hex}"
    url = make_url(server_url).set(database=name).render_as_string(hide_password=False)
    server = create_db_engine(server_url, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_db_engine(url)
    try:
        config = Config(REPOSITORY / "engine" / "alembic.ini")
        config.attributes["database_url"] = url
        command.upgrade(config, "head")
        with Session(engine) as session:
            seed_and_publish(session)
            bake(session, tmp_path / "baked", "v1")
            result = run_freeze_at_eol_drill(session, tmp_path / "baked", tmp_path / "archive")
    finally:
        engine.dispose()
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        server.dispose()
    assert result["passed"] is True, result
    assert verify_exit_archive(tmp_path / "archive")["ok"] is True


# --- WQX crosswalk -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "preset", "results", "sites", "ready"),
    [
        ("platte-lake-samples-1990-2026.csv", "plia", 2619, 1, True),
        # Mapped in full, but nobody has registered the Leelanau stations yet.
        ("leelanau-conservancy-samples-1990-present.csv", "lcw", 5530, 7, False),
    ],
)
def test_district_files_in_the_repository_map_completely(
    filename: str, preset: str, results: int, sites: int, ready: bool
) -> None:
    source = REPOSITORY / "data" / "source" / filename
    mapped = crosswalk_to_wqx(source, preset)
    with source.open(encoding="utf-8", newline="") as handle:
        original = list(csv.DictReader(handle))
    assert mapped.report["errors"] == []
    assert len(original) == len(mapped.rows) == mapped.report["results_mapped"] == results
    # Row by row, so that offsetting mistakes cannot hide in a total.
    assert [(r["ActivityStartDate"], float(r["ResultMeasureValue"])) for r in mapped.rows] == [
        (r["SampleDate"], float(r["Value"])) for r in original
    ]
    units = {
        (row["Parameter"], out["CharacteristicName"], out["ResultMeasure/MeasureUnitCode"])
        for row, out in zip(original, mapped.rows, strict=True)
    }
    assert units == {
        ("Chlorophyll-a", "Chlorophyll a", "ug/L"),
        ("Nitrate", "Nitrate", "ug/L"),
        ("Secchi Depth", "Depth, Secchi disk depth", "ft"),
        ("Total Phosphorus", "Phosphorus", "ug/L"),
    }
    assert len(mapped.report["sites"]) == sites
    assert mapped.report["ready"] is ready


def test_wide_table_with_units_in_the_header() -> None:
    source = (
        "Summer survey,,,\n"
        "Lake Name,Date,Total Phosphorus (µg/L),Secchi Depth (m),Weather\n"
        "Long Lake,7/4/2026,<5,4.2,Sunny\n"
        "Long Lake,7/18/2026,6.1,,Rain\n"
    )
    mapped = crosswalk_to_wqx(source.encode(), "micorps_clmp", filename="clmp.csv")
    preview = list(csv.DictReader(io.StringIO(mapped.csv_text())))
    assert [
        (
            row["CharacteristicName"],
            row["ResultSampleFractionText"],
            row["ResultMeasureValue"],
            row["ResultMeasure/MeasureUnitCode"],
            row["ResultDetectionConditionText"],
        )
        for row in preview
    ] == [
        # A non-detect has no value, so nobody can mistake its limit for a measurement.
        ("Phosphorus", "Total", "", "", "Below Detection Limit"),
        ("Depth, Secchi disk depth", "", "4.2", "m", ""),
        ("Phosphorus", "Total", "6.1", "ug/L", ""),
    ]
    assert mapped.report["columns_ignored"] == ["Weather"]
    assert mapped.report["provisional_preset"] is True
    assert mapped.report["ready"] is False
    assert len(mapped.csv_text(limit=1).splitlines()) == 2


def test_every_unmappable_row_says_why() -> None:
    source = (
        "Station,Sample Date,Analyte,Result,Units\n"
        "Site A,2026-07-04,TP,8.1,ug/L\n"
        "Site A,2026-07-04,Chloride,8.1,mg/L\n"
        "Site A,2026-07-04,TP,8.1,furlongs\n"
        "Site A,2026-07-04,TP,8.1,\n"
        "Site A,2026-07-04,TP,lots,ug/L\n"
        "Site A,31/12/2025,TP,8.1,ug/L\n"
        "Site A,2199-01-01,TP,8.1,ug/L\n"
        ",2026-07-04,TP,8.1,ug/L\n"
        "Site-A,2026-07-05,TP,8.1,ug/L\n"
    )
    mapped = crosswalk_to_wqx(source.encode(), "generic_csv", filename="g.csv", organization="GLA")
    assert [(e["row"], e["reason"]) for e in mapped.report["errors"]] == [
        (3, "unknown parameter 'Chloride'"),
        (4, "unknown unit 'furlongs'"),
        (5, "Phosphorus has no unit"),
        (6, "Phosphorus is the text 'lots'"),
        (7, "unreadable date '31/12/2025'"),
        (8, "the date 2199-01-01 is in the future"),
        (9, "no site"),
        (None, "two site names both become GLA-SITE-A"),
    ]
    assert mapped.report["results_mapped"] == 2
    assert mapped.report["results_rejected"] == 7
    assert mapped.report["ready"] is False


def test_missing_columns_are_reported_and_can_be_named() -> None:
    source = b"Where,When,TP (ug/L)\nSite A,2026-07-04,8.1\n"
    report = crosswalk_to_wqx(source, "generic_csv", filename="g.csv").report
    assert report["columns_missing"] == ["site", "date", "organization"]
    assert report["columns_ignored"] == ["Where", "When"]
    mapped = crosswalk_to_wqx(
        source,
        "generic_csv",
        filename="g.csv",
        organization="GLA",
        columns={"site": "Where", "date": "When"},
    )
    assert mapped.report["columns_missing"] == []
    assert mapped.rows == [
        {
            "OrganizationIdentifier": "GLA",
            "MonitoringLocationIdentifier": "GLA-SITE-A",
            "ActivityStartDate": "2026-07-04",
            "CharacteristicName": "Phosphorus",
            "ResultSampleFractionText": "Total",
            "ResultMeasureValue": "8.1",
            "ResultMeasure/MeasureUnitCode": "ug/L",
            "ResultDetectionConditionText": "",
        }
    ]


def test_detection_condition_column_wins_over_the_number() -> None:
    source = (
        "Site,Date,Parameter,Value,Unit,Detection Condition\n"
        "Platte Lake,2026-07-04,TP,5,ug/L,Not Detected\n"
        "Platte Lake,2026-07-05,TP,5,ug/L,\n"
        "Platte Lake,2026-07-06,TP,5,ug/L,J\n"
    )
    mapped = crosswalk_to_wqx(source.encode(), "plia", filename="p.csv")
    assert [(r["ResultMeasureValue"], r["ResultDetectionConditionText"]) for r in mapped.rows] == [
        ("", "Not Detected"),
        ("5.0", ""),
    ]
    assert mapped.report["errors"] == [{"row": 4, "reason": "unknown detection condition 'J'"}]


def test_presets_and_misuse() -> None:
    assert list(PRESETS) == ["plia", "lcw", "micorps_clmp", "twc", "generic_csv"]
    # Only sources backed by a real file may be loaded without confirming the mapping.
    assert [name for name, p in PRESETS.items() if p.provisional] == ["micorps_clmp", "twc"]
    with pytest.raises(ValueError, match="Unknown preset"):
        crosswalk_to_wqx(b"x", "glwatch", filename="x.csv")
    with pytest.raises(ValueError, match="Unknown fields"):
        crosswalk_to_wqx(b"x", "plia", filename="x.csv", columns={"color": "x"})
