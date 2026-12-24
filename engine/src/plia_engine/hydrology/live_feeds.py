"""Daily Platte River flow (USGS) and precipitation (NOAA), plus antecedent precipitation indices.

Both fetchers return the contract's ``FlowRainRecord``, and ``extend_flow_rain`` uses them to carry an
extract's ``flow_rain`` list on from the day the workbook stops. ``row_num`` is 0 because no worksheet
row exists; ``source_ref`` names the feed.

Every request goes through ``transport``, a callable taking ``(url, timeout)`` and returning the
response body. Tests pass a stub, so they never touch the network.
"""

from __future__ import annotations

import csv
import http.client
import io
import json
import time
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, timedelta
from math import fsum
from statistics import fmean
from typing import Any
from urllib.parse import urlencode

from ..contracts import FlowRainRecord

Transport = Callable[[str, float], bytes]

USGS_SITE = "04126740"  # Platte River at Honor, MI
USGS_NWIS_URL = "https://waterservices.usgs.gov/nwis/dv/"
USGS_OGC_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/daily/items"
NOAA_URL = "https://www.ncei.noaa.gov/access/services/data/v1"
NOAA_ARCHIVE_URL = "https://noaa-ghcn-pds.s3.amazonaws.com/csv/by_station"

#: A server that keeps sending a byte now and then never trips the socket timeout.
MAX_DOWNLOAD_SECONDS = 60

#: The three gauges the workbook averages, by the record field each one fills.
NOAA_GAUGES = {
    "rain_beulah_in": "USC00200758",  # Beulah 7 SSW
    "rain_frankfort_in": "USC00202984",  # Frankfort 2 NE
    "rain_traverse_city_in": "USW00014850",  # Cherry Capital Airport
}


class FeedError(RuntimeError):
    """A feed could not be read or did not return what was asked for."""


def _http_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "daily-values-client/1.0"})
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    body = bytearray()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        while chunk := response.read1(1 << 16):
            body += chunk
            if time.monotonic() > deadline:
                raise TimeoutError(f"still downloading after {MAX_DOWNLOAD_SECONDS} s")
    return bytes(body)


def _get(url: str, timeout: float, transport: Transport) -> bytes:
    try:
        return transport(url, timeout)
    except (OSError, http.client.HTTPException) as exc:
        raise FeedError(f"{url}: {exc}") from exc


def _get_json(url: str, timeout: float, transport: Transport) -> Any:
    try:
        return json.loads(_get(url, timeout, transport))
    except ValueError as exc:  # a maintenance or redirect page answers 200 with HTML
        raise FeedError(f"{url}: response is not JSON") from exc


def _first_answer(
    feed: str, services: Iterable[Callable[..., list[FlowRainRecord]]], *request: Any
) -> list[FlowRainRecord]:
    """Records from the first service that answers with usable data, oldest first."""
    failures = []
    for fetch in services:
        try:
            return sorted(fetch(*request), key=lambda r: r.record_date)
        except FeedError as exc:
            failures.append(str(exc))
    raise FeedError(f"{feed} is unavailable: " + "; ".join(failures))


def _check_range(start_date: date, end_date: date) -> None:
    if start_date > end_date:
        raise ValueError(f"start_date {start_date} is after end_date {end_date}")


# --- USGS --------------------------------------------------------------------------------------


def fetch_usgs_04126740(
    start_date: date,
    end_date: date,
    timeout: float = 15,
    *,
    transport: Transport = _http_get,
) -> list[FlowRainRecord]:
    """Daily mean discharge (cfs) of the Platte River at Honor, oldest first.

    NWIS Daily Values is asked first. USGS has announced that service ends in February 2027, so when
    it does not answer with usable data its successor, the OGC daily collection, is asked instead.
    ``source_ref`` records which one answered. Days without a published value are absent, and an
    empty list means USGS has no data for the range.
    """
    _check_range(start_date, end_date)
    services = (_fetch_nwis, _fetch_ogc)
    return _first_answer("USGS daily flow", services, start_date, end_date, timeout, transport)


def _fetch_nwis(
    start_date: date, end_date: date, timeout: float, transport: Transport
) -> list[FlowRainRecord]:
    query = {
        "format": "json",
        "sites": USGS_SITE,
        "parameterCd": "00060",  # discharge
        "statCd": "00003",  # daily mean
        "startDT": start_date.isoformat(),
        "endDT": end_date.isoformat(),
    }
    payload = _get_json(f"{USGS_NWIS_URL}?{urlencode(query)}", timeout, transport)
    return parse_nwis_daily_values(payload)


