"""EPA WQX 3.0 flat export: one row per public result.

Column names are the ones EPA uses in the WQX 3.0 profiles served by the Water Quality Portal
(https://www.waterqualitydata.us/wqx3/). Values come straight from the store, which already holds
WQX vocabulary.

Three gaps in the PLIA source must be closed before EPA will accept a submission:

* Only the USGS gauge has a published position. Where the store has none, the row carries the one
  typed in the workbook, says so in ``Location_Description`` and gives its datum as unknown. A
  position that cannot be right is left out, with the reason.
* Nitrate has no sample fraction or method speciation, and phosphorus no speciation. Both are left
  blank rather than guessed.
* EPA has to assign an organization ID to replace the placeholder "PLIA".
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..stations import UNKNOWN_DATUM, StationPosition
from .publication_gate import PublicResult

WQX3_COLUMNS: dict[str, Callable[[PublicResult], Any]] = {
    "Org_Identifier": lambda r: r.org_identifier,
    "Org_FormalName": lambda r: r.org_name,
    "Project_Identifier": lambda r: r.project_identifier,
    "Project_Name": lambda r: r.project_name,
    "Location_Identifier": lambda r: r.location_identifier,
    "Location_Name": lambda r: r.location_name,
    "Location_Type": lambda r: r.location_type,
    "Location_Description": lambda r: None,
    "Location_HUCEightDigitCode": lambda r: r.huc_code if len(r.huc_code or "") == 8 else None,
    "Location_Latitude": lambda r: r.latitude,
    "Location_Longitude": lambda r: r.longitude,
    "Location_HorzCoordReferenceSystemDatum": lambda r: None,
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


def wqx3_rows(
    results: Iterable[PublicResult], positions: Mapping[str, StationPosition] | None = None
) -> list[list[Any]]:
    """Header row followed by one row per result.

    ``positions``, by station identifier, fills in what the store does not hold. Coordinates in the
    store always win.
    """
    located = {name: _location(position) for name, position in (positions or {}).items()}
    rows: list[list[Any]] = [list(WQX3_COLUMNS)]
    for result in results:
        row = {column: value(result) for column, value in WQX3_COLUMNS.items()}
        location = located.get(result.location_identifier, {})
        stored = (result.latitude, result.longitude)
        if stored in ((None, None), _coordinates(location)):
            row |= location
        rows.append(list(row.values()))
    return rows


def _coordinates(location: Mapping[str, Any]) -> tuple[float | None, float | None]:
    return location.get("Location_Latitude"), location.get("Location_Longitude")


def _location(position: StationPosition) -> dict[str, Any]:
    if position.doubt:
        return {
            "Location_Description": (
                f"Position left out: the PLIA workbook ({position.source}) types one, but "
                f"{position.doubt}"
            )
        }
    unsurveyed = position.datum == UNKNOWN_DATUM
    return {
        "Location_Description": (
            f"Position typed in the PLIA workbook ({position.source}); not surveyed"
            if unsurveyed
            else None
        ),
        "Location_Latitude": round(position.latitude, 6) if unsurveyed else position.latitude,
        "Location_Longitude": round(position.longitude, 6) if unsurveyed else position.longitude,
        "Location_HorzCoordReferenceSystemDatum": position.datum,
    }
