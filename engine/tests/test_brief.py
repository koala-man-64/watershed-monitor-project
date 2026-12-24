"""Release facts, the brief written from them, and the citation verifier.

The verifier is tested mostly by breaking briefs: a check that has never rejected anything proves
nothing. Expected facts are worked out by hand from the synthetic samples below, or, for the real
workbook, from figures the workbook computed itself.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from plia_engine.brief import (
    brief_json_schema,
    build_release_facts,
    finish_brief,
    generate_release_brief,
    verify_brief_citations,
)
from plia_engine.contracts import (
    FlowRainRecord,
    LakeChemistryRecord,
    LakeProbeRecord,
    RemediatedDataset,
    StreamChemistryRecord,
    WarningEntry,
    WorkbookExtract,
)
from plia_engine.extract import extract_workbook
from plia_engine.remediate import remediate_workbook

WORKBOOK_NAME = "12-04-26 PRW PLIA Dist 12-10-26 300PM.xlsm"
PASTED = 11.471160190911505


def stream(site: str, day: str, tp: float) -> StreamChemistryRecord:
    return StreamChemistryRecord(
        site=site, sample_date=day, tp_ug_l=tp, raw_value=repr(tp), row_num=40
    )


def lake(day: str, value: float, parameter: str = "vol_wt_tp") -> LakeChemistryRecord:
    return LakeChemistryRecord(sample_date=day, parameter=parameter, value=value, row_num=39)


def flow_days(first: str, *cfs: float) -> list[FlowRainRecord]:
    start = date.fromisoformat(first)
    return [
        FlowRainRecord(record_date=start + timedelta(days=i), usgs_flow_cfs=q, row_num=40 + i)
        for i, q in enumerate(cfs)
    ]


def make_dataset() -> RemediatedDataset:
    """Lake TP falls from 10 to 6 over the year; Stone and Burnt Mill share one pasted result.

    River flow is what the gauge read around the release date: up 6.3%, so not a storm.
    """
    return remediate_workbook(
        WorkbookExtract(
            source_filename=WORKBOOK_NAME,
            source_sha256="0" * 64,
            extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
            flow_rain=flow_days("2026-11-30", 116.0, 115.0, 114.0, 114.0, 122.0),
            lake_chemistry=[
                lake("2025-12-04", 10.0),
                lake("2026-12-04", 6.0),
                lake("2026-08-01", 10.0, "secchi_ft"),
                lake("2026-10-01", 14.0, "secchi_ft"),
                lake("2026-11-04", 12.0, "secchi_ft"),
                lake("2026-12-04", 9.0, "secchi_ft"),
            ],
            lake_probe=[
                LakeProbeRecord(
                    sample_date="2026-12-04", depth_ft=depth, temp_f=temp, do_mg_l=do, row_num=39
                )
                for depth, temp, do in ((0, 44.1, 11.3), (90, 43.9, 11.2))
            ],
            stream_chemistry=[
                stream("Stone", "2026-11-04", 8.0),
                stream("Stone", "2026-12-04", PASTED),
                stream("Burnt Mill", "2026-12-04", PASTED),
                stream("Reynolds", "2026-12-04", 6.5),
                stream("M 665", "2026-12-04", 14.5),
                stream("Haze", "2014-06-01", 500.0),  # before the baseline
                stream("Haze", "2025-06-01", 20.0),
                stream("Haze", "2025-10-01", 8.0),
                stream("Haze", "2025-11-01", 10.0),
                stream("Haze", "2026-12-04", 12.0),
                stream("Vet's", "2026-12-04", 10.0),
                stream("Collison", "2026-01-05", 9.0),
                stream("Collison", "2026-02-04", 9.5),
                stream("Ind Hill", "2023-08-30", 23.45),
            ],
            warnings=[
                WarningEntry(
                    site="Haze", parameter="tp", yellow_threshold=11.0, red_threshold=12.0
                ),
                WarningEntry(
                    site="Collison", parameter="tp", yellow_threshold=24.2, red_threshold=33.3
                ),
                WarningEntry(
                    site="Platte Lake",
                    parameter="secchi_ft",
                    yellow_threshold=11.7,
                    red_threshold=8.0,
                ),
            ],
        )
    )


@pytest.fixture(scope="module")
def facts() -> dict[str, Any]:
    return build_release_facts(make_dataset())


@pytest.fixture
def brief(facts: dict[str, Any]) -> dict[str, Any]:
    return generate_release_brief(facts)


@pytest.fixture(scope="module")
def real_facts() -> dict[str, Any]:
    configured = os.environ.get("PLIA_WORKBOOK_PATH")
    default = Path(__file__).resolve().parents[2] / ".local_ref" / WORKBOOK_NAME
    path = Path(configured) if configured else default
    if not path.is_file():
        pytest.skip(f"{WORKBOOK_NAME} not found; set PLIA_WORKBOOK_PATH to run against it")
    return build_release_facts(remediate_workbook(extract_workbook(path)))


# --- Facts ---------------------------------------------------------------------------------------


def test_rolling_attainment(facts: dict[str, Any]) -> None:
    # 10 - 4k/365 is at or below 8 from day 183 of 365.
    attainment = facts["attainment"]
    assert (attainment["window_start"], attainment["window_end"]) == ("2025-12-05", "2026-12-04")
    assert (attainment["days_attaining"], attainment["window_days"]) == (183, 365)
    assert attainment["pct_days_attaining"] == pytest.approx(50.137, abs=0.001)
    assert (attainment["target_pct"], attainment["meets_target"]) == (95.0, False)
    # Two samples hold the line up at its ends, so there is none to leave out.
    assert (attainment["n_samples_attaining"], attainment["pivotal_sample"]) == (1, None)


def release_facts(**extract: Any) -> dict[str, Any]:
    return build_release_facts(
        remediate_workbook(
            WorkbookExtract(
                source_filename="x",
                source_sha256="0",
                extracted_at=datetime(2026, 12, 10, tzinfo=UTC),
                **extract,
            )
        )
    )


def test_attainment_names_the_sample_it_hangs_on() -> None:
    # Down from 10 to 6 in 182 days and back in 183: at or below 8 on 92 + 91 days. Without the 6
    # the line stays at 10 and never gets there.
    facts = release_facts(
        lake_chemistry=[lake("2025-12-04", 10.0), lake("2026-06-04", 6.0), lake("2026-12-04", 10.0)]
    )
    attainment = facts["attainment"]
    assert (attainment["days_attaining"], attainment["n_samples_attaining"]) == (183, 1)
    assert attainment["pivotal_sample"] == {
        "sample_date": "2026-06-04",
        "value": 6.0,
        "days_attaining_without": 0,
        "pct_days_attaining_without": 0.0,
    }
    brief = generate_release_brief(facts)
    assert (
        "The figure hangs on one sample: 6.0 µg/L on 2026-06-04. Without it, 0 days would be "
        "within the limit (0.0%)."
    ) in brief["sections"][0]["body"]
    assert verify_brief_citations(brief, facts).mismatches == []


def test_attainment_that_no_single_sample_decides_is_stated_plainly() -> None:
    # Every value is within the limit, so leaving any of them out changes nothing.
    days = ("2025-12-04", "2026-03-04", "2026-06-04", "2026-09-04", "2026-12-04")
    facts = release_facts(lake_chemistry=[lake(day, 7.0) for day in days])
    assert facts["attainment"]["pct_days_attaining"] == 100.0
    assert facts["attainment"]["pivotal_sample"] is None
    assert "hangs on" not in generate_release_brief(facts)["sections"][0]["body"]


def test_each_stream_result_says_whether_the_river_was_in_storm(facts: dict[str, Any]) -> None:
    table = facts["warning_table"]
    flow = table["haze_tp"]["river_flow"]
    assert (flow["flow_cfs"], flow["before_cfs"]) == (122.0, 114.75)
    assert flow["change_pct"] == pytest.approx(6.318, abs=0.001)
    assert (flow["storm_rise_pct"], flow["is_storm"]) == (14.0, False)
    assert facts["river"]["flow"] == flow
    # No reading that day, and no river to speak of for the lake.
    assert table["collison_tp"]["river_flow"] is table["secchi"]["river_flow"] is None


def test_the_river_is_shown_on_the_last_day_it_was_sampled() -> None:
    # The lake alone was visited on December 18.
    facts = release_facts(
        lake_chemistry=[lake("2026-12-04", 8.0), lake("2026-12-18", 7.0)],
        stream_chemistry=[
            stream("Stone", "2026-11-04", 8.0),
            stream("Stone", "2026-12-04", 9.0),
            stream("Collison", "2026-12-10", 9.5),  # a tributary, not part of the profile
        ],
        flow_rain=flow_days("2026-11-30", 116.0, 115.0, 114.0, 114.0, 122.0),
    )
    river = facts["river"]
    assert (facts["release_date"], river["sample_date"]) == ("2026-12-18", "2026-12-04")
    assert river["flow"]["flow_cfs"] == 122.0
    assert "Total phosphorus on 2026-12-04" in generate_release_brief(facts)["markdown"]


def test_all_year_and_seasonal_thresholds(facts: dict[str, Any]) -> None:
    haze = facts["warning_table"]["haze_tp"]
    # Since 2016: 20, 8, 10, 12. Mean 12.5, squared deviations 56.25 + 20.25 + 6.25 + 0.25 = 83.
    sd = (83 / 3) ** 0.5
    assert haze["all_year"]["n_values"] == 4
    assert haze["all_year"]["yellow"] == pytest.approx(12.5 + sd)
    assert haze["all_year"]["red"] == pytest.approx(12.5 + 2 * sd)
    # October to December: 8, 10, 12. Mean 10, SD 2.
    quarter = haze["seasonal_quarter"]
    assert (quarter["months"], quarter["yellow"], quarter["red"]) == ([10, 11, 12], 12.0, 14.0)
    assert quarter["status"] == "yellow"  # exactly on the limit counts as reached
    assert quarter["limited_baseline"] is True
    # November to January has only two values, too few for a spread.
    window = haze["seasonal_month_window"]
    assert (window["months"], window["n_values"], window["yellow"]) == ([11, 12, 1], 2, None)
    assert window["status"] == "unknown"


def test_quarantined_result_is_shown_but_kept_out_of_the_baseline(facts: dict[str, Any]) -> None:
    stone = facts["warning_table"]["stone_tp"]
    assert (stone["last_value"], stone["quarantined"]) == (PASTED, True)
    assert stone["all_year"]["n_values"] == 1  # only the 8.0 of November


def test_main_menu_limits_set_the_status(facts: dict[str, Any]) -> None:
    haze = facts["warning_table"]["haze_tp"]
    assert (haze["status"], haze["status_basis"]) == ("red", "main_menu")
    assert haze["all_year"]["status"] == "normal"
    assert facts["exceedances"] == ["haze_tp", "secchi"]


def test_lower_is_worse_for_secchi(facts: dict[str, Any]) -> None:
    secchi = facts["warning_table"]["secchi"]
    assert secchi["status"] == "yellow"  # 9 ft: below 11.7, above 8
    # 10, 14, 12, 9: mean 11.25, squared deviations 14.75.
    sd = (14.75 / 3) ** 0.5
    assert secchi["all_year"]["yellow"] == pytest.approx(11.25 - sd)
    assert secchi["all_year"]["red"] == pytest.approx(11.25 - 2 * sd)


def test_staleness(facts: dict[str, Any]) -> None:
    assert facts["release_date"] == "2026-12-04"
    assert facts["stale"] == ["collison_tp", "ind_hill_tp"]
    collison = facts["warning_table"]["collison_tp"]
    assert (collison["status"], collison["last_date"]) == ("stale", "2026-02-04")
    assert collison["days_since_sample"] == 303
    assert "collison_tp" not in {c["metric"] for c in facts["notable_changes"]}


def test_river_profile_withholds_changes_next_to_a_quarantined_result(
    facts: dict[str, Any],
) -> None:
    river = facts["river"]
    stations = river["stations"]
    assert river["path"] == [s["label"] for s in stations.values()]
    assert river["path"] == [
        "M 665",
        "Reynolds",
        "Burnt Mill",
        "Stone",
        "Vet's",
        "Haze",
        "Pioneer",
        "USGS",
        "Deadstream",
    ]
    assert (stations["dead"]["site"], stations["dead"]["upstream"]) == ("Dead", None)
    assert stations["stone"]["identical_to"] == ["Burnt Mill"]
    assert stations["burnt_mill"]["identical_to"] == ["Stone"]
    changes = {key: s["change_from_upstream"] for key, s in stations.items()}
    assert changes == {
        "m_665": None,
        "reynolds": -8.0,
        "burnt_mill": None,
        "stone": None,
        "vets": None,
        "haze": 2.0,
        "pioneer": None,
        "usgs": None,
        "dead": None,
    }
    assert stations["pioneer"]["sampled"] is False
    assert river["largest_rise_at"] == "haze"


def test_corrections_summary(facts: dict[str, Any]) -> None:
    corrections = facts["corrections"]
    assert corrections["total_defects"] == len(corrections["entries"])
    assert (corrections["quarantined_count"], corrections["quarantined_record_count"]) == (1, 2)
    assert corrections["quarantined"] == [
        {"sample_date": "2026-12-04", "sites": ["Burnt Mill", "Stone"], "tp_ug_l": PASTED}
    ]


def test_facts_are_plain_json_and_deterministic(facts: dict[str, Any]) -> None:
    assert json.loads(json.dumps(facts, allow_nan=False)) == facts
    assert build_release_facts(make_dataset()) == facts


def test_dataset_without_samples_is_refused() -> None:
    empty = WorkbookExtract(
        source_filename="x", source_sha256="0", extracted_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    with pytest.raises(ValueError, match="no dated"):
        build_release_facts(remediate_workbook(empty))


def test_a_release_with_little_data_still_gives_a_grounded_brief() -> None:
    dataset = remediate_workbook(
        WorkbookExtract(
            source_filename="x",
            source_sha256="0",
            extracted_at=datetime(2026, 1, 1, tzinfo=UTC),
            stream_chemistry=[stream("New Creek", "2026-01-01", 5.0)],
        )
    )
    facts = build_release_facts(dataset)
    assert facts["attainment"] is None
    assert list(facts["warning_table"]) == ["new_creek_tp"]
    assert verify_brief_citations(generate_release_brief(facts), facts).passed


# --- Generator -----------------------------------------------------------------------------------


def test_brief_is_grounded_and_deterministic(facts: dict[str, Any], brief: dict[str, Any]) -> None:
    report = verify_brief_citations(brief, facts)
    assert report.mismatches == []
    assert report.passed
    assert report.checked_claims > 100
    assert generate_release_brief(facts) == brief
    assert json.loads(json.dumps(brief)) == brief
    report.raise_for_mismatches()


def test_brief_leads_with_attainment_and_names_what_is_stale(brief: dict[str, Any]) -> None:
    assert brief["headline"] == (
        "Platte Lake was within the 8.0 µg/L phosphorus limit on 50.1% of the 365 days to "
        "2026-12-04; the court target is 95%"
    )
    summary = brief["executive_summary"]
    assert "Haze (12.0 µg/L, red)" in summary
    assert "Collison (last sampled 2026-02-04)" in summary
    assert [s["id"] for s in brief["sections"]] == [
        "attainment",
        "lake",
        "warning_table",
        "river",
        "notable_changes",
        "corrections",
    ]


def test_brief_says_whether_high_results_came_with_a_storm(facts: dict[str, Any]) -> None:
    brief = generate_release_brief(facts)
    assert (
        "River flow on 2026-12-04 was 122 cfs, +6.3% against the days just before. A storm is more "
        "than +14%, so the river was not in storm flow."
    ) in brief["executive_summary"]
    assert "**red**, no storm" in brief["sections"][2]["body"]

    storm = make_dataset()
    storm.extract.flow_rain = flow_days("2026-11-30", 116.0, 115.0, 114.0, 114.0, 140.0)
    stormy = build_release_facts(storm)
    brief = generate_release_brief(stormy)
    assert "+22.0% against the days just before" in brief["executive_summary"]
    assert "so the river was in storm flow." in brief["executive_summary"]
    assert "**red**, storm flow" in brief["sections"][2]["body"]
    assert verify_brief_citations(brief, stormy).mismatches == []

    unknown = make_dataset()
    unknown.extract.flow_rain = []
    brief = generate_release_brief(build_release_facts(unknown))
    assert "storm" not in brief["markdown"]


def test_brief_uses_only_the_facts(facts: dict[str, Any]) -> None:
    changed = copy.deepcopy(facts)
    changed["warning_table"]["haze_tp"]["last_value"] = 77.7
    assert "Haze (77.7 µg/L, red)" in generate_release_brief(changed)["executive_summary"]


def test_model_schema_accepts_a_draft_and_the_markdown_is_assembled(
    facts: dict[str, Any], brief: dict[str, Any]
) -> None:
    schema = brief_json_schema()
    assert "markdown" not in schema["properties"]
    draft = {name: brief[name] for name in schema["properties"]}
    assert finish_brief(draft, facts) == brief


# --- Verifier ------------------------------------------------------------------------------------

FIGURE = re.compile(r"\d{4}-\d{2}-\d{2}|\d[\d,]*(?:\.\d+)?")


def blocks(brief: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    yield brief, "headline"
    yield brief, "executive_summary"
    yield brief, "markdown"
    for section in brief["sections"]:
        yield section, "title"
        yield section, "body"


def corrupt(figure: str) -> str:
    """Change the last digit, as a misreading would."""
    return figure[:-1] + str((int(figure[-1]) + 1) % 10)


def test_every_single_corrupted_figure_is_caught(
    facts: dict[str, Any], brief: dict[str, Any]
) -> None:
    corrupted = 0
    for holder, field in blocks(brief):
        original = holder[field]
        for match in FIGURE.finditer(original):
            start, end = match.span()
            holder[field] = original[:start] + corrupt(match.group()) + original[end:]
            report = verify_brief_citations(brief, facts)
            assert not report.passed, f"{field}: {original[max(0, start - 30) : end + 10]!r}"
            corrupted += 1
        holder[field] = original
    assert corrupted > 200
    assert verify_brief_citations(brief, facts).passed


def test_brief_from_an_older_release_is_caught(
    facts: dict[str, Any], brief: dict[str, Any]
) -> None:
    newer = copy.deepcopy(facts)
    newer["warning_table"]["haze_tp"]["last_value"] = 13.0
    kinds = {m.kind for m in verify_brief_citations(brief, newer).mismatches}
    assert kinds == {"wrong_value"}


def check(facts: dict[str, Any], text: str, *citations: tuple[str, str]) -> Any:
    """Verify a one-section brief written by hand, as a language model might supply it."""
    release = "release_date"
    day = facts[release]
    brief = finish_brief(
        {
            "headline": f"Results through {day}",
            "executive_summary": f"Samples through {day}.",
            "citations": {
                "headline": [{"claim": day, "path": release}],
                "executive_summary": [{"claim": day, "path": release}],
            },
            "sections": [
                {
                    "id": "s",
                    "title": "Results",
                    "body": text,
                    "citations": [{"claim": c, "path": p} for c, p in citations],
                }
            ],
        },
        facts,
    )
    report = verify_brief_citations(brief, facts)
    return [m.kind for m in report.mismatches if m.block == "sections.s"]


HAZE, COLLISON = "warning_table.haze_tp", "warning_table.collison_tp"


def test_rounding_to_the_written_precision(facts: dict[str, Any]) -> None:
    path = "warning_table.stone_tp.last_value"  # 11.471160190911505
    for written in ("11", "11.5", "11.47", "11.4712", "+11.5"):
        assert check(facts, f"Stone read {written}.", (written, path)) == [], written
    for written in ("12", "11.4", "11.48", "-11.5", "1147"):
        assert check(facts, f"Stone read {written}.", (written, path)) == ["wrong_value"], written


def test_known_past_failures_are_rejected(facts: dict[str, Any]) -> None:
    # A null date read as the epoch, and an unmonitored site read as zero.
    epoch = "Ind Hill was last sampled 1970-01-01."
    assert check(facts, epoch) == ["uncited"]
    assert check(facts, epoch, ("1970-01-01", "warning_table.ind_hill_tp.last_date")) == [
        "wrong_value"
    ]
    zero = "Collison read 0.00."
    assert check(facts, zero) == ["uncited"]
    assert check(facts, zero, ("0.00", f"{COLLISON}.last_value")) == ["wrong_value"]
    # Another site's genuine zero does not excuse it.
    assert facts["warning_table"]["haze_tp"]["days_since_sample"] == 0
    assert check(facts, zero, ("0.00", f"{HAZE}.days_since_sample")) == ["wrong_subject"]


def test_figures_cannot_be_swapped(facts: dict[str, Any]) -> None:
    text = "Haze read 12.0 and Collison read 9.5."
    haze, collison = ("12.0", f"{HAZE}.last_value"), ("9.5", f"{COLLISON}.last_value")
    assert check(facts, text, haze, collison) == []
    swapped = "Haze read 9.5 and Collison read 12.0."
    assert check(facts, swapped, collison, haze) == ["wrong_subject", "wrong_subject"]
    # Within one site: the reading and its yellow limit trade places.
    limit = ("11.0", f"{HAZE}.main_menu.yellow")
    assert check(facts, "Haze read 12.0, yellow limit 11.0.", haze, limit) == []
    assert check(facts, "Haze read 11.0, yellow limit 12.0.", haze, limit) == ["uncited"]


def test_citations_must_point_at_one_known_value(facts: dict[str, Any]) -> None:
    for path in ("warning_table.nowhere.last_value", HAZE, f"{HAZE}.previous_value.x", ""):
        assert check(facts, "Haze read 12.0.", ("12.0", path)) == ["unknown_path"], path
    null = "river.stations.pioneer.tp_ug_l"
    assert check(facts, "Pioneer read 0.", ("0", null)) == ["unknown_path"]


def test_dates_and_numbers_in_other_forms_do_not_slip_through(facts: dict[str, Any]) -> None:
    release = ("2026-12-04", "release_date")
    assert check(facts, "Sampled 2026-12-04.", release) == []
    change = ("-8.0", "river.stations.reynolds.change_from_upstream")
    assert check(facts, "Reynolds changed by \u22128.0.", change) == []  # typographic minus
    assert check(facts, "Sampled December 4, 2026.", release) == ["uncited", "uncited"]
    assert check(facts, "Twelve sites were sampled.") == ["number_word"]
    assert check(facts, "Haze tripled to 1.2e1.", ("12.0", f"{HAZE}.last_value")) == [
        "uncited",
        "uncited",
    ]


def test_digits_in_site_names_and_quotes_are_not_figures(facts: dict[str, Any]) -> None:
    assert check(facts, "M 665 was sampled.") == []
    assert check(facts, "Route 665 was closed.") == ["uncited"]
    quoted = copy.deepcopy(facts)
    title = "DO formatted as January 1900 dates"
    quoted["corrections"]["entries"] = {"def_01": {"title": title}}
    path = "corrections.entries.def_01.title"
    assert check(quoted, f"Fixed: {title}.", (title, path)) == []
    assert check(quoted, "Fixed: dates from January 1900.", (title, path)) == ["uncited"]


def test_text_added_only_to_the_markdown_is_checked(
    facts: dict[str, Any], brief: dict[str, Any]
) -> None:
    brief["markdown"] += "\nCarter reached 99.9.\n"
    (mismatch,) = verify_brief_citations(brief, facts).mismatches
    assert (mismatch.block, mismatch.kind, mismatch.claim) == ("markdown", "uncited", "99.9")


def test_missing_parts_fail(facts: dict[str, Any], brief: dict[str, Any]) -> None:
    brief["headline"] = " "
    brief["sections"][0]["body"] = ""
    report = verify_brief_citations(brief, facts)
    missing = [m.block for m in report.mismatches if m.kind == "missing_block"]
    assert missing == ["headline", "sections.attainment"]
    assert not verify_brief_citations({}, facts).passed
    with pytest.raises(ValueError, match="not grounded in the release facts"):
        report.raise_for_mismatches()


# --- Real workbook -------------------------------------------------------------------------------


def test_real_facts(real_facts: dict[str, Any]) -> None:
    facts = real_facts
    assert facts["release_date"] == "2026-12-04"
    attainment = facts["attainment"]
    assert (attainment["days_attaining"], attainment["window_days"]) == (118, 365)
    # 113 of those days are drawn through one winter sample.
    pivotal = attainment["pivotal_sample"]
    assert (attainment["n_samples"], pivotal["sample_date"]) == (15, "2026-02-04")
    assert pivotal["value"] == pytest.approx(6.58, abs=0.005)
    assert pivotal["days_attaining_without"] == 5
    assert pivotal["pct_days_attaining_without"] == pytest.approx(1.37, abs=0.005)
    assert facts["river"]["flow"] is None  # the workbook's flow stops in 2025
    lake = {key: reading["value"] for key, reading in facts["latest_lake"].items()}
    assert lake == {
        "lake_tp": pytest.approx(8.2945, abs=5e-5),
        "secchi": 20.0,
        "surface_temp": 44.1,
        "bottom_temp": 43.9,
        "bottom_oxygen": 11.21,
    }
    table = facts["warning_table"]
    assert len(table) == 18
    assert sum(row["main_menu"] is not None for row in table.values()) == 13
    assert {"m_665_tp", "reynolds_tp", "burnt_mill_tp"} <= table.keys()
    assert facts["exceedances"] == ["haze_tp", "carter_tp"]
    assert facts["stale"] == ["collison_tp", "ind_hill_tp", "bilxer_creek_tp"]
    assert table["bilxer_creek_tp"]["last_date"] == "2026-04-15"
    assert (table["collison_tp"]["last_value"], table["collison_tp"]["last_date"]) == (
        9.5,
        "2026-02-04",
    )


def test_real_thresholds_agree_with_main_menu(real_facts: dict[str, Any]) -> None:
    """Haze's sheet ranges start with its first 2016 sample, so both routes must give one answer."""
    haze = real_facts["warning_table"]["haze_tp"]
    for limit in ("yellow", "red"):
        assert haze["all_year"][limit] == pytest.approx(haze["main_menu"][limit], rel=1e-9)


