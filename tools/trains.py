import logging
import time
from typing import Any

from pydantic import BaseModel, Field

from registry import tool

from ._http import HTTP

log = logging.getLogger(__name__)

_DIGITRAFFIC = "https://rata.digitraffic.fi/api/v1"

# Station metadata (~100 kB) barely changes; refetch it once a day.
_STATIONS_TTL_SECONDS = 24 * 3600
_stations: list[dict[str, Any]] | None = None
_stations_fetched_at = 0.0

# With a line filter the API cannot filter by line, so ask for this many
# commuter departures and filter here (~3 hours of traffic at Helsinki).
_LINE_FILTER_FETCH = 100


def _station_list() -> list[dict[str, Any]]:
    """Digitraffic's station metadata, cached for ``_STATIONS_TTL_SECONDS``.

    Concurrent callers may both refetch on expiry; the fill is idempotent.
    """
    global _stations, _stations_fetched_at
    now = time.monotonic()
    if _stations is None or now - _stations_fetched_at > _STATIONS_TTL_SECONDS:
        resp = HTTP.get(f"{_DIGITRAFFIC}/metadata/stations")
        resp.raise_for_status()
        log.debug(
            "trains: stations fetched status=%s", getattr(resp, "status_code", None)
        )
        _stations = resp.json()
        _stations_fetched_at = now
    return _stations


def _find_station_code(name: str) -> tuple[str, str]:
    """Return (shortCode, stationName) for the first station matching `name`."""
    needle = name.lower()
    for s in _station_list():
        if not s.get("passengerTraffic"):
            continue
        if (
            needle in s["stationName"].lower()
            or needle == s["stationShortCode"].lower()
        ):
            return s["stationShortCode"], s["stationName"]
    log.warning("trains: no station matching %r", name)
    raise ValueError(f"No passenger station found matching: {name}")


class _TrainDeparturesArgs(BaseModel):
    station: str = Field(
        description="Station name or short code (e.g. 'Helsinki', 'Tampere', 'HKI')"
    )
    line: str | None = Field(
        default=None,
        description="Optional commuter line letter to filter by (e.g. 'R', 'I', 'K', 'Z')",
    )
    count: int = Field(
        default=5, description="Number of departures to return (default 5, max 20)"
    )


@tool(
    description="Get the next departing trains from a Finnish railway station by name. Can optionally filter by commuter line letter such as R, I, K, or Z.",
    args=_TrainDeparturesArgs,
    parallel_safe=True,
)
def train_departures(
    station: str, count: int = 5, line: str | None = None
) -> dict[str, Any]:
    count = min(max(1, count), 20)
    log.info("train_departures station=%r line=%r count=%d", station, line, count)
    code, full_name = _find_station_code(station)
    log.debug("trains: resolved %r -> %s (%s)", station, code, full_name)
    line = line.strip().upper() if line else None

    params: dict[str, int | str] = {
        "departing_trains": _LINE_FILTER_FETCH if line else count,
        "departed_trains": 0,
        "arriving_trains": 0,
        "arrived_trains": 0,
    }
    if line:
        params["train_categories"] = "Commuter"

    resp = HTTP.get(
        f"{_DIGITRAFFIC}/live-trains/station/{code}",
        params=params,
    )
    resp.raise_for_status()
    trains = resp.json()
    log.debug(
        "trains: digitraffic status=%s trains=%d",
        getattr(resp, "status_code", None),
        len(trains),
    )

    if line:
        trains = [t for t in trains if (t.get("commuterLineID") or "").upper() == line]

    departures: list[dict[str, Any]] = []
    for train in trains:
        dep_row = next(
            (
                r
                for r in train.get("timeTableRows", [])
                if r["stationShortCode"] == code
                and r["type"] == "DEPARTURE"
                and r.get("commercialStop", True)
            ),
            None,
        )
        if dep_row is None:
            continue

        arrival_rows = [r for r in train["timeTableRows"] if r["type"] == "ARRIVAL"]
        destination = arrival_rows[-1]["stationShortCode"] if arrival_rows else "?"

        departures.append(
            {
                "line": train.get("commuterLineID"),
                "train_type": train.get("trainType", ""),
                "train_number": train.get("trainNumber", ""),
                "scheduled_time": dep_row["scheduledTime"],
                "estimated_time": dep_row.get("liveEstimateTime"),
                "actual_time": dep_row.get("actualTime"),
                "track": dep_row.get("commercialTrack", "?"),
                "destination_code": destination,
                "cancelled": bool(train.get("cancelled") or dep_row.get("cancelled")),
                "delay_minutes": dep_row.get("differenceInMinutes"),
            }
        )

    # The API returns the next N departures ordered by train number, not time.
    departures.sort(key=lambda d: d["scheduled_time"])
    departures = departures[:count]

    log.info("train_departures done station=%s departures=%d", code, len(departures))
    return {
        "source": {
            "name": "Digitraffic Rail",
            "realtime": True,
            "note": "Live departure data from the Digitraffic rail API. This should match departure boards that use the same underlying data source.",
        },
        "station": {
            "query": station,
            "code": code,
            "name": full_name,
        },
        "line_filter": line,
        "count": count,
        "departures": departures,
    }
