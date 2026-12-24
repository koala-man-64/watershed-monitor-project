"""Write the committee's release brief from ``release_facts.json``, and from nothing else.

The text is assembled from templates. Every figure goes through ``_Text.cite``, which reads it from
the facts by path and records the citation, so a figure cannot appear without one.

``BriefDraft`` is also the output schema to give a language model that is to write the prose
instead: pass its answer through ``finish_brief`` and then the same verifier.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

UNITS = {"ug/L": "µg/L", "F": "°F"}
DECIMALS = {"mg/L": 2}
NO_VALUE = "–"

#: The brief warns that attainment hangs on one sample when leaving it out moves the figure this far.
PIVOTAL_PCT_POINTS = 5.0


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Citation(_Strict):
    claim: str = Field(description="The figure, ISO date or quoted string exactly as written")
    path: str = Field(
        description="Dotted path of its value in release_facts.json, e.g. warning_table.haze_tp.last_value"
    )


class BriefSection(_Strict):
    id: str
    title: str
    body: str = Field(description="Markdown. Name a site or metric by its label before its figures")
    citations: list[Citation] = Field(
        description="One entry per figure or date in title and body, in reading order"
    )


class LeadCitations(_Strict):
    headline: list[Citation]
    executive_summary: list[Citation]


class BriefDraft(_Strict):
    """What a writer, human or model, has to supply. Dates are ISO; numbers are never spelled out."""

    headline: str
    executive_summary: str
    citations: LeadCitations
    sections: list[BriefSection]


class ReleaseBrief(BriefDraft):
    schema_version: str = "1.0.0"
    dataset_version: str
    markdown: str


def brief_json_schema() -> dict[str, Any]:
    """JSON Schema of ``BriefDraft`` for structured output from a language model."""
    return BriefDraft.model_json_schema()


def generate_release_brief(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The release brief as plain JSON types. The same facts always give the same brief."""
    headline, summary = _headline(facts), _executive_summary(facts)
    draft = BriefDraft(
        headline=headline.text,
        executive_summary=summary.text,
        citations=LeadCitations(headline=headline.citations, executive_summary=summary.citations),
        sections=[
            section
            for section in (
                _attainment_section(facts),
                _lake_section(facts),
                _warning_section(facts),
                _river_section(facts),
                _changes_section(facts),
                _corrections_section(facts),
            )
            if section
        ],
    )
    return finish_brief(draft, facts)