def test_real_duplicate_is_flagged_in_the_river_profile(real_facts: dict[str, Any]) -> None:
    stations = real_facts["river"]["stations"]
    assert all(s["sampled"] for s in stations.values())
    assert [key for key, s in stations.items() if s["quarantined"]] == ["burnt_mill", "stone"]
    assert stations["stone"]["tp_ug_l"] == stations["burnt_mill"]["tp_ug_l"] == PASTED
    corrections = real_facts["corrections"]
    assert (corrections["total_defects"], corrections["quarantined_count"]) == (14, 5)


def test_real_brief_is_grounded_and_every_corruption_is_caught(real_facts: dict[str, Any]) -> None:
    brief = generate_release_brief(real_facts)
    report = verify_brief_citations(brief, real_facts)
    assert report.mismatches == []
    assert report.checked_claims > 400
    corrupted = 0
    for holder, field in blocks(brief):
        if field == "markdown":
            continue  # the same text again; covered on the synthetic brief
        original = holder[field]
        for match in FIGURE.finditer(original):
            start, end = match.span()
            holder[field] = original[:start] + corrupt(match.group()) + original[end:]
            assert not verify_brief_citations(brief, real_facts).passed, original[start - 30 : end]
            corrupted += 1
        holder[field] = original
    assert corrupted > 200
