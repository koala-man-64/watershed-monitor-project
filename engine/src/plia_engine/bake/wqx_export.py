"""EPA WQX 3.0 flat export: one row per public result.

Column names are the ones EPA uses in the WQX 3.0 profiles served by the Water Quality Portal
(https://www.waterqualitydata.us/wqx3/). Values come straight from the store, which already holds
WQX vocabulary.

Three gaps in the PLIA source must be closed before EPA will accept a submission, and are left
blank here rather than guessed: coordinates for every station except the USGS gauge, the sample
fraction and method speciation of nitrate (and speciation of phosphorus), and an EPA-assigned
organization ID to replace the placeholder "PLIA".
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .publication_gate import PublicResult

WQX3_COLUMNS: dict[str, Callable[[PublicResult], Any]] = {
    "Org_Identifier": lambda r: r.org_identifier,
    "Org_FormalName": lambda r: r.org_name,
    "Project_Identifier": lambda r: r.project_identifier,
    "Project_Name": lambda r: r.project_name,
    "Location_Identifier": lambda r: r.location_identifier,
    "Location_Name": lambda r: r.location_name,
    "Location_Type": lambda r: r.location_type,
    "Location_HUCEightDigitCode": lambda r: r.huc_code if len(r.huc_code or "") == 8 else None,
    "Location_Latitude": lambda r: r.latitude,
    "Location_Longitude": lambda r: r.longitude,
    "Activity_ActivityIdentifier": lambda r: r.activity_identifier,
    "Activity_TypeCode": lambda r: r.activity_type,
    "Activity_Media": lambda r: "Water",
    "Activity_StartDate": lambda r: r.date.isoformat(),
    "Activity_StartTime": lambda r: r.start_time.isoformat() if r.start_time else None,
    "Activity_StartTimeZone": lambda r: r.start_time_zone,
    "Activity_ActivityRelativeDepth": lambda r: r.relative_depth,
    "Activity_HydrologicEvent": lambda r: r.hydrologic_event,
    "Result_ResultDetectionCondition": lambda r: r.detection_condition,
    "Result_Characteristic": lambda r: r.characteristic_name,
    "Result_SampleFraction": lambda r: r.sample_fraction,
    "ResultDepthHeight_Measure": lambda r: r.result_depth_m,
    "ResultDepthHeight_MeasureUnit": lambda r: None if r.result_depth_m is None else "m",
    "Result_MeasureIdentifier": lambda r: r.source_record_id,
    "Result_Measure": lambda r: r.result_value,
    "Result_MeasureUnit": lambda r: r.unit_code,
    "Result_MeasureStatusIdentifier": lambda r: "Final",
    "Result_MeasureType": lambda r: r.result_value_type,
    "ResultAnalyticalMethod_Identifier": lambda r: r.method_identifier,
    "ResultAnalyticalMethod_IdentifierContext": lambda r: r.method_context,
    "ResultAnalyticalMethod_Name": lambda r: r.method_name,
}


def wqx3_rows(results: Iterable[PublicResult]) -> list[list[Any]]:
    """Header row followed by one row per result."""
    rows: list[list[Any]] = [list(WQX3_COLUMNS)]
    rows.extend([value(result) for value in WQX3_COLUMNS.values()] for result in results)
    return rows