def finish_brief(draft: BriefDraft | Mapping[str, Any], facts: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a draft and assemble its markdown."""
    draft = BriefDraft.model_validate(draft)
    parts = [f"# {draft.headline}", draft.executive_summary]
    parts += [f"## {section.title}\n\n{section.body}" for section in draft.sections]
    brief = ReleaseBrief(
        **draft.model_dump(),
        dataset_version=facts["dataset_version"],
        markdown="\n\n".join(parts) + "\n",
    )
    return brief.model_dump(mode="json")


# --- Text with citations -----------------------------------------------------------------------


class _Text:
    """Text that collects a citation for each figure put into it. Build it in reading order."""

    def __init__(self, facts: Mapping[str, Any]) -> None:
        self.facts = facts
        self.text = ""
        self.citations: list[Citation] = []

    def add(self, text: str) -> None:
        self.text += text

    def get(self, path: str) -> Any:
        node: Any = self.facts
        for part in path.split("."):
            node = node[int(part)] if isinstance(node, list) else node[part]
        return node

    def cite(self, path: str, decimals: int = 0, *, signed: bool = False) -> str:
        """The value at ``path``, written out and cited; a dash when there is none."""
        value = self.get(path)
        if value is None:
            return NO_VALUE
        if isinstance(value, str):
            claim = value
        else:
            claim = f"{value:{'+' if signed else ''},.{decimals}f}"
        self.citations.append(Citation(claim=claim, path=path))
        return claim

    def reading(self, row_path: str, field: str = "last_value", *, signed: bool = False) -> str:
        """A measurement of a warning table row, at the precision of its unit."""
        unit = self.get(f"{row_path}.unit")
        return self.cite(f"{row_path}.{field}", DECIMALS.get(unit, 1), signed=signed)

    def section(self, section_id: str, title: str) -> BriefSection:
        return BriefSection(
            id=section_id, title=title, body=self.text.strip(), citations=self.citations
        )


def _unit(unit: str) -> str:
    return UNITS.get(unit, unit)


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _row(cells: list[str]) -> str:
    return f"| {' | '.join(cells)} |\n"


def _table_head(*headings: str) -> str:
    return _row(list(headings)) + _row(["---"] * len(headings))


# --- Lead --------------------------------------------------------------------------------------


def _headline(facts: Mapping[str, Any]) -> _Text:
    t = _Text(facts)
    if facts["attainment"] is None:
        t.add(f"Platte River results through {t.cite('release_date')}")
        return t
    t.add(
        f"Platte Lake was within the {t.cite('attainment.limit_ug_l', 1)} µg/L phosphorus limit on "
        f"{t.cite('attainment.pct_days_attaining', 1)}% of the "
        f"{t.cite('attainment.window_days')} days to {t.cite('attainment.window_end')}; "
        f"the court target is {t.cite('attainment.target_pct')}%"
    )
    return t


def _executive_summary(facts: Mapping[str, Any]) -> _Text:
    t = _Text(facts)
    t.add(f"This release covers samples through {t.cite('release_date')}. ")
    if facts["attainment"] is not None:
        verdict = "met" if facts["attainment"]["meets_target"] else "not met"
        t.add(
            f"The Consent Judgment target is {verdict}: lake phosphorus was within the limit on "
            f"{t.cite('attainment.days_attaining')} of {t.cite('attainment.window_days')} days. "
        )
    if facts["exceedances"]:
        items = []
        for key in facts["exceedances"]:
            path = f"warning_table.{key}"
            row = facts["warning_table"][key]
            items.append(
                f"{row['label']} ({t.reading(path)} {_unit(row['unit'])}, {row['status']})"
            )
        t.add(f"At a warning level: {_join(items)}. ")
        _add_river_flow(t, facts)
    else:
        t.add("No current result is at a warning level. ")
    if facts["stale"]:
        items = [
            f"{facts['warning_table'][key]['label']} "
            f"(last sampled {t.cite(f'warning_table.{key}.last_date')})"
            for key in facts["stale"]
        ]
        t.add(f"Out of date: {_join(items)}. ")
    t.add(f"The correction log lists {t.cite('corrections.total_defects')} workbook defects")
    if facts["corrections"]["quarantined_count"]:
        t.add(
            f"; {t.cite('corrections.quarantined_count')} sets of identical results wait for review "
            "against the lab sheets"
        )
    t.add(".")
    return t


def _add_river_flow(t: _Text, facts: Mapping[str, Any]) -> None:
    """Whether the high stream results of the release date were taken in storm flow."""
    river = facts["river"]
    if river["flow"] is None or not any(
        row["site"] and row["last_date"] == river["sample_date"]
        for row in (facts["warning_table"][key] for key in facts["exceedances"])
    ):
        return
    verdict = "was" if river["flow"]["is_storm"] else "was not"
    t.add(
        f"River flow on {t.cite('river.sample_date')} was {t.cite('river.flow.flow_cfs')} cfs, "
        f"{t.cite('river.flow.change_pct', 1, signed=True)}% against the days just before. A storm "
        f"is more than {t.cite('river.flow.storm_rise_pct', signed=True)}%, so the river {verdict} "
        "in storm flow. "
    )


# --- Sections ----------------------------------------------------------------------------------


def _attainment_section(facts: Mapping[str, Any]) -> BriefSection | None:
    if facts["attainment"] is None:
        return None
    t = _Text(facts)
    t.add(
        f"From {t.cite('attainment.window_start')} to {t.cite('attainment.window_end')}, "
        f"volume-weighted lake phosphorus was at or below {t.cite('attainment.limit_ug_l', 1)} µg/L "
        f"on {t.cite('attainment.days_attaining')} of {t.cite('attainment.window_days')} days "
        f"({t.cite('attainment.pct_days_attaining', 1)}%) and above it on "
        f"{t.cite('attainment.days_exceeding')}. "
    )
    if facts["attainment"]["meets_target"]:
        t.add(f"That meets the {t.cite('attainment.target_pct')}% court target.")
    else:
        t.add(
            f"That is {t.cite('attainment.shortfall_pct_points', 1)} percentage points short of the "
            f"{t.cite('attainment.target_pct')}% court target."
        )
    pivotal = facts["attainment"]["pivotal_sample"]
    if pivotal and PIVOTAL_PCT_POINTS <= abs(
        pivotal["pct_days_attaining_without"] - facts["attainment"]["pct_days_attaining"]
    ):
        path = "attainment.pivotal_sample"
        t.add(
            f"\n\nThe figure hangs on one sample: {t.cite(f'{path}.value', 1)} µg/L on "
            f"{t.cite(f'{path}.sample_date')}. Without it, "
            f"{t.cite(f'{path}.days_attaining_without')} days would be within the limit "
            f"({t.cite(f'{path}.pct_days_attaining_without', 1)}%)."
        )
    t.add(
        f"\n\nThe {t.cite('attainment.n_samples')} samples in this period are joined by straight "
        "lines to estimate the days between them, the method behind % Attain in Annual Averages. "
        "That sheet reports calendar years and carries the last result forward to year end, so its "
        "figure for the current year differs."
    )
    return t.section("attainment", "Consent Judgment attainment")


def _lake_section(facts: Mapping[str, Any]) -> BriefSection | None:
    if not facts["latest_lake"]:
        return None
    t = _Text(facts)
    t.add(_table_head("Reading", "Latest", "Sampled"))
    for key, reading in facts["latest_lake"].items():
        path = f"latest_lake.{key}"
        value = t.reading(path, "value")
        t.add(
            _row(
                [
                    reading["label"],
                    f"{value} {_unit(reading['unit'])}",
                    t.cite(f"{path}.sample_date"),
                ]
            )
        )
    return t.section("lake", "Platte Lake, latest readings")


def _warning_section(facts: Mapping[str, Any]) -> BriefSection:
    t = _Text(facts)
    t.add(
        "Limits are shown as yellow / red. Main Menu limits set the status where they exist; the "
        "upper watershed sites, which the Main Menu leaves out, use their all-year limits. "
        "All-year and seasonal limits lie one standard deviation (yellow) and a further one (red) "
        "above the mean, or below it for Secchi depth and Bottom oxygen, where lower is worse.\n\n"
    )
    t.add(
        _table_head("Metric", "Latest", "Sampled", "Status", "Main Menu", "All year", "This season")
    )
    for key in facts["warning_order"]:
        path, row = f"warning_table.{key}", facts["warning_table"][key]
        cells = [row["label"], f"{t.reading(path)} {_unit(row['unit'])}"]
        cells.append(t.cite(f"{path}.last_date"))
        cells.append(_status_text(t, path, row))
        for basis in ("main_menu", "all_year", "seasonal_quarter"):
            if row[basis] is None:
                cells.append(NO_VALUE)
                continue
            yellow = t.reading(path, f"{basis}.yellow")
            red = t.reading(path, f"{basis}.red")
            cells.append(f"{yellow} / {red}")
        t.add(_row(cells))
    if facts["seasonal_only_exceedances"]:
        t.add("\nWithin the status limits but high for the season: ")
        items = []
        for key in facts["seasonal_only_exceedances"]:
            path, row = f"warning_table.{key}", facts["warning_table"][key]
            note = f"{row['seasonal_quarter']['status']} level {t.reading(path, 'seasonal_quarter.yellow')}"
            if row["seasonal_quarter"]["limited_baseline"]:
                note += f", from only {t.cite(f'{path}.seasonal_quarter.n_values')} samples"
            if row["quarantined"]:
                note += ", result under review"
            items.append(f"{row['label']} ({note})")
        t.add(f"{_join(items)}.\n")
    return t.section("warning_table", "Warning table")


def _status_text(t: _Text, path: str, row: Mapping[str, Any]) -> str:
    status = row["status"]
    if row["is_stale"]:
        status = f"**stale**, {t.cite(f'{path}.days_since_sample')} days"
    elif status in ("yellow", "red"):
        status = f"**{status}**"
        if row["river_flow"]:
            status += ", storm flow" if row["river_flow"]["is_storm"] else ", no storm"
    return f"{status}, under review" if row["quarantined"] else status


def _river_section(facts: Mapping[str, Any]) -> BriefSection:
    t = _Text(facts)
    river = facts["river"]
    t.add(
        f"Total phosphorus on {t.cite('river.sample_date')}, upstream to downstream, then the "
        "North Branch.\n\n"
    )
    t.add(_table_head("Station", "TP (µg/L)", "Change from upstream", "Note"))
    for key, station in river["stations"].items():
        path = f"river.stations.{key}"
        value = t.cite(f"{path}.tp_ug_l", 1)
        change = t.cite(f"{path}.change_from_upstream", 1, signed=True)
        note = "" if station["on_main_river"] else "North Branch, a separate inflow to the lake"
        if not station["sampled"]:
            note = "not sampled"
        if station["quarantined"]:
            note = f"identical to {_join(station['identical_to'])}, under review"
        t.add(_row([station["label"], value, change, note]))
    if river["largest_rise_at"]:
        path = f"river.stations.{river['largest_rise_at']}"
        station = river["stations"][river["largest_rise_at"]]
        t.add(
            f"\nThe largest rise is between {station['upstream']} and {station['label']}: "
            f"{t.cite(f'{path}.change_from_upstream', 1, signed=True)} µg/L.\n"
        )
    if any(station["quarantined"] for station in river["stations"].values()):
        t.add(
            "\nNo change is given next to a result under review, because it may belong to the other "
            "station.\n"
        )
    return t.section("river", "River profile")


def _changes_section(facts: Mapping[str, Any]) -> BriefSection | None:
    if not facts["notable_changes"]:
        return None
    t = _Text(facts)
    t.add(
        "Largest moves since the previous sample, ranked by how unusual they are for each metric.\n\n"
    )
    t.add(_table_head("Metric", "Previous", "Latest", "Change"))
    for index, change in enumerate(facts["notable_changes"]):
        path = f"notable_changes.{index}"
        unit = facts["warning_table"][change["metric"]]["unit"]
        decimals = DECIMALS.get(unit, 1)
        previous = (
            f"{t.cite(f'{path}.previous_value', decimals)} on {t.cite(f'{path}.previous_date')}"
        )
        latest = f"{t.cite(f'{path}.last_value', decimals)} on {t.cite(f'{path}.last_date')}"
        moved = f"{t.cite(f'{path}.change', decimals, signed=True)} {_unit(unit)}"
        t.add(_row([change["label"], previous, latest, moved]))
    return t.section("notable_changes", "Notable changes")


def _corrections_section(facts: Mapping[str, Any]) -> BriefSection:
    t = _Text(facts)
    corrections = facts["corrections"]
    t.add(
        f"{t.cite('corrections.total_defects')} defects in the source workbook were corrected or "
        f"flagged, touching {t.cite('corrections.total_affected_records')} cells and records.\n\n"
    )
    if corrections["entries"]:
        t.add(_table_head("Defect", "Action", "Count"))
        for key in corrections["entries"]:
            path = f"corrections.entries.{key}"
            action = corrections["entries"][key]["action"]
            t.add(_row([t.cite(f"{path}.title"), action, t.cite(f"{path}.affected_count")]))
    if corrections["quarantined"]:
        t.add(
            f"\n{t.cite('corrections.quarantined_record_count')} results in "
            f"{t.cite('corrections.quarantined_count')} sets are identical at different sites on the "
            "same day. They are kept and marked until the lab sheets show which site each belongs "
            "to:\n\n"
        )
        for index, group in enumerate(corrections["quarantined"]):
            path = f"corrections.quarantined.{index}"
            day = t.cite(f"{path}.sample_date")
            t.add(f"- {day}: {_join(group['sites'])}, {t.cite(f'{path}.tp_ug_l', 2)} µg/L\n")
    return t.section("corrections", "Data corrections")
