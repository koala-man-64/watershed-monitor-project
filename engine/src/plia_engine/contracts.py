"""Shared Pydantic v2 data contracts across extraction, remediation, WQX 3.0 DB, and static bake."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SheetSummary(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    index: int
    max_row: int
    max_col: int
    non_empty_cells: int
    formula_cells: int = 0
    error_cells: dict[str, int] = Field(default_factory=dict)
    chart_count: int = 0
    control_count: int = 0
    notes: list[str] = Field(default_factory=list)


class ChartSpec(BaseModel):
    model_config = ConfigDict(extra="allow")

    sheet: str
    chart_index: int
    chart_type: str
    title: str | None = None
    series_count: int = 0
    series_formulas: list[str] = Field(default_factory=list)


class WarningEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    parameter: str
    last_value: float | None = None
    last_date: date | None = None
    yellow_threshold: float | None = None
    red_threshold: float | None = None
    status: Literal["normal", "yellow", "red", "stale", "unknown"] = "unknown"
    source_ref: str = ""


class LakeChemistryRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    sample_date: date
    parameter: Literal[
        "vol_wt_tp",
        "sur_tp",
        "mid_tp",
        "bot_tp",
        "secchi_ft",
        "no3",
        "chl",
        "tdp",
    ]
    depth_label: str | None = None
    value: float | None = None
    raw_value: str | None = None
    row_num: int
    source_ref: str = ""
    flags: list[str] = Field(default_factory=list)


class LakeProbeRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    sample_date: date
    depth_ft: float
    temp_f: float | None = None
    do_mg_l: float | None = None
    orp_mv: float | None = None
    cond_us_cm: float | None = None
    ph: float | None = None
    row_num: int
    source_ref: str = ""
    flags: list[str] = Field(default_factory=list)


class StreamChemistryRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    sample_date: date | None = None
    raw_date: str | None = None
    tp_ug_l: float | None = None
    raw_value: str | None = None
    row_num: int
    source_ref: str = ""
    is_storm: bool = False
    flags: list[str] = Field(default_factory=list)


class StreamProbeRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    sample_date: date | None = None
    do_mg_l: float | None = None
    raw_do: str | None = None
    temp_f: float | None = None
    ph: float | None = None
    cond_us_cm: float | None = None
    row_num: int
    source_ref: str = ""
    flags: list[str] = Field(default_factory=list)


class FlowRainRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    record_date: date
    usgs_flow_cfs: float | None = None
    rain_beulah_in: float | None = None
    rain_frankfort_in: float | None = None
    rain_avg_in: float | None = None
    row_num: int
    source_ref: str = ""


class WetWeatherRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    sample_date: date
    tp_ug_l: float | None = None
    flow_cfs: float | None = None
    row_num: int
    source_ref: str = ""


class TribRegressionRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    site: str
    slope: float | None = None
    intercept: float | None = None
    r_squared: float | None = None
    n_points: int = 0
    x_min_cfs: float | None = None
    x_zero_intercept_cfs: float | None = None
    formula_errors: list[str] = Field(default_factory=list)
    source_ref: str = ""


class AnnualAverageRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    year: int
    lake_tp: float | None = None
    pct_attainment: float | None = None
    sediment_release: float | None = None
    lake_loss_rate: float | None = None
    stream_tp_by_site: dict[str, float | None] = Field(default_factory=dict)
    hatchery_metrics: dict[str, float | None] = Field(default_factory=dict)
    usgs_flow_cfs: float | None = None
    rain_in: float | None = None
    total_load_kg: float | None = None
    subbasin_loads: dict[str, float | None] = Field(default_factory=dict)
    modeled_fill_fields: list[str] = Field(default_factory=list)
    row_num: int
    source_ref: str = ""


class MassBalanceRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    year: int
    metrics: dict[str, float | None] = Field(default_factory=dict)
    source_ref: str = ""


class LakeTpModelRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    year: int
    modeled_tp: float | None = None
    observed_tp: float | None = None
    squared_error: float | None = None
    septic_load: float | None = None
    hatchery_load: float | None = None
    sediment_load: float | None = None
    row_num: int
    source_ref: str = ""


class ReferenceConstants(BaseModel):
    model_config = ConfigDict(extra="allow")

    lake_volume_m3: float = 82_031_567.0
    vol_weights: dict[str, float] = Field(
        default_factory=lambda: {"sur": 0.1261798703129404, "mid": 0.8557316041725397, "bot": 0.018088525514519303}
    )
    sediment_release_rates_mg_m2_day: dict[str, float] = Field(
        default_factory=lambda: {"oxic": 0.411, "anoxic": 1.547}
    )
    defined_names_total: int = 0
    broken_defined_names: list[str] = Field(default_factory=list)
    raw_constants: dict[str, Any] = Field(default_factory=dict)


class WorkbookExtract(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: str = "1.0.0"
    source_filename: str
    source_sha256: str
    extracted_at: datetime
    sheet_summaries: list[SheetSummary] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    warnings: list[WarningEntry] = Field(default_factory=list)
    lake_chemistry: list[LakeChemistryRecord] = Field(default_factory=list)
    lake_probe: list[LakeProbeRecord] = Field(default_factory=list)
    stream_chemistry: list[StreamChemistryRecord] = Field(default_factory=list)
    stream_probe: list[StreamProbeRecord] = Field(default_factory=list)
    flow_rain: list[FlowRainRecord] = Field(default_factory=list)
    wet_weather: list[WetWeatherRecord] = Field(default_factory=list)
    trib_regressions: list[TribRegressionRecord] = Field(default_factory=list)
    annual_averages: list[AnnualAverageRecord] = Field(default_factory=list)
    annual_summary_cells: dict[str, Any] = Field(default_factory=dict)
    moving_average_anomalies: list[dict[str, Any]] = Field(default_factory=list)
    long_term_trend_errors: list[dict[str, Any]] = Field(default_factory=list)
    mass_balance: list[MassBalanceRecord] = Field(default_factory=list)
    lake_tp_model: list[LakeTpModelRecord] = Field(default_factory=list)
    lake_tp_calibration_meta: dict[str, Any] = Field(default_factory=dict)
    reference_constants: ReferenceConstants = Field(default_factory=ReferenceConstants)
    raw_error_cells: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class DefectEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    defect_id: str
    title: str
    sheet: str
    cell_refs: list[str] = Field(default_factory=list)
    severity: Literal["critical", "high", "medium", "low"]
    action: Literal["repaired", "quarantined", "flagged", "nullified", "extended", "stripped"]
    affected_count: int
    raw_sample: str
    remediated_sample: str
    rationale: str
    requires_bcd_review: bool = False


class CorrectionLog(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: str = "1.0.0"
    dataset_version: str
    source_filename: str
    source_sha256: str
    generated_at: datetime
    total_defects: int
    total_affected_records: int
    entries: list[DefectEntry] = Field(default_factory=list)


class RemediatedDataset(BaseModel):
    model_config = ConfigDict(extra="allow")

    extract: WorkbookExtract
    correction_log: CorrectionLog
    quarantined_records: list[dict[str, Any]] = Field(default_factory=list)


class BakedArtifactEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    relative_path: str
    sha256: str
    byte_size: int
    record_count: int | None = None
    content_type: str = "application/json"


class BakedManifest(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: str = "1.0.0"
    dataset_version: str
    generated_at: datetime
    source_sha256: str
    published_result_count: int
    waterbodies: list[dict[str, Any]] = Field(default_factory=list)
    artifacts: list[BakedArtifactEntry] = Field(default_factory=list)
