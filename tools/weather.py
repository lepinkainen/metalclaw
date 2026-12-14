import logging
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field

from registry import tool

from ._http import HTTP

log = logging.getLogger(__name__)

_NOMINATIM = "https://nominatim.openstreetmap.org/search"
_METNO = "https://api.met.no/weatherapi/locationforecast/2.0/compact"


def _geocode(location: str) -> tuple[float, float, str]:
    """Resolve a place name to (lat, lon, display_name) via Nominatim."""
    resp = HTTP.get(_NOMINATIM, params={"q": location, "format": "json", "limit": 1})
    resp.raise_for_status()
    results = resp.json()
    log.debug(
        "weather: geocode %r -> %d hit(s) status=%s",
        location,
        len(results),
        getattr(resp, "status_code", None),
    )
    if not results:
        log.warning("weather: could not geocode %r", location)
        raise ValueError(f"Could not find location: {location}")
    hit = results[0]
    return round(float(hit["lat"]), 4), round(float(hit["lon"]), 4), hit["display_name"]


def _normalise_condition(symbol: str) -> str:
    return symbol.replace("_", " ").removesuffix(" day").removesuffix(" night")


def _extract_symbol(data: dict[str, Any], periods: tuple[str, ...]) -> str | None:
    """Return the first available ``symbol_code`` across ``periods``."""
    for period in periods:
        block = data.get(period)
        if block and "summary" in block:
            return block["summary"]["symbol_code"]
    return None


def _local_time(entry: dict[str, Any]) -> datetime:
    """An entry's UTC timestamp (``2026-12-14T10:00:00Z``) in the bot's local zone."""
    return datetime.fromisoformat(entry["time"]).astimezone()


def _day_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise a list of timeseries entries for one local day."""
    temps = [e["data"]["instant"]["details"]["air_temperature"] for e in entries]
    lo, hi = min(temps), max(temps)

    # Prefer 6-hour outlook from noon (or closest fallback hour); late in the
    # day none of those hours is left, so fall back to the earliest entry.
    by_hour = {_local_time(e).hour: e for e in reversed(entries)}
    candidates = [by_hour[h] for h in (12, 6, 18, 0) if h in by_hour] + entries
    symbol = next(
        (
            found
            for e in candidates
            if (found := _extract_symbol(e["data"], ("next_6_hours", "next_1_hours")))
        ),
        "unknown",
    )

    return {
        "condition": _normalise_condition(symbol),
        "symbol_code": symbol,
        "temperature_low_c": lo,
        "temperature_high_c": hi,
    }


class _WeatherArgs(BaseModel):
    location: str = Field(
        description="City or place name (e.g. 'Tokyo', 'Oslo', 'New York')"
    )


@tool(
    description="Get the weather for a location: current conditions, today's forecast, and tomorrow's forecast. Accepts a city name or place.",
    args=_WeatherArgs,
    parallel_safe=True,
)
def weather(location: str) -> dict[str, Any]:
    log.info("weather location=%r", location)
    lat, lon, display_name = _geocode(location)

    resp = HTTP.get(_METNO, params={"lat": lat, "lon": lon})
    resp.raise_for_status()
    timeseries = resp.json()["properties"]["timeseries"]
    log.debug(
        "weather: met.no status=%s entries=%d",
        getattr(resp, "status_code", None),
        len(timeseries),
    )

    if not timeseries:
        raise ValueError(f"No forecast available for {display_name}")

    # met.no timestamps are UTC; "today" and the day buckets follow the bot's
    # local zone (single-user, same convention as heartbeat scheduling).
    today = datetime.now().astimezone().date()
    tomorrow = today + timedelta(days=1)

    by_day: dict[str, list[dict[str, Any]]] = {}
    for entry in timeseries:
        d = _local_time(entry).date().isoformat()
        by_day.setdefault(d, []).append(entry)

    today_str = today.isoformat()
    tomorrow_str = tomorrow.isoformat()

    # Current conditions: prefer 1-hour outlook (more recent) over 6-hour fallback.
    now = timeseries[0]["data"]
    instant = now["instant"]["details"]
    temp = instant["air_temperature"]
    wind = instant["wind_speed"]
    symbol = _extract_symbol(now, ("next_1_hours", "next_6_hours")) or "unknown"

    result: dict[str, Any] = {
        "source": {
            "name": "MET Norway Locationforecast + OpenStreetMap Nominatim",
            "realtime": False,
            "note": "Forecast and current conditions from the weather API, resolved via geocoding.",
        },
        "location": {
            "query": location,
            "display_name": display_name,
            "latitude": lat,
            "longitude": lon,
        },
        "current": {
            "condition": _normalise_condition(symbol),
            "symbol_code": symbol,
            "temperature_c": temp,
            "wind_m_s": wind,
        },
        "today": None,
        "tomorrow": None,
    }

    if today_str in by_day:
        result["today"] = _day_summary(by_day[today_str])
    if tomorrow_str in by_day:
        result["tomorrow"] = _day_summary(by_day[tomorrow_str])

    log.info(
        "weather done place=%r temp=%s today=%s tomorrow=%s",
        display_name,
        temp,
        result["today"] is not None,
        result["tomorrow"] is not None,
    )
    return result
