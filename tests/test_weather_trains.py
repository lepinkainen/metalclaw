import importlib
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from tools import trains

# tools/__init__ re-exports the weather() function under the module's name.
weather = importlib.import_module("tools.weather")


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        return self._payload


class _FakeHTTP:
    """Routes ``HTTP.get`` by URL substring and records every call."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict | None]] = []

    def get(self, url: str, params: dict | None = None) -> _Resp:
        self.calls.append((url, params))
        for key, payload in self.routes.items():
            if key in url:
                return _Resp(payload)
        raise AssertionError(f"unexpected URL {url}")


@pytest.fixture
def helsinki_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Helsinki")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _freeze(monkeypatch, now_utc: datetime) -> None:
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_utc.astimezone(tz) if tz else now_utc.astimezone()

    monkeypatch.setattr(weather, "datetime", _Frozen)


def _entry(ts: str, temp: float) -> dict[str, Any]:
    return {
        "time": ts,
        "data": {
            "instant": {"details": {"air_temperature": temp, "wind_speed": 1.0}},
            "next_1_hours": {"summary": {"symbol_code": "cloudy"}},
            "next_6_hours": {"summary": {"symbol_code": "cloudy"}},
        },
    }


_NOMINATIM_HIT = [{"lat": "60.17", "lon": "24.94", "display_name": "Helsinki"}]


def test_weather_days_follow_local_timezone(monkeypatch, helsinki_tz):
    # 00:30 Helsinki on Dec 15 is still Dec 14 in UTC.
    _freeze(monkeypatch, datetime(2026, 12, 14, 22, 30, tzinfo=UTC))
    series = [
        _entry("2026-12-14T22:00:00Z", 1.0),  # Dec 15 00:00 local
        _entry("2026-12-15T10:00:00Z", 5.0),  # Dec 15 12:00 local
        _entry("2026-12-15T21:00:00Z", 2.0),  # Dec 15 23:00 local
        _entry("2026-12-15T22:00:00Z", -3.0),  # Dec 16 00:00 local
        _entry("2026-12-16T10:00:00Z", 0.0),  # Dec 16 12:00 local
    ]
    monkeypatch.setattr(
        weather,
        "HTTP",
        _FakeHTTP(
            {
                "nominatim": _NOMINATIM_HIT,
                "met.no": {"properties": {"timeseries": series}},
            }
        ),
    )
    out = weather.weather("Helsinki")
    assert out["today"]["temperature_low_c"] == 1.0
    assert out["today"]["temperature_high_c"] == 5.0
    assert out["tomorrow"]["temperature_low_c"] == -3.0
    assert out["tomorrow"]["temperature_high_c"] == 0.0


def test_day_summary_late_evening_still_has_condition(helsinki_tz):
    # Only 20:00-23:00 local left: none of the preferred hours exist.
    entries = [_entry(f"2026-12-14T{h:02d}:00:00Z", 0.0) for h in (18, 19, 20, 21)]
    assert weather._day_summary(entries)["symbol_code"] == "cloudy"


def test_weather_empty_forecast_raises_clear_error(monkeypatch):
    monkeypatch.setattr(
        weather,
        "HTTP",
        _FakeHTTP(
            {
                "nominatim": _NOMINATIM_HIT,
                "met.no": {"properties": {"timeseries": []}},
            }
        ),
    )
    with pytest.raises(ValueError, match="No forecast available"):
        weather.weather("Helsinki")


_STATIONS = [
    {
        "stationName": "Helsinki asema",
        "stationShortCode": "HKI",
        "passengerTraffic": True,
    }
]


def _train(number: int, line: str | None, scheduled: str) -> dict[str, Any]:
    return {
        "trainNumber": number,
        "trainType": "HL",
        "commuterLineID": line,
        "timeTableRows": [
            {
                "stationShortCode": "HKI",
                "type": "DEPARTURE",
                "scheduledTime": scheduled,
            },
            {"stationShortCode": "PSL", "type": "ARRIVAL", "scheduledTime": scheduled},
        ],
    }


@pytest.fixture
def no_station_cache(monkeypatch):
    monkeypatch.setattr(trains, "_stations", None)
    monkeypatch.setattr(trains, "_stations_fetched_at", 0.0)


def test_station_list_is_cached(monkeypatch, no_station_cache):
    http = _FakeHTTP({"metadata/stations": _STATIONS, "live-trains": []})
    monkeypatch.setattr(trains, "HTTP", http)
    trains.train_departures("Helsinki")
    trains.train_departures("HKI")
    station_calls = [u for u, _ in http.calls if "metadata/stations" in u]
    assert len(station_calls) == 1


def test_station_cache_expires(monkeypatch, no_station_cache):
    http = _FakeHTTP({"metadata/stations": _STATIONS, "live-trains": []})
    monkeypatch.setattr(trains, "HTTP", http)
    trains.train_departures("Helsinki")
    monkeypatch.setattr(
        trains,
        "_stations_fetched_at",
        time.monotonic() - trains._STATIONS_TTL_SECONDS - 1,
    )
    trains.train_departures("Helsinki")
    station_calls = [u for u, _ in http.calls if "metadata/stations" in u]
    assert len(station_calls) == 2


def test_departures_sorted_by_time_and_line_filter_fetches_wide(
    monkeypatch, no_station_cache
):
    # Digitraffic orders by train number, not departure time.
    live = [
        _train(8195, "A", "2026-12-14T18:43:00.000Z"),
        _train(8725, "Z", "2026-12-14T20:10:00.000Z"),
        _train(8901, "Z", "2026-12-14T19:10:00.000Z"),
        _train(9001, "Z", "2026-12-14T21:10:00.000Z"),
    ]
    http = _FakeHTTP({"metadata/stations": _STATIONS, "live-trains": live})
    monkeypatch.setattr(trains, "HTTP", http)

    out = trains.train_departures("Helsinki", count=2, line="z")

    live_params = next(p for u, p in http.calls if "live-trains" in u)
    assert live_params is not None
    assert live_params["departing_trains"] == trains._LINE_FILTER_FETCH
    assert [d["train_number"] for d in out["departures"]] == [8901, 8725]


def test_departures_without_filter_sorted(monkeypatch, no_station_cache):
    live = [
        _train(1, "A", "2026-12-14T19:00:00.000Z"),
        _train(2, "K", "2026-12-14T18:00:00.000Z"),
    ]
    http = _FakeHTTP({"metadata/stations": _STATIONS, "live-trains": live})
    monkeypatch.setattr(trains, "HTTP", http)
    out = trains.train_departures("Helsinki", count=2)
    live_params = next(p for u, p in http.calls if "live-trains" in u)
    assert live_params is not None
    assert live_params["departing_trains"] == 2
    assert [d["train_number"] for d in out["departures"]] == [2, 1]