def parse_nwis_daily_values(payload: Any) -> list[FlowRainRecord]:
    """Records from a WaterML-JSON daily values response."""
    expected = f"USGS:{USGS_SITE}:00060:00003"
    try:
        records = []
        for series in payload["value"]["timeSeries"]:
            unit = series["variable"]["unit"]["unitCode"]
            if series["name"] != expected or unit != "ft3/s":
                raise FeedError(f"NWIS returned {series['name']} in {unit}, expected {expected}")
            missing = float(series["variable"]["noDataValue"])
            for block in series["values"]:
                for point in block["value"]:
                    flow = float(point["value"])
                    if flow != missing:
                        day = date.fromisoformat(point["dateTime"][:10])
                        status = ",".join(point["qualifiers"])
                        records.append(_flow_record(day, flow, status, f"USGS NWIS {expected}"))
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError(f"Unexpected NWIS response layout: {exc!r}") from exc
    return records


def _fetch_ogc(
    start_date: date, end_date: date, timeout: float, transport: Transport
) -> list[FlowRainRecord]:
    query = {
        "f": "json",
        "monitoring_location_id": f"USGS-{USGS_SITE}",
        "parameter_code": "00060",
        "statistic_id": "00003",
        "time": f"{start_date.isoformat()}/{end_date.isoformat()}",
        "limit": 10000,
    }
    url: str | None = f"{USGS_OGC_URL}?{urlencode(query)}"
    records = []
    while url:
        payload = _get_json(url, timeout, transport)
        records += parse_ogc_daily(payload)
        links = payload.get("links", [])
        url = next((link["href"] for link in links if link.get("rel") == "next"), None)
    return records


def parse_ogc_daily(payload: Any) -> list[FlowRainRecord]:
    """Records from one page of the USGS OGC ``daily`` collection."""
    try:
        records = []
        for feature in payload["features"]:
            item = feature["properties"]
            found = (item["monitoring_location_id"], item["parameter_code"], item["statistic_id"])
            if (
                found != (f"USGS-{USGS_SITE}", "00060", "00003")
                or item["unit_of_measure"] != "ft^3/s"
            ):
                raise FeedError(f"USGS OGC returned {found} in {item['unit_of_measure']}")
            if item["value"] is not None:
                status = ",".join([item["approval_status"], *(item["qualifier"] or [])])
                records.append(
                    _flow_record(
                        date.fromisoformat(item["time"]),
                        float(item["value"]),
                        status,
                        f"USGS OGC USGS:{USGS_SITE}:00060:00003",
                    )
                )
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError(f"Unexpected USGS OGC response layout: {exc!r}") from exc
    return records


def _flow_record(day: date, flow: float, status: str, source: str) -> FlowRainRecord:
    return FlowRainRecord(
        record_date=day, usgs_flow_cfs=flow, row_num=0, source_ref=source, usgs_status=status
    )


# --- NOAA --------------------------------------------------------------------------------------


def fetch_noaa_precip(
    start_date: date,
    end_date: date,
    timeout: float = 15,
    *,
    transport: Transport = _http_get,
) -> list[FlowRainRecord]:
    """Daily precipitation (inches) at the workbook's three gauges, oldest first.

    ``rain_avg_in`` is the mean of the gauges that reported that day. The workbook divides by three
    regardless, which counts a silent gauge as a dry one.

    The copy of the record that NOAA keeps on Amazon S3 is read first. Its values are the same as the
    data service's, but it has the newest days of every gauge sooner, and the service often hangs.
    The service is asked when the copy cannot be read. ``source_ref`` records which one answered.
    """
    _check_range(start_date, end_date)
    services = (_fetch_noaa_archive, _fetch_ncei)
    return _first_answer("NOAA precipitation", services, start_date, end_date, timeout, transport)


def _fetch_ncei(
    start_date: date, end_date: date, timeout: float, transport: Transport
) -> list[FlowRainRecord]:
    query = {
        "dataset": "daily-summaries",
        "stations": ",".join(NOAA_GAUGES.values()),
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
        "dataTypes": "PRCP",
        "units": "standard",
        "format": "json",
    }
    payload = _get_json(f"{NOAA_URL}?{urlencode(query)}", timeout, transport)
    return parse_noaa_daily_summaries(payload)


def parse_noaa_daily_summaries(payload: Any) -> list[FlowRainRecord]:
    """Records from an NCEI ``daily-summaries`` response in standard units."""
    fields = {station: field for field, station in NOAA_GAUGES.items()}
    if not isinstance(payload, list):  # errors arrive as an object
        raise FeedError(f"NOAA returned an error: {str(payload)[:300]}")
    gauges: dict[date, dict[str, float]] = defaultdict(dict)
    try:
        for row in payload:
            if row.get("PRCP") not in (None, ""):
                day = date.fromisoformat(row["DATE"])
                gauges[day][fields[row["STATION"]]] = float(row["PRCP"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError(f"Unexpected NOAA response layout: {exc!r}") from exc
    return _rain_records(gauges, "NOAA NCEI daily-summaries PRCP")


def _fetch_noaa_archive(
    start_date: date, end_date: date, timeout: float, transport: Transport
) -> list[FlowRainRecord]:
    # One file per station holds its whole history. A station that fails fails the feed: two gauges
    # passed off as three would shift the average without a word.
    gauges: dict[date, dict[str, float]] = defaultdict(dict)
    for field, station in NOAA_GAUGES.items():
        body = _get(f"{NOAA_ARCHIVE_URL}/{station}.csv", timeout, transport)
        for day, inches in parse_ghcn_precip(body, station).items():
            if start_date <= day <= end_date:
                gauges[day][field] = inches
    return _rain_records(gauges, "NOAA GHCN-Daily PRCP, Amazon S3 copy")


def parse_ghcn_precip(body: bytes, station: str) -> dict[date, float]:
    """Daily precipitation (inches) from one GHCN-Daily station file.

    Values are stored in tenths of a millimetre, converted from hundredths of an inch, so rounding
    returns what the observer wrote. Values that failed NOAA's quality checks are left out.
    """
    precip = {}
    try:
        for row in csv.DictReader(io.StringIO(body.decode("utf-8"))):
            if row["ID"] != station:
                raise FeedError(f"NOAA's archive returned station {row['ID']}, expected {station}")
            if row["ELEMENT"] == "PRCP" and not row["Q_FLAG"]:
                precip[date.fromisoformat(row["DATE"])] = round(int(row["DATA_VALUE"]) / 254, 2)
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError(f"Unexpected GHCN-Daily file layout: {exc!r}") from exc
    if not precip:
        raise FeedError(f"NOAA's archive has no precipitation for {station}")
    return precip


def _rain_records(gauges: Mapping[date, Mapping[str, float]], source: str) -> list[FlowRainRecord]:
    return [
        FlowRainRecord(
            record_date=day,
            rain_avg_in=fmean(reported.values()),
            row_num=0,
            source_ref=source,
            rain_source_ref=source,
            gauges_reporting=len(reported),
            **reported,
        )
        for day, reported in sorted(gauges.items())
    ]


# --- Carrying the workbook's record on ---------------------------------------------------------


def extend_flow_rain(
    records: Sequence[FlowRainRecord],
    through: date,
    *,
    timeout: float = 15,
    transport: Transport = _http_get,
) -> tuple[list[FlowRainRecord], dict[str, dict[str, Any]]]:
    """``records`` plus the days after their last flow and last rain reading, up to ``through``.

    What the workbook holds is never replaced. A feed that fails leaves its days empty instead of
    stopping the caller; the second value says, per feed, what was added or why nothing was.
    """
    by_day = {r.record_date: r for r in records}
    report: dict[str, dict[str, Any]] = {}
    for name, field, fetch in (
        ("flow", "usgs_flow_cfs", fetch_usgs_04126740),
        ("rain", "rain_avg_in", fetch_noaa_precip),
    ):
        last = max((r.record_date for r in records if getattr(r, field) is not None), default=None)
        live, error = [], None
        if last is None:
            error = f"the workbook has no {name} record to continue"
        elif last < through:
            try:
                live = fetch(last + timedelta(days=1), through, timeout, transport=transport)
            except FeedError as exc:
                error = str(exc)
        for r in live:
            # Flow comes first, so a day with both keeps the flow's ``source_ref`` and names the
            # rain's in ``rain_source_ref``, as the records read from the workbook do.
            known = by_day.get(r.record_date)
            found = r.model_dump(
                exclude_none=True, exclude={"record_date", "row_num", "source_ref"}
            )
            by_day[r.record_date] = known.model_copy(update=found) if known else r
        report[name] = {
            "first_day": live[0].record_date.isoformat() if live else None,
            "last_day": live[-1].record_date.isoformat() if live else None,
            "days": len(live),
            "source": live[0].source_ref if live else None,
            "error": error,
        }
    return [by_day[day] for day in sorted(by_day)], report


# --- Antecedent precipitation ------------------------------------------------------------------


def compute_api(
    daily_precip: Mapping[date, float | None] | Iterable[FlowRainRecord],
    windows: Sequence[int] = (1, 3, 7, 14, 30),
    decay: float = 0.85,
) -> list[dict[str, Any]]:
    """Antecedent Precipitation Index per calendar day: ``API_n = sum(decay**i * P[t-i], i=0..n-1)``.

    The window ends on the day itself, so ``API_1`` is that day's rain. An index is ``None`` when any
    day in its window has no reading or lies before the record starts: a partial sum would look like
    dry ground.
    """
    if not 0 < decay <= 1:
        raise ValueError(f"decay must be in (0, 1], got {decay}")
    if any(n < 1 for n in windows):
        raise ValueError(f"windows must be at least 1 day, got {tuple(windows)}")
    if isinstance(daily_precip, Mapping):
        rain = dict(daily_precip)
    else:
        rain = {r.record_date: r.rain_avg_in for r in daily_precip}
    if not rain:
        return []
    first, last = min(rain), max(rain)
    rows = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        row: dict[str, Any] = {"date": day.isoformat(), "precip_in": rain.get(day)}
        for n in windows:
            window = [rain.get(day - timedelta(days=i)) for i in range(n)]
            row[f"API_{n}"] = (
                None if None in window else fsum(decay**i * p for i, p in enumerate(window))
            )
        rows.append(row)
    return rows
